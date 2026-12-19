"""Login with LDAP / Active Directory. Configuration: see LDAP_* in .env.example"""
import logging
import ssl
from functools import partial

import ldap3
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from ldap3.core.exceptions import LDAPBindError, LDAPException
from ldap3.utils.conv import escape_filter_chars
from ldap3.utils.dn import escape_rdn

from . import kerberos

logger = logging.getLogger(__name__)


def first_value(attributes, name):
    value = attributes.get(name.lower())
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ''
    return str(value or '')


class LDAPBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        # An empty password would be an anonymous bind, which always succeeds.
        if not settings.LDAP_SERVER_URI or not username or not password:
            return None
        try:
            return self._login(username, password)
        except LDAPBindError as error:
            logger.warning('LDAP login rejected for %r: %s', username, error)
        except kerberos.KerberosError as error:
            logger.warning('Kerberos login rejected for %r: %s', username, error)
        except LDAPException:
            logger.exception('LDAP login failed')
        return None

    def _connect(self, user, password):
        """Return a bound connection, raise LDAPBindError if login is refused."""
        tls = ldap3.Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=settings.LDAP_CA_CERT_FILE)
        server = ldap3.Server(
            settings.LDAP_SERVER_URI, tls=tls, get_info=ldap3.NONE, connect_timeout=5)
        start_tls = settings.LDAP_START_TLS and not server.ssl
        return ldap3.Connection(
            server,
            user=user or None,
            password=password or None,
            auto_bind=ldap3.AUTO_BIND_TLS_BEFORE_BIND if start_tls else ldap3.AUTO_BIND_NO_TLS,
            auto_referrals=False,
            read_only=True,
            receive_timeout=10,
        )

    def _login(self, username, password):
        if settings.LDAP_KERBEROS_REALM:
            with kerberos.login(username, password) as (account, search):
                return self._find_user(account, search)

        template = settings.LDAP_USER_DN_TEMPLATE
        if template:
            name = escape_rdn(username) if '=' in template else username
            connection = self._connect(template.format(username=name), password)
        else:
            connection = self._connect(settings.LDAP_BIND_DN, settings.LDAP_BIND_PASSWORD)
        try:
            # The password has to belong to exactly the entry that was found.
            return self._find_user(
                username, partial(self._search, connection), lambda dn: self._connect(dn, password).unbind())
        finally:
            connection.unbind()

    def _search(self, connection, base, query, attributes, scope='sub'):
        """Return [(dn, {attribute in lower case: value or values})]"""
        connection.search(
            base, query, search_scope=ldap3.BASE if scope == 'base' else ldap3.SUBTREE, attributes=attributes)
        return [
            (entry['dn'], {name.lower(): value for name, value in entry['attributes'].items()})
            for entry in connection.response or [] if entry['type'] == 'searchResEntry']

    def _find_user(self, username, search, check_password=None):
        entries = search(
            settings.LDAP_USER_SEARCH_BASE,
            settings.LDAP_USER_FILTER.format(username=escape_filter_chars(username)),
            [settings.LDAP_USERNAME_ATTRIBUTE, 'givenName', 'sn', 'mail', 'memberOf'])
        if len(entries) != 1:
            logger.warning('LDAP: %d entries found for %r, check LDAP_USER_SEARCH_BASE', len(entries), username)
            return None
        dn, attributes = entries[0]
        if check_password:
            check_password(dn)

        group = settings.LDAP_REQUIRE_GROUP
        if group and not self._is_member(search, dn, attributes, group):
            logger.warning('LDAP: %r is not a member of the required group', username)
            return None
        group = settings.LDAP_ADMIN_GROUP
        is_admin = self._is_member(search, dn, attributes, group) if group else None
        return self._get_local_user(attributes, is_admin)

    def _is_member(self, search, dn, attributes, group):
        groups = attributes.get('memberof') or []
        if isinstance(groups, str):
            groups = [groups]
        if group.lower() in (str(g).lower() for g in groups):
            return True
        # servers without memberOf: look at the group itself
        value = escape_filter_chars(dn)
        uid = escape_filter_chars(first_value(attributes, settings.LDAP_USERNAME_ATTRIBUTE))
        query = f'(|(member={value})(uniqueMember={value})(memberUid={uid}))'
        return bool(search(group, query, ['cn'], 'base'))

    def _get_local_user(self, attributes, is_admin):
        User = get_user_model()
        username = first_value(attributes, settings.LDAP_USERNAME_ATTRIBUTE).lower()
        if not username:
            logger.error('LDAP: entry has no attribute %s', settings.LDAP_USERNAME_ATTRIBUTE)
            return None

        user = User.objects.filter(username__iexact=username).first()
        if user is None:
            user = User(username=username)
            user.set_unusable_password()
        elif user.has_usable_password():
            # Never take over a local account (e.g. "admin") with the same name.
            logger.warning('LDAP: %r already exists as a local account', username)
            return None

        user.first_name = first_value(attributes, 'givenName')[:150]
        user.last_name = first_value(attributes, 'sn')[:150]
        user.email = first_value(attributes, 'mail')[:254]
        if is_admin is not None:
            user.is_staff = user.is_superuser = is_admin
        user.save()
        return user if self.user_can_authenticate(user) else None
