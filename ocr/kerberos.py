"""Login to Active Directory with Kerberos, for domain controllers without certificate.

The password never leaves this server: kinit uses it to get a ticket from the
domain controller. With this ticket ldapsearch opens an encrypted connection.
Both are programs of the Linux container, see Dockerfile.
"""
import base64
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from urllib.parse import urlsplit

from django.conf import settings

# Not allowed in account names of Active Directory, or with a meaning in Kerberos.
# A leading "-" would be an option of kinit.
INVALID_NAME = re.compile(r'^[-\s]|["/\\\[\]:;|=,+*?<>@\x00-\x1f\x7f]')
TIMEOUT = 15  # seconds

KRB5_CONF = """\
[libdefaults]
default_realm = {realm}
dns_lookup_kdc = false
dns_lookup_realm = false
dns_canonicalize_hostname = false
rdns = false
udp_preference_limit = 1

[realms]
{realm} = {{
    kdc = {host}
}}

[domain_realm]
{host} = {realm}
"""


class KerberosError(Exception):
    pass


def run(arguments, environment, stdin=''):
    try:
        result = subprocess.run(
            arguments, env=environment, input=stdin, capture_output=True, encoding='utf-8', errors='replace',
            timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        # without the original exception, it contains the input
        raise KerberosError(f'{arguments[0]}: no answer within {TIMEOUT} seconds') from None
    if result.returncode:
        raise KerberosError(result.stderr.strip() or f'{arguments[0]} failed with code {result.returncode}')
    return result.stdout


def parse_ldif(text):
    """Return [(dn, {attribute in lower case: [values]})]"""
    entries = []
    for line in text.replace('\r\n', '\n').replace('\n ', '').split('\n'):
        name, separator, value = line.partition(':')
        if not separator or line.startswith('#'):
            continue
        if value.startswith(':'):
            value = base64.b64decode(value[1:]).decode('utf-8', 'replace')
        else:
            value = value.strip()
        if name.lower() == 'dn':
            entries.append((value, {}))
        elif entries:
            entries[-1][1].setdefault(name.lower(), []).append(value)
    return entries


@contextmanager
def login(username, password):
    """Check the password and return (account name, search function).

    Raise KerberosError if the login is refused or not possible.
    """
    realm = settings.LDAP_KERBEROS_REALM.upper()
    uri = urlsplit(settings.LDAP_SERVER_URI)
    if uri.scheme != 'ldap' or not uri.hostname:
        raise KerberosError('LDAP_SERVER_URI has to be ldap://<full name of the domain controller>')
    if not username or INVALID_NAME.search(username):
        raise KerberosError('invalid user name')
    if not password or '\n' in password or '\r' in password:
        raise KerberosError('invalid password')
    missing = [name for name in ('kinit', 'ldapwhoami', 'ldapsearch') if not shutil.which(name)]
    if missing:
        raise KerberosError(f'not installed: {", ".join(missing)}')

    # Only readable for this user, contains the ticket and is deleted afterwards
    with tempfile.TemporaryDirectory(prefix='dms-krb5-') as directory:
        config = os.path.join(directory, 'krb5.conf')
        with open(config, 'w', encoding='utf-8') as file:
            file.write(KRB5_CONF.format(realm=realm, host=uri.hostname))
        environment = {
            'PATH': os.environ.get('PATH', os.defpath),
            'LC_ALL': 'C.UTF-8',
            'KRB5_CONFIG': config,
            'KRB5CCNAME': 'FILE:' + os.path.join(directory, 'ticket'),
            'LDAPNOINIT': '1',  # ignore ldap.conf
        }
        run(['kinit', '-l', '5m', f'{username}@{realm}'], environment, password + '\n')

        # minssf: refuse connections that are not encrypted
        connect = ['-Q', '-N', '-Y', 'GSSAPI', '-O', 'minssf=128', '-o', 'nettimeout=5',
                   '-H', settings.LDAP_SERVER_URI]

        # Kerberos also accepts other names of an account. Ask the server who this
        # really is, so that nobody gets the entry of somebody else.
        identity = run(['ldapwhoami', *connect], environment).strip()
        kind, _, account = identity.partition(':')
        if kind != 'u' or not account:
            raise KerberosError(f'unexpected answer of ldapwhoami: {identity!r}')

        def search(base, query, attributes, scope='sub'):
            return parse_ldif(run(
                ['ldapsearch', *connect, '-LLL', '-l', '10', '-b', base, '-s', scope, query, *attributes],
                environment))

        yield account.rpartition('\\')[2], search
