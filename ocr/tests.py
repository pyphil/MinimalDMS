import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from email import message_from_bytes
from email.policy import default as default_policy
from importlib import import_module
from io import BytesIO, StringIO
from unittest import mock, skipUnless

import ldap3
from django.apps import apps
from django.contrib.auth import authenticate
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from ldap3.core.exceptions import LDAPBindError
from PIL import Image, ImageDraw
from pypdf import PdfReader

from minimalDMS.settings import env, env_bool, env_list

from . import inbox, kerberos, processing
from .folders import get_tree, get_tree_for, subtree_ids
from .models import ArchiveTemplate, Doctype, Document, DocumentPermission, Folder, Person, Status, Tag, Version
from .suggestions import find_dates, find_person, find_term, suggest, suggest_name


def make_pdf(text='Rechnung 12345'):
    image = Image.new('RGB', (1240, 1754), 'white')
    ImageDraw.Draw(image).text((100, 100), text, fill='black', font_size=60)
    data = BytesIO()
    image.save(data, 'PDF', resolution=150)
    return data.getvalue()


INBOX_URLS = [
    f'/inbox/{source}/a.pdf{page}' for source in ('scan', 'upload')
    for page in ('', '/pdf', '/thumbnail', '/suggestions', '/discard')]


class DMSTestCase(TestCase):
    ldap_settings = {
        'LDAP_SERVER_URI': '', 'LDAP_BIND_DN': '', 'LDAP_BIND_PASSWORD': '', 'LDAP_USER_DN_TEMPLATE': '',
        'LDAP_USER_SEARCH_BASE': '', 'LDAP_USER_FILTER': '(uid={username})',
        'LDAP_USERNAME_ATTRIBUTE': 'uid', 'LDAP_REQUIRE_GROUP': '', 'LDAP_ADMIN_GROUP': '',
        'LDAP_KERBEROS_REALM': ''}

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        # independent of the .env of the developer
        settings = override_settings(
            MEDIA_ROOT=self.media, ALLOW_REGISTRATION=False, REGISTRATION_REQUIRES_APPROVAL=True,
            SCANINPUT_FOR_ALL=False,
            LDAP_START_TLS=True, LDAP_CA_CERT_FILE=None, **self.ldap_settings)
        settings.enable()
        self.addCleanup(settings.disable)
        os.makedirs(os.path.join(self.media, 'inbox'))

        patcher = mock.patch('ocr.views.start_ocr')
        self.start_ocr = patcher.start()
        self.addCleanup(patcher.stop)

        # created by the migrations
        self.status = Status.objects.get(id=1)
        self.resubmission = Status.objects.get(id=3)
        self.doctype = Doctype.objects.create(doctype='Brief')
        self.user = User.objects.create_user('anna', password='local-secret')
        self.user.user_permissions.add(Permission.objects.get(codename='access_scaninput'))
        self.client.force_login(self.user)

    def form_data(self, **kwargs):
        return {'name': 'Brief 1', 'status': 1, 'doctype': self.doctype.id,
                'docdate': '2026-01-02', **kwargs}

    def make_scan(self, name='scan.pdf', content=None):
        path = os.path.join(self.media, 'inbox', name)
        with open(path, 'wb') as f:
            f.write(make_pdf() if content is None else content)
        return path

    def upload(self, name='a.pdf', content=None, client=None, **data):
        """Put a file into the inbox of the user and return its address."""
        response = (client or self.client).post('/inbox/upload', {
            'file': SimpleUploadedFile(name, make_pdf() if content is None else content), **data})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['url']

    def make_document(self, name='Dokument', content=None, **kwargs):
        folder = f'folder-{Document.objects.count()}'
        os.makedirs(os.path.join(self.media, 'data', folder))
        with open(os.path.join(self.media, 'data', folder, 'a.pdf'), 'wb') as f:
            f.write(content or b'%PDF-broken')
        values = {'owner': self.user, 'status': self.status, 'doctype': self.doctype, 'docdate': date(2026, 1, 1), **kwargs}
        return Document.objects.create(
            name=name, file=f'data/{folder}/a.pdf', filefolder=folder, filename='a.pdf', **values)


class LoginTests(DMSTestCase):
    def test_every_page_requires_login(self):
        document = self.make_document()
        self.client.logout()
        for url in ['/', '/inbox/', '/inbox/upload', *INBOX_URLS, '/templates/', '/templates/new', '/tags/', '/folders/', '/doctypes/', '/persons/',
                    f'/archive/{document.id}', f'/archive/{document.id}/ocr',
                    f'/archive/{document.id}/trash', f'/archive/{document.id}/restore',
                    f'/archive/{document.id}/purge', f'/thumbnail/{document.id}',
                    '/download/folder-0/a.pdf', '/media/data/folder-0/a.pdf',
                    '/accounts/password/']:
            for method in (self.client.get, self.client.post):
                with self.subTest(url=url, method=method.__name__):
                    response = method(url)
                    self.assertEqual(response.status_code, 302)
                    self.assertTrue(response['Location'].startswith('/accounts/login/?next='))

    def test_login_and_logout(self):
        self.client.logout()
        response = self.client.post('/accounts/login/', {'username': 'anna', 'password': 'wrong'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'alert-danger')
        response = self.client.post(
            '/accounts/login/', {'username': 'anna', 'password': 'local-secret', 'next': '/tags/'})
        self.assertRedirects(response, '/tags/')
        self.assertRedirects(self.client.post('/accounts/logout/'), '/accounts/login/')
        self.assertEqual(self.client.get('/').status_code, 302)

    def test_login_page_shows_no_documents(self):
        self.make_document('Geheime Kündigung', status=self.resubmission, resubmission=date(2020, 1, 1))
        self.assertContains(self.client.get('/tags/'), 'Geheime Kündigung')
        self.client.logout()
        self.assertNotContains(self.client.get('/accounts/login/'), 'Geheime Kündigung')

    def test_change_password(self):
        self.assertEqual(self.client.get('/accounts/password/').status_code, 200)
        response = self.client.post('/accounts/password/', {
            'old_password': 'local-secret', 'new_password1': 'Xk29-dkeoP', 'new_password2': 'Xk29-dkeoP'})
        self.assertRedirects(response, '/')
        self.assertTrue(authenticate(username='anna', password='Xk29-dkeoP'))

    def test_registration_is_optional(self):
        self.client.logout()
        self.assertEqual(self.client.get('/accounts/register/').status_code, 404)
        self.assertNotContains(self.client.get('/accounts/login/'), 'Registrieren')

    REGISTRATION = {'username': 'neu', 'first_name': 'Nina', 'last_name': 'Neu', 'email': 'neu@example.org',
                    'password1': 'Xk29-dkeoP', 'password2': 'Xk29-dkeoP'}

    @staticmethod
    def allow_registration(approval):
        return override_settings(ALLOW_REGISTRATION=True, REGISTRATION_REQUIRES_APPROVAL=approval)

    def test_registration_with_approval(self):
        admin = User.objects.create_superuser('admin', password='x')
        self.client.logout()
        with self.allow_registration(approval=True):
            self.assertContains(self.client.get('/accounts/login/'), 'Registrieren')
            response = self.client.post('/accounts/register/', {
                **self.REGISTRATION, 'is_active': 'on', 'is_superuser': 'on', 'is_staff': 'on'}, follow=True)
            self.assertContains(response, 'freigeschaltet')
        user = User.objects.get(username='neu')
        self.assertFalse(user.is_active or user.is_staff or user.is_superuser)
        self.assertFalse(self.client.login(username='neu', password='Xk29-dkeoP'))
        self.client.force_login(admin)
        self.assertContains(self.client.get('/'), 'Registrierungen</span> <span class="badge bg-dark">1</span>')
        User.objects.filter(username='neu').update(is_active=True)
        self.assertTrue(self.client.login(username='neu', password='Xk29-dkeoP'))
        self.assertNotContains(self.client.get('/'), 'warten auf Freischaltung')

    def test_registration_without_approval(self):
        self.client.logout()
        document = self.make_document('Geheim')
        with self.allow_registration(approval=False):
            response = self.client.post('/accounts/register/', self.REGISTRATION, follow=True)
        self.assertContains(response, 'Logout (neu)')
        self.assertNotContains(response, 'Geheim')
        self.assertEqual(self.client.get(f'/archive/{document.id}').status_code, 404)

    def test_registration_errors(self):
        self.client.logout()
        with self.allow_registration(approval=False):
            for change in [{'username': 'ANNA'}, {'password2': 'x'}, {'email': ''}, {'last_name': ''},
                           {'password1': '12345678', 'password2': '12345678'}]:
                response = self.client.post('/accounts/register/', {**self.REGISTRATION, **change})
                self.assertContains(response, 'alert-danger')
        self.assertEqual(User.objects.count(), 1)


class PermissionTestCase(DMSTestCase):
    def setUp(self):
        super().setUp()
        self.document = self.make_document('Vertrag', status=self.resubmission, resubmission=date(2020, 1, 1))
        os.makedirs(os.path.join(self.media, 'data', 'old'))
        with open(os.path.join(self.media, 'data', 'old', 'v1.pdf'), 'wb') as f:
            f.write(b'%PDF-old')
        Version.objects.create(
            docid=self.document.id, version=1, date=timezone.now(), file='data/old/v1.pdf',
            filefolder='old', filename='v1.pdf')
        self.group = Group.objects.create(name='Buchhaltung')
        self.ben = User.objects.create_user('ben', password='x')
        self.other = Client()
        self.other.force_login(self.ben)
        folder = self.document.filefolder
        self.file_urls = [f'/download/{folder}/a.pdf', f'/media/data/{folder}/a.pdf',
                          '/download/old/v1.pdf', '/media/data/old/v1.pdf']

    def grant(self, **kwargs):
        return DocumentPermission.objects.create(document=self.document, **kwargs)

    def assert_access(self, client, view, edit):
        for url in self.file_urls + [f'/archive/{self.document.id}']:
            response = client.get(url)
            self.assertEqual(response.status_code, 200 if view else 404, url)
            response.close()
        with mock.patch('ocr.views.get_thumbnail', return_value=self.document.path) as get_thumbnail:
            response = client.get(f'/thumbnail/{self.document.id}')
            self.assertEqual((response.status_code, get_thumbnail.called), (200, True) if view else (404, False))
            response.close()
        for url in ['/', '/?search=ertra', '/tags/']:  # /tags/: resubmission in the sidebar
            self.assertEqual('Vertrag' in client.get(url).content.decode(), view, url)
        self.start_ocr.reset_mock()
        expected = 302 if edit else 403 if view else 404
        self.assertEqual(client.post(f'/archive/{self.document.id}/ocr').status_code, expected)
        self.assertEqual(self.start_ocr.called, edit)
        self.assertEqual(client.post(f'/archive/{self.document.id}', self.form_data(
            name='Vertrag', status=3, resubmission='2020-01-01', notes='geändert')).status_code, expected)
        self.document.refresh_from_db()
        self.assertEqual(self.document.notes, 'geändert' if edit else '')


class PermissionTests(PermissionTestCase):
    def test_owner(self):
        self.assert_access(self.client, view=True, edit=True)

    def test_no_permission(self):
        self.grant(user=User.objects.create_user('carla'), can_edit=True)
        self.grant(group=self.group, can_edit=True)
        self.assert_access(self.other, view=False, edit=False)

    def test_user_may_view(self):
        self.grant(user=self.ben)
        self.assert_access(self.other, view=True, edit=False)

    def test_user_may_edit(self):
        self.grant(user=self.ben, can_edit=True)
        self.assert_access(self.other, view=True, edit=True)

    def test_group_may_view(self):
        self.grant(group=self.group)
        self.ben.groups.add(self.group)
        self.assert_access(self.other, view=True, edit=False)
        self.ben.groups.clear()
        self.assert_access(self.other, view=False, edit=False)

    def test_highest_level_counts(self):
        self.grant(group=self.group, can_edit=True)
        self.grant(user=self.ben)
        self.ben.groups.add(self.group)
        self.assert_access(self.other, view=True, edit=True)
        self.assertEqual(self.other.get('/').context['count'], 1)

    def test_document_without_owner(self):
        Document.objects.update(owner=None)
        self.assert_access(self.client, view=False, edit=False)
        User.objects.filter(username='ben').update(is_superuser=True)
        self.assert_access(self.other, view=True, edit=True)

    def test_files_without_document(self):
        User.objects.filter(username='ben').update(is_superuser=True)
        for name in ['data/x/lost.pdf', 'thumbs/a.jpg', 'inbox/scan.pdf', 'uploads/1/a.pdf', 'secret.pdf']:
            path = os.path.join(self.media, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, 'wb').close()
            self.assertEqual(self.other.get('/media/' + name).status_code, 404, name)
        self.assertEqual(self.other.get('/download/x/lost.pdf').status_code, 404)

    def test_browser_does_not_show_files_after_logout(self):
        response = self.client.get(self.file_urls[0])
        self.assertIn('no-store', response['Cache-Control'])
        response.close()
        url = f'/thumbnail/{self.document.id}'
        with mock.patch('ocr.views.get_thumbnail', return_value=self.document.path):
            response = self.client.get(url)
            self.assertIn('no-cache', response['Cache-Control'])
            response.close()
            etag = {'HTTP_IF_NONE_MATCH': response['ETag']}
            self.assertEqual(self.client.get(url, **etag).status_code, 304)
            self.assertEqual(self.other.get(url, **etag).status_code, 404)
            self.client.logout()
            self.assertEqual(self.client.get(url, **etag).status_code, 302)

    def test_share_on_upload(self):
        self.client.post(self.upload(), self.form_data(
            **{f'permission-user_{self.ben.id}': 'view', f'permission-group_{self.group.id}': 'edit'}))
        document = Document.objects.get(name='Brief 1')
        self.assertEqual(document.owner, self.user)
        self.assertEqual(set(document.permissions.values_list('user', 'group', 'can_edit')),
                         {(self.ben.id, None, False), (None, self.group.id, True)})

    def test_change_permissions(self):
        url = f'/archive/{self.document.id}'
        field = f'permission-user_{self.ben.id}'
        for level, expected in [('view', [False]), ('edit', [True]), ('edit', [True]), ('', [])]:
            self.client.post(url, self.form_data(**{field: level}))
            self.assertEqual(list(self.document.permissions.values_list('can_edit', flat=True)), expected)
        self.assertContains(self.client.post(url, self.form_data(**{field: 'x'})), 'ungültig')
        # fields which are not submitted don't change anything
        self.grant(user=self.ben)
        self.client.post(url, self.form_data())
        self.assertEqual(self.document.permissions.count(), 1)

    def test_editor_must_not_share(self):
        self.grant(user=self.ben, can_edit=True)
        carla = User.objects.create_user('carla')
        url = f'/archive/{self.document.id}'
        self.assertNotContains(self.other.get(url), 'Berechtigungen')
        self.other.post(url, self.form_data(**{
            f'permission-user_{carla.id}': 'view', 'permission-owner': self.ben.id}))
        self.document.refresh_from_db()
        self.assertEqual((self.document.permissions.count(), self.document.owner), (1, self.user))

    def test_only_superuser_changes_owner(self):
        url = f'/archive/{self.document.id}'
        data = self.form_data(**{'permission-owner': self.ben.id})
        self.client.post(url, data)
        self.document.refresh_from_db()
        self.assertEqual(self.document.owner, self.user)
        self.client.force_login(User.objects.create_superuser('admin'))
        self.client.post(url, data)
        self.document.refresh_from_db()
        self.assertEqual(self.document.owner, self.ben)

    def test_admin(self):
        User.objects.filter(username='ben').update(is_staff=True)
        self.ben.user_permissions.set(Permission.objects.filter(content_type__app_label='ocr'))
        urls = ['/admin/ocr/document/', f'/admin/ocr/document/{self.document.id}/change/', '/admin/ocr/version/']
        for url in urls:
            self.assertEqual(self.other.get(url).status_code, 403, url)
        self.assertEqual(self.other.get('/admin/ocr/tag/').status_code, 200)
        User.objects.filter(username='ben').update(is_superuser=True)
        for url in urls:
            self.assertEqual(self.other.get(url).status_code, 200, url)

    def test_deleted_user(self):
        self.user.delete()
        self.document.refresh_from_db()
        self.assertIsNone(self.document.owner)
        self.assert_access(self.other, view=False, edit=False)


class TrashTests(PermissionTestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser('admin')
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        self.url = f'/archive/{self.document.id}'

    def trash(self):
        Document.objects.update(deleted_at=timezone.now(), deleted_by=self.user)

    def files(self):
        return sorted(
            os.path.relpath(os.path.join(root, name), self.media).replace(os.sep, '/')
            for root, folders, files in os.walk(self.media) for name in files + folders)

    def names(self, client, query):
        return sorted(doc.name for doc in client.get('/?' + query).context['docs'])

    def test_move_to_trash_and_restore(self):
        files = self.files()
        for client in (self.client, self.admin_client):
            response = client.post(self.url + '/trash?search=ert&status=3')
            self.assertEqual(response['Location'], '/?search=ert&status=3')
            self.document.refresh_from_db()
            self.assertIsNotNone(self.document.deleted_at)
            client.post(self.url + '/trash')  # double click
            client.post(self.url + '/restore')
            self.document.refresh_from_db()
            self.assertEqual((self.document.deleted_at, self.document.deleted_by), (None, None))
        self.assertEqual(self.files(), files)

    def test_who_may_delete(self):
        for can_edit in (None, False, True):
            if can_edit is not None:
                DocumentPermission.objects.all().delete()
                self.grant(user=self.ben, can_edit=can_edit)
                self.assertNotContains(self.other.get(self.url), 'deleteModal')
            for action in ('trash', 'restore'):
                response = self.other.post(f'{self.url}/{action}')
                self.assertEqual(response.status_code, 404 if can_edit is None else 403)
        self.document.refresh_from_db()
        self.assertIsNone(self.document.deleted_at)
        self.assertContains(self.client.get(self.url), 'deleteModal')
        self.assertEqual(self.client.get(self.url + '/trash').status_code, 405)

    def test_shared_document_disappears(self):
        self.grant(user=self.ben, can_edit=True)
        self.assert_access(self.other, view=True, edit=True)
        self.other.get('/')  # shows the pending message about the document
        Document.objects.update(notes='')
        self.trash()
        self.assert_access(self.other, view=False, edit=False)
        self.assertEqual(self.other.post(self.url + '/restore').status_code, 404)
        for query in ('trash=only', 'trash=include', 'trash=x'):
            self.assertEqual(self.names(self.other, query), [])

    def test_owner_and_admin_see_trash(self):
        self.trash()
        for client in (self.client, self.admin_client):
            self.assertNotContains(client.get('/tags/'), 'Vertrag')  # resubmission
            for url in self.file_urls + [self.url]:
                response = client.get(url)
                self.assertEqual(response.status_code, 200, url)
                response.close()
            # has to be restored first
            self.assertEqual(client.post(self.url, self.form_data(name='Neu')).status_code, 403)
            self.assertEqual(client.post(self.url + '/ocr').status_code, 404)
        self.start_ocr.assert_not_called()
        self.assertNotContains(self.client.get(self.url), 'Endgültig löschen')
        self.assertContains(self.admin_client.get(self.url), 'Endgültig löschen')

    def test_filter(self):
        self.trash()
        self.make_document('Vertrag neu', status=self.status)
        self.make_document('Brief')
        for client in (self.client, self.admin_client):
            for query, names in [
                ('', ['Brief', 'Vertrag neu']), ('trash=', ['Brief', 'Vertrag neu']),
                ('trash=only', ['Vertrag']), ('trash=include', ['Brief', 'Vertrag neu']),
                ('search=vertrag', ['Vertrag neu']), ('search=vertrag&trash=only', ['Vertrag']),
                ('search=brief&trash=only', []), ('status=3&trash=only', ['Vertrag']),
                ('status=1&trash=only', []),
            ]:
                self.assertEqual(self.names(client, query), names, query)
        response = self.client.get('/?trash=only')
        self.assertContains(response, 'Im Papierkorb seit')
        self.assertContains(response, '<h3 style="color: darkred;"><i class="bi bi-trash3-fill"></i> Papierkorb</h3>')
        # the live filter stays in the trash
        self.assertContains(response, '<input type="hidden" name="trash" value="only">')
        self.assertNotContains(response, 'id="selection_toolbar"')
        response = self.client.get('/')
        self.assertNotContains(response, 'name="trash"')
        self.assertContains(response, 'id="selection_toolbar"')

    def test_only_admins_delete_permanently(self):
        files = self.files()
        # not in the trash
        self.assertEqual(self.admin_client.post(self.url + '/purge').status_code, 404)
        self.trash()
        self.assertEqual(self.client.post(self.url + '/purge').status_code, 403)
        self.assertEqual(self.other.post(self.url + '/purge').status_code, 403)
        self.assertEqual(self.admin_client.get(self.url + '/purge').status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.post(self.url + '/purge').status_code, 302)
        self.assertTrue(Document.objects.exists())
        self.assertEqual(self.files(), files)

    def test_delete_permanently(self):
        other = self.make_document('Anderes')
        thumbnails = [processing.thumbnail_path(obj) for obj in (self.document, Version.objects.get(), other)]
        os.makedirs(os.path.dirname(thumbnails[0]))
        for path in thumbnails:
            open(path, 'wb').close()
        self.trash()
        self.grant(user=self.ben)
        response = self.admin_client.post(self.url + '/purge?trash=only')
        self.assertEqual(response['Location'], '/?trash=only')
        self.assertEqual((Document.objects.get(), Version.objects.count()), (other, 0))
        self.assertEqual(self.files(), sorted([
            'data', f'data/{other.filefolder}', f'data/{other.filefolder}/a.pdf', 'inbox', 'thumbs',
            'thumbs/' + os.path.basename(thumbnails[2])]))

    def test_file_cannot_be_removed(self):
        self.trash()
        with mock.patch('ocr.processing.os.remove', side_effect=PermissionError):
            response = self.admin_client.post(self.url + '/purge', follow=True)
        self.assertContains(response, 'wurde nicht gelöscht')
        self.assertEqual((Document.objects.count(), Version.objects.count()), (1, 1))

    def test_never_removes_other_files(self):
        secret = os.path.join(self.media, 'secret.pdf')
        open(secret, 'wb').close()
        self.trash()
        # wrong entries, only possible in the admin
        Version.objects.create(docid=self.document.id, date=timezone.now(), filefolder='..', filename='secret.pdf')
        shared = self.make_document('Gleiche Datei')
        Version.objects.create(
            docid=self.document.id, date=timezone.now(), filefolder=shared.filefolder, filename='a.pdf')
        with self.assertLogs('ocr.processing', 'ERROR'):
            self.admin_client.post(self.url + '/purge')
        self.assertFalse(Document.objects.filter(pk=self.document.pk).exists())
        self.assertTrue(os.path.exists(secret) and os.path.exists(shared.path))

    def test_django_admin_removes_files(self):
        second = self.make_document('Zweites')
        self.admin_client.post(f'/admin/ocr/document/{self.document.id}/delete/', {'post': 'yes'})
        self.admin_client.post('/admin/ocr/document/', {
            'action': 'delete_selected', '_selected_action': [second.id], 'post': 'yes'})
        self.assertEqual((Document.objects.count(), Version.objects.count()), (0, 0))
        self.assertEqual(self.files(), ['data', 'inbox'])


class SetupTests(DMSTestCase):
    def test_default_status(self):
        self.assertEqual(list(Status.objects.order_by('id').values_list('id', 'status')),
                         [(1, 'Erledigt'), (2, 'Offen'), (3, 'Wiedervorlage')])
        self.assertContains(self.client.get(self.upload()), '>Offen</option>')

    def test_default_status_keeps_existing_entries(self):
        migration = import_module('ocr.migrations.0018_default_status')
        Status.objects.exclude(id=1).delete()
        migration.create_default_status(apps, None)
        self.assertEqual(Status.objects.count(), 1)

    def test_create_first_admin(self):
        output = StringIO()
        values = {'DJANGO_SUPERUSER_USERNAME': 'chef', 'DJANGO_SUPERUSER_PASSWORD': ''}
        with mock.patch.dict(os.environ, values):
            call_command('create_first_admin', stdout=output, stderr=output)
            self.assertIn('No administrator created', output.getvalue())
            os.environ['DJANGO_SUPERUSER_PASSWORD'] = 'erstes'
            call_command('create_first_admin', stdout=output)
            os.environ['DJANGO_SUPERUSER_PASSWORD'] = 'zweites'
            call_command('create_first_admin', stdout=output)
        admin = User.objects.get(is_superuser=True)
        self.assertEqual((admin.username, admin.check_password('erstes')), ('chef', True))

    def test_env(self):
        with mock.patch.dict(os.environ, {'X': ' a, b,', 'B': 'off', 'E': '', 'W': 'vielleicht'}):
            self.assertEqual(env_list('X'), ['a', 'b'])
            self.assertEqual((env_bool('B', True), env_bool('E', True), env_bool('MISSING', False)),
                             (False, True, False))
            self.assertEqual(env('E', 'default'), 'default')
            with self.assertRaises(ImproperlyConfigured):
                env_bool('W', True)


class InboxTests(DMSTestCase):
    def setUp(self):
        super().setUp()
        self.ben = User.objects.create_user('ben')
        self.other = Client()
        self.other.force_login(self.ben)
        self.admin_client = Client()
        self.admin_client.force_login(User.objects.create_superuser('chef'))
        self.uploads = os.path.join(self.media, 'uploads', str(self.user.pk))

    def test_upload_and_archive(self):
        for _ in range(2):
            url = self.upload('Schöner_Brief.pdf')
            self.assertEqual(url, reverse('inbox_file', args=['upload', 'Schöner_Brief.pdf']))
            response = self.client.get(url)
            self.assertContains(response, 'value="Schöner Brief"')
            self.assertContains(response, f'data-url="{url}/suggestions"')
            self.assertRedirects(self.client.post(url, self.form_data()), '/')
        first, second = Document.objects.order_by('id')
        self.assertEqual((first.owner, first.filename), (self.user, 'Schöner_Brief.pdf'))
        self.assertNotEqual(first.filefolder, second.filefolder)
        self.assertEqual(self.start_ocr.call_count, 2)
        self.assertEqual(os.listdir(self.uploads), [])
        response = self.client.get(reverse('download', args=[first.filefolder, first.filename]))
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertEqual(response['X-Frame-Options'], 'SAMEORIGIN')
        self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF-'))

    def test_upload_rejects_other_files(self):
        for name, content in [('a.pdf', b'<html>'), ('a.html', b'%PDF-<script>')]:
            response = self.client.post('/inbox/upload', {'file': SimpleUploadedFile(name, content)})
            self.assertEqual(response.status_code, 400)
            self.assertIn('nicht um eine lesbare PDF-Datei', response.json()['error'])
        self.assertEqual(self.client.post('/inbox/upload').status_code, 400)
        self.assertEqual(self.client.get('/inbox/upload').status_code, 405)
        self.assertFalse(os.path.exists(self.uploads))

    def test_upload_needs_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post('/inbox/upload', {
            'file': SimpleUploadedFile('a.pdf', make_pdf())}).status_code, 403)

    def test_same_name(self):
        for content in (b'%PDF-1', b'%PDF-2', b'%PDF-3'):
            self.upload('Scan.pdf', content)
        self.assertEqual(sorted(os.listdir(self.uploads)), ['Scan (2).pdf', 'Scan (3).pdf', 'Scan.pdf'])
        with open(os.path.join(self.uploads, 'Scan.pdf'), 'rb') as f:
            self.assertEqual(f.read(), b'%PDF-1')

    def test_clean_name(self):
        for name, expected in [
                ('Brief.PDF', 'Brief.pdf'), ('a:b?.pdf', 'a_b_.pdf'), ('CON.pdf', '_CON.pdf'), (' .pdf', 'Dokument.pdf'),
                ('.versteckt.pdf', 'versteckt.pdf'), ('O\u0308l 50%.pdf', 'Öl 50%.pdf'), ('Konto.pdf', 'Konto.pdf')]:
            self.assertEqual(inbox.clean_name(name), expected)
        name = inbox.clean_name('ß€' * 300 + '.pdf')
        self.assertLess(len(name.encode()), 255)
        self.assertEqual(self.client.get(self.upload('100% #1 & mehr?.pdf')).status_code, 200)

    def test_date_of_the_original(self):
        modified = timezone.make_aware(datetime(2024, 5, 6, 12)).timestamp()
        self.assertContains(self.client.get(self.upload(modified=int(modified * 1000))), 'value="2024-05-06"')
        today = f'value="{timezone.localdate().isoformat()}"'
        for value in ('', 'x', '-1', '9' * 400, int(timezone.now().timestamp() + 10 ** 6) * 1000):
            self.assertContains(self.client.get(self.upload(modified=value)), today, msg_prefix=str(value)[:20])
        # the list shows when it has been uploaded
        self.assertNotContains(self.client.get('/inbox/'), '06.05.24')

    def test_uploads_are_private(self):
        url = self.upload('Geheim.pdf')
        self.ben.user_permissions.add(Permission.objects.get(codename='access_scaninput'))
        for client in (self.other, self.admin_client):
            self.assertNotContains(client.get('/inbox/'), 'Geheim')
            for page in ('/pdf', '/thumbnail', '/suggestions'):
                self.assertEqual(client.get(url + page).status_code, 404, page)
            client.post(url, self.form_data())
            client.post(url + '/discard')
            self.assertFalse(Document.objects.exists())
            self.assertEqual(os.listdir(self.uploads), ['Geheim.pdf'])
        self.assertContains(self.client.get('/inbox/'), 'Geheim.pdf')

    def test_same_file_of_two_users(self):
        # the saved preview image and text must not be those of the other user
        paths = []
        for client in (self.client, self.other):
            self.upload('Scan.pdf', b'%PDF-1', client, modified=1700000000000)
        for user in (self.user, self.ben):
            paths.append(processing.inbox_thumbnail_path(inbox.get_file('upload', 'Scan.pdf', user).path))
        self.assertNotEqual(*paths)
        # the page of one user keeps those of the others
        os.makedirs(os.path.dirname(paths[0]))
        for path in paths:
            open(path, 'wb').close()
        self.other.get('/inbox/')
        self.assertEqual(len(os.listdir(os.path.dirname(paths[0]))), 2)
        self.client.post('/inbox/upload/Scan.pdf/discard')
        self.other.get('/inbox/')
        self.assertEqual(os.listdir(os.path.dirname(paths[0])), [os.path.basename(paths[1])])

    def test_scans_need_permission(self):
        self.make_scan('a.pdf')
        self.upload('eigene.pdf', client=self.other)
        for url in INBOX_URLS[:5]:
            for method in (self.other.get, self.other.post):
                if not url.endswith('/discard') or method == self.other.post:
                    self.assertEqual(method(url).status_code, 403, url)
        response = self.other.get('/inbox/')
        self.assertNotContains(response, '/inbox/scan/')
        self.assertContains(response, 'eigene.pdf')
        self.assertContains(response, 'id="inbox_count" title="Noch nicht archivierte Dateien">1<')
        self.assertContains(self.client.get('/inbox/'), '/inbox/scan/a.pdf')
        group = Group.objects.create(name='Sekretariat')
        group.permissions.add(Permission.objects.get(codename='access_scaninput'))
        self.ben.groups.add(group)
        self.assertContains(self.other.get('/inbox/'), '/inbox/scan/a.pdf')
        self.assertRedirects(self.other.get('/scaninput/'), '/inbox/')

    def test_scans_for_all(self):
        self.make_scan()
        upload = self.upload('Privat.pdf')
        with override_settings(SCANINPUT_FOR_ALL=True):
            page = self.other.get('/inbox/')
            self.assertContains(page, 'scan.pdf')
            self.assertNotContains(page, 'Privat.pdf')
            response = self.other.get('/inbox/scan/scan.pdf/pdf')
            self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF-'))
            response.close()  # Windows can't move an open file
            # still protected: uploads of others, deleting, the templates and visitors
            self.assertRedirects(self.other.get(upload), '/inbox/')
            self.assertEqual(self.other.get(upload + '/pdf').status_code, 404)
            self.other.post('/inbox/scan/scan.pdf/discard')
            self.assertTrue(os.path.exists(os.path.join(self.media, 'inbox', 'scan.pdf')))
            self.assertEqual(self.other.get('/templates/').status_code, 403)
            for url in ('/inbox/', '/inbox/scan/scan.pdf', '/inbox/scan/scan.pdf/pdf', '/inbox/scan/scan.pdf/thumbnail'):
                self.assertIn('/accounts/login/', Client().get(url).url)
            self.assertRedirects(self.other.post('/inbox/scan/scan.pdf', self.form_data()), '/')
            self.assertEqual(Document.objects.get().owner, self.ben)

    def test_archive_scan(self):
        path = self.make_scan('scan 1.pdf')
        tag = Tag.objects.create(tag='Haus')
        self.client.post('/inbox/scan/scan 1.pdf', self.form_data(tags=[tag.id]))
        document = Document.objects.get()
        self.assertEqual(document.tags.get(), tag)
        self.assertTrue(os.path.isfile(document.path))
        self.assertTrue(os.path.samefile(document.path, document.file.path))
        self.assertFalse(os.path.exists(path))
        # archived a second time, e.g. by someone else
        for response in (self.client.get('/inbox/scan/scan 1.pdf', follow=True),
                         self.client.post('/inbox/scan/scan 1.pdf', self.form_data(), follow=True)):
            self.assertRedirects(response, '/inbox/')
            self.assertContains(response, 'liegt nicht mehr in der Inbox')
        self.assertEqual(Document.objects.count(), 1)

    def test_file_cannot_be_moved(self):
        path = self.make_scan()
        for error, message in ((PermissionError, 'wurde nicht archiviert'), (FileNotFoundError, 'nicht mehr in der')):
            with mock.patch('ocr.inbox.shutil.move', side_effect=error):
                response = self.client.post('/inbox/scan/scan.pdf', self.form_data(name='Meiner'), follow=True)
            self.assertContains(response, message)
            self.assertFalse(Document.objects.exists())
            self.assertTrue(os.path.exists(path))
            self.assertEqual(os.listdir(os.path.join(self.media, 'data')), [])
        self.start_ocr.assert_not_called()

    def test_save_and_next(self):
        for number in (1, 2, 3):
            self.upload(f'{number}.pdf')
        with mock.patch('ocr.inbox.creation_time', side_effect=lambda path: datetime(2026, 1, int(os.path.basename(path)[0]))):
            self.assertEqual([file.name for file in self.client.get('/inbox/').context['inbox_files']],
                             ['3.pdf', '2.pdf', '1.pdf'])
            self.assertContains(self.client.get('/inbox/upload/2.pdf'), 'name="next"')
            for name, following in (('2', '/inbox/upload/1.pdf'), ('1', '/inbox/upload/3.pdf')):
                self.assertRedirects(
                    self.client.post(f'/inbox/upload/{name}.pdf', self.form_data(next=1)), following)
            self.assertNotContains(self.client.get('/inbox/upload/3.pdf'), 'name="next"')
            self.assertRedirects(self.client.post('/inbox/upload/3.pdf', self.form_data(next=1)), '/inbox/')

    def test_discard(self):
        scan = self.make_scan()
        url = self.upload()
        self.assertContains(self.client.get('/inbox/'), '/discard"', 1)
        self.assertContains(self.client.get(url), '/discard"')
        self.assertNotContains(self.client.get('/inbox/scan/scan.pdf'), '/discard"')
        self.assertEqual(self.client.get(url + '/discard').status_code, 405)
        self.assertContains(self.client.post(url + '/discard', follow=True), 'wurde gelöscht')
        self.assertEqual(os.listdir(self.uploads), [])
        # scans can only be deleted by administrators
        self.assertEqual(self.client.post('/inbox/scan/scan.pdf/discard').status_code, 403)
        self.assertTrue(os.path.exists(scan))
        with mock.patch('ocr.views.os.remove', side_effect=PermissionError):
            self.assertContains(
                self.admin_client.post('/inbox/scan/scan.pdf/discard', follow=True), 'wurde nicht gelöscht')
        self.admin_client.post('/inbox/scan/scan.pdf/discard')
        self.assertFalse(os.path.exists(scan))

    def test_files_of_the_system_are_hidden(self):
        for name in ('Thumbs.db', 'desktop.ini', '.DS_Store'):
            self.make_scan(name, b'')
        self.assertContains(self.client.get('/inbox/'), 'Die Inbox ist leer')
        self.assertEqual(inbox.count_files(self.user), 0)


class DocumentTests(DMSTestCase):
    def test_names_are_escaped(self):
        self.client.post(self.upload(), self.form_data(name='<script>x</script>'))
        self.assertNotContains(self.client.get('/'), '<script>x</script>')

    def test_new_version(self):
        document = self.make_document()
        for _ in range(2):
            response = self.client.post(
                f'/archive/{document.id}?form_submitted=1&search=a+b',
                self.form_data(file=SimpleUploadedFile('neu.pdf', make_pdf())))
            self.assertEqual(response['Location'], '/?form_submitted=1&search=a+b')
        self.assertEqual(
            list(Version.objects.values_list('version', 'filename')), [(1, 'a.pdf'), (2, 'neu.pdf')])
        for version in Version.objects.all():
            response = self.client.get(reverse('download', args=[version.filefolder, version.filename]))
            self.assertEqual(response.status_code, 200)
            response.close()
        self.assertContains(self.client.get(f'/archive/{document.id}'), 'Version 2')

    def test_edit_without_file(self):
        document = self.make_document()
        tag = Tag.objects.create(tag='Haus')
        self.client.post(f'/archive/{document.id}', self.form_data(name='Neu', tags=[tag.id]))
        document.refresh_from_db()
        self.assertEqual((document.name, document.filename, document.tags.get()), ('Neu', 'a.pdf', tag))
        self.assertFalse(Version.objects.exists())
        self.start_ocr.assert_not_called()
        self.assertEqual(self.client.get('/archive/999').status_code, 404)

    def test_no_access_outside_of_the_folders(self):
        secret = os.path.join(self.media, 'secret.pdf')
        open(secret, 'wb').close()
        for source in ('scan', 'upload'):
            for name in ['..%2Fsecret.pdf', '..%5Csecret.pdf', '%2e%2e', secret.replace('\\', '%5C').replace('/', '%2F')]:
                url = f'/inbox/{source}/{name}'
                self.assertIn(self.client.post(url, self.form_data()).status_code, (302, 404), url)
                self.assertIn(self.client.post(url + '/discard').status_code, (302, 404), url)
                for page in ('/pdf', '/thumbnail', '/suggestions'):
                    self.assertEqual(self.client.get(url + page).status_code, 404, url + page)
        for url in ['/download/../secret.pdf', '/download/%2e%2e/secret.pdf', '/download/x/..%5C..%5Csecret.pdf',
                    '/download/..%5C..%5C/secret.pdf', '/inbox/andere/a.pdf/pdf']:
            self.assertEqual(self.client.get(url).status_code, 404, url)
        self.assertTrue(os.path.exists(secret))
        self.assertFalse(Document.objects.exists())

    def test_search(self):
        person = Person.objects.create(person='Meier')
        haus, auto = Tag.objects.create(tag='Haus'), Tag.objects.create(tag='Auto')
        both = self.make_document('Rechnung', text='Strom', person=person)
        both.tags.add(haus, auto)
        self.make_document('Rechnung', text='Wasser').tags.add(haus)
        brief, offen = self.doctype.id, Status.objects.get(status='Offen').id
        for query, count in [
            ('search=rechnung', 2), ('search=strom+rechnung', 1), ('search=rechnung+strom', 1),
            ('search=gas+rechnung', 0), ('search=', 2), ('', 2),
            (f'tag={haus.id}', 2), (f'tag={haus.id}&tag={auto.id}', 1), (f'person={person.id}', 1),
            ('status=1', 2), (f'status={offen}', 0), (f'doctype={brief}&search=wasser', 1),
            ('status=&doctype=&person=', 2), ('status=x&tag=-1', 2), ('status=' + '9' * 30, 2),
        ]:
            response = self.client.get('/?' + query)
            self.assertEqual((len(response.context['docs']), response.context['count']), (count, count), query)
        self.assertContains(self.client.get('/?search=gas'), 'Keine Dokumente gefunden')
        # the selection is kept when the page is reloaded
        response = self.client.get(f'/?tag={haus.id}&person={person.id}')
        self.assertContains(response, f'<option value="{haus.id}" selected>Haus</option>', html=True)
        self.assertContains(response, f'<option value="{auto.id}">Auto</option>', html=True)
        self.assertContains(response, f'<option value="{person.id}" selected>Meier</option>', html=True)


class FolderTests(DMSTestCase):
    def setUp(self):
        super().setUp()
        self.finance = Folder.objects.create(name='Finanzen')
        self.bills = Folder.objects.create(name='Rechnungen', parent=self.finance)
        self.year = Folder.objects.create(name='2026', parent=self.bills)
        self.oil = Folder.objects.create(name='Öl')
        self.post = Folder.objects.create(name='Post')
        self.ben = User.objects.create_user('ben')
        self.other = Client()
        self.other.force_login(self.ben)

    def names(self, query, client=None):
        response = (client or self.client).get('/?' + query)
        return sorted(doc.name for doc in response.context['docs'])

    def test_tree(self):
        tree = get_tree()
        self.assertEqual([(folder.depth, folder.path) for folder in tree], [
            (0, 'Finanzen'), (1, 'Finanzen / Rechnungen'), (2, 'Finanzen / Rechnungen / 2026'),
            (0, 'Öl'), (0, 'Post')])
        self.assertEqual(subtree_ids(tree, self.finance.pk), {self.finance.pk, self.bills.pk, self.year.pk})
        self.assertEqual(subtree_ids(tree, self.year.pk), {self.year.pk})

    def test_filter(self):
        self.make_document('Alt', folder=self.bills)
        self.make_document('Neu', folder=self.year, text='Strom')
        self.make_document('Brief', folder=self.post)
        self.make_document('Lose')
        self.make_document('Weg', folder=self.bills, deleted_at=timezone.now())
        for query, names in [
            ('', ['Alt', 'Brief', 'Lose', 'Neu']), ('folder=', ['Alt', 'Brief', 'Lose', 'Neu']),
            (f'folder={self.finance.pk}', ['Alt', 'Neu']), (f'folder={self.year.pk}', ['Neu']),
            (f'folder={self.oil.pk}', []), ('folder=none', ['Lose']),
            (f'folder={self.finance.pk}&search=strom', ['Neu']), (f'folder={self.post.pk}&search=strom', []),
            (f'folder={self.finance.pk}&trash=only', ['Weg']),
            ('folder=99999', []), ('folder=x', ['Alt', 'Brief', 'Lose', 'Neu']),
        ]:
            self.assertEqual(self.names(query), names, query)
        response = self.client.get(f'/?folder={self.year.pk}')
        self.assertContains(response, 'Finanzen / Rechnungen / 2026')
        self.assertContains(response, f'name="folder" id="filter_folder" value="{self.year.pk}"')

    def test_numbers_only_count_visible_documents(self):
        self.make_document('Geheim', folder=self.year)
        shared = self.make_document('Geteilt', folder=self.bills)
        group = Group.objects.create(name='Team')
        self.ben.groups.add(group)
        # found twice, must only count once
        DocumentPermission.objects.create(document=shared, user=self.ben)
        DocumentPermission.objects.create(document=shared, group=group)
        self.make_document('Lose')
        self.make_document('Weg', folder=self.bills, deleted_at=timezone.now())
        for user, finance, bills, year, without, total in [
                (self.user, 2, 2, 1, 1, 3), (self.ben, 1, 1, 0, 0, 1)]:
            tree = get_tree_for(user)
            numbers = {folder.pk: folder.number for folder in tree['folders']}
            self.assertEqual(
                [numbers[self.finance.pk], numbers[self.bills.pk], numbers[self.year.pk], numbers[self.oil.pk]],
                [finance, bills, year, 0])
            self.assertEqual((tree['without_folder'], tree['all']), (without, total))
        self.assertEqual(self.names(f'folder={self.finance.pk}', self.other), ['Geteilt'])

    def move(self, documents, folder, client=None):
        return (client or self.client).post('/archive/move', {
            'document': [getattr(document, 'pk', document) for document in documents], 'folder': folder}).status_code

    def test_move(self):
        one, two = self.make_document('Eins'), self.make_document('Zwei', folder=self.post)
        date_before = one.date
        self.assertEqual(self.move([one, two], self.year.pk), 200)
        for document in (one, two):
            document.refresh_from_db()
            self.assertEqual(document.folder, self.year)
        self.assertEqual(one.date, date_before)
        self.assertEqual(self.move([one], 'none'), 200)
        one.refresh_from_db()
        self.assertIsNone(one.folder)

        for documents, folder, status in [
                ([], self.year.pk, 400), ([one], '', 400), ([one], 'x', 400), ([one], 99999, 404),
                ([one, 99999], self.year.pk, 403)]:
            self.assertEqual(self.move(documents, folder), status)
        one.refresh_from_db()
        self.assertIsNone(one.folder)
        self.assertEqual(self.client.get('/archive/move').status_code, 405)

    def test_move_needs_permission(self):
        readable, editable, trash = [self.make_document(name) for name in ('Lesen', 'Bearbeiten', 'Weg')]
        hidden = self.make_document('Geheim')
        DocumentPermission.objects.create(document=readable, user=self.ben)
        for document in (editable, trash):
            DocumentPermission.objects.create(document=document, user=self.ben, can_edit=True)
        Document.objects.filter(pk=trash.pk).update(deleted_at=timezone.now())
        for documents in ([readable], [hidden], [trash], [editable, readable]):
            self.assertEqual(self.move(documents, self.post.pk, self.other), 403)
        # documents in the trash can't be moved by the owner either
        self.assertEqual(self.move([trash], self.post.pk), 403)
        self.assertFalse(Document.objects.exclude(folder=None).exists())
        self.assertEqual(self.move([editable], self.post.pk, self.other), 200)
        self.assertEqual(self.move([editable], self.oil.pk, Client()), 302)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(self.move([editable], self.oil.pk, csrf), 403)
        editable.refresh_from_db()
        self.assertEqual(editable.folder, self.post)

        page = self.other.get('/').content.decode()
        self.assertEqual(page.count('draggable="true"'), 1)
        self.assertIn(f'data-document="{editable.pk}"', page)

    def test_edit_document(self):
        document = self.make_document(folder=self.bills)
        url = f'/archive/{document.pk}'
        field = self.client.get(url).context['form']['folder']
        self.assertEqual([option.data['label'] for option in field.subwidgets][1:], [
            'Finanzen', 'Finanzen / Rechnungen', 'Finanzen / Rechnungen / 2026', 'Öl', 'Post'])
        self.client.post(url, self.form_data(folder=self.year.pk))
        document.refresh_from_db()
        self.assertEqual(document.folder, self.year)
        self.client.post(url, self.form_data(folder=''))
        document.refresh_from_db()
        self.assertIsNone(document.folder)

    def test_upload(self):
        self.client.post(self.upload(), self.form_data(folder=self.post.pk))
        self.assertEqual(Document.objects.get().folder, self.post)

    def test_manage(self):
        self.assertEqual(self.client.post('/folders/', {
            'save_new': 'save_new', 'name': '2027', 'parent': self.bills.pk}).status_code, 302)
        new = Folder.objects.get(name='2027')
        self.assertEqual(new.parent, self.bills)
        self.client.post('/folders/', {'save_edited': new.pk, 'name': 'Archiv', 'parent': ''})
        new.refresh_from_db()
        self.assertEqual((new.name, new.parent), ('Archiv', None))
        # saving without changes is no duplicate of itself
        self.assertEqual(self.client.post(
            '/folders/', {'save_edited': new.pk, 'name': 'Archiv', 'parent': ''}).status_code, 302)

        for values, error in [
            ({'save_edited': self.finance.pk, 'name': 'Finanzen', 'parent': self.finance.pk}, 'in sich selbst'),
            ({'save_edited': self.finance.pk, 'name': 'Finanzen', 'parent': self.year.pk}, 'in sich selbst'),
            ({'save_new': 'save_new', 'name': 'ÖL', 'parent': ''}, 'schon einen Ordner'),
            ({'save_edited': new.pk, 'name': 'post', 'parent': ''}, 'schon einen Ordner'),
        ]:
            self.assertContains(self.client.post('/folders/', values), error)
        self.assertEqual(Folder.objects.count(), 6)
        self.finance.refresh_from_db()
        self.assertIsNone(self.finance.parent)
        # the same name is possible somewhere else
        self.assertEqual(self.client.post(
            '/folders/', {'save_new': 'save_new', 'name': 'Post', 'parent': self.oil.pk}).status_code, 302)

    def test_only_empty_folders_can_be_deleted(self):
        document = self.make_document(folder=self.year, deleted_at=timezone.now())
        for folder in (self.finance, self.year):
            self.client.post('/folders/', {'delete': folder.pk})
            self.assertTrue(Folder.objects.filter(pk=folder.pk).exists())
        self.assertEqual(self.client.get('/folders/').content.decode().count('data-bs-target="#deleteModal"'), 2)
        processing.purge(document)
        self.client.post('/folders/', {'delete': self.year.pk})
        self.assertFalse(Folder.objects.filter(pk=self.year.pk).exists())

    def test_resubmissions_in_navigation(self):
        document = self.make_document('Fällig', status=self.resubmission, resubmission=date(2020, 1, 1))
        for url in ('/', '/folders/', '/tags/'):
            response = self.client.get(url)
            self.assertContains(response, f'<a class="dropdown-item rounded px-2 py-2 d-flex align-items-start gap-2 text-wrap" href="/archive/{document.pk}">')
            self.assertContains(response, 'Tagen fällig')
        for days, text in ((0, 'heute fällig'), (1, 'seit 1 Tag fällig')):
            Document.objects.update(resubmission=date.today() - timedelta(days=days))
            self.assertContains(self.client.get('/tags/'), text)


class CategoryTests(DMSTestCase):
    pages = [
        ('/tags/', Tag, 'tag', 'tag', 'Neuen Tag erstellen'),
        ('/doctypes/', Doctype, 'doctype', 'doctype', 'Neue Dokumentenart erstellen'),
        ('/persons/', Person, 'person', 'person', 'Neue Person erstellen'),
    ]

    def test_manage(self):
        for url, model, field, parameter, title in self.pages:
            with self.subTest(url):
                response = self.client.get(url)
                self.assertContains(response, f'id="editTitle">{title}</h5>')
                # the search is kept
                self.assertRedirects(
                    self.client.post(url + '?search=x', {'save_new': 'save_new', field: 'Zwei'}), url + '?search=x')
                obj = model.objects.get(**{field: 'Zwei'})
                self.client.post(url, {'save_edited': obj.pk, field: 'Drei'})
                obj.refresh_from_db()
                self.assertEqual(str(obj), 'Drei')
                count = model.objects.count()
                for values in ({'save_new': 'save_new', field: 'DREI'}, {'save_new': 'save_new', field: ''},
                               {'save_new': 'save_new', field: 'x' * 60}):
                    self.assertContains(self.client.post(url, values), 'alert-danger')
                self.assertEqual(model.objects.count(), count)
                # a different case of the own name is fine
                self.assertEqual(self.client.post(url, {'save_edited': obj.pk, field: 'drei'}).status_code, 302)
                self.client.post(url, {'delete': obj.pk})
                self.assertFalse(model.objects.filter(pk=obj.pk).exists())
                for action in ('delete', 'save_edited'):
                    for value in (obj.pk, 'x', ''):
                        self.assertEqual(self.client.post(url, {action: value, field: 'a'}).status_code, 404)

    def test_used_entries(self):
        person, tag = Person.objects.create(person='Meier'), Tag.objects.create(tag='Haus')
        Tag.objects.create(tag='Frei')
        # hidden from other users and in the trash, but still used
        document = self.make_document(person=person, deleted_at=timezone.now())
        document.tags.add(tag)
        self.client.force_login(User.objects.create_user('ben'))
        for url, obj, parameter in [
                ('/tags/', tag, 'tag'), ('/persons/', person, 'person'), ('/doctypes/', self.doctype, 'doctype')]:
            response = self.client.get(url)
            self.assertContains(response, f'href="/?{parameter}={obj.pk}" title="Im Archiv anzeigen">1 Dokument</a>')
            self.assertContains(self.client.post(url, {'delete': obj.pk}, follow=True), 'wird noch benutzt')
            obj.refresh_from_db()
        self.assertEqual(self.client.get('/tags/').content.decode().count(' data-unused>'), 1)

    def test_sorted(self):
        for name in ('Zebra', 'apfel', 'Öl', 'Post'):
            Tag.objects.create(tag=name)
        self.assertEqual([str(tag) for tag in self.client.get('/tags/').context['entries']],
                         ['apfel', 'Öl', 'Post', 'Zebra'])


class PreviewImageTests(DMSTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.make_scan('Scan für Öl.pdf')
        self.url = reverse('thumbnail_inbox', args=['scan', 'Scan für Öl.pdf'])
        self.thumbs = os.path.join(self.media, 'thumbs', 'inbox')

    def test_pages(self):
        document = self.make_document()
        self.assertContains(self.client.get(f'/archive/{document.pk}'), f'src="/thumbnail/{document.pk}?v=')
        for url in ('/inbox/', '/inbox/scan/Scan für Öl.pdf'):
            self.assertContains(self.client.get(url), f'src="{self.url}"')

    def test_permission(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.client.force_login(User.objects.create_user('ben'))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertFalse(os.path.exists(self.thumbs))

    def test_unknown_files(self):
        with open(os.path.join(self.media, 'secret.pdf'), 'wb') as f:
            f.write(make_pdf())
        for name in ('fehlt.pdf', '..', '..\\secret.pdf', '../secret.pdf'):
            self.assertEqual(self.client.get(f'/inbox/scan/{name}/thumbnail').status_code, 404, name)
        self.make_scan('kaputt.pdf', b'nichts')
        with self.assertLogs('ocr.processing', 'WARNING'):
            self.assertEqual(self.client.get('/inbox/scan/kaputt.pdf/thumbnail').status_code, 404)

    @skipUnless(shutil.which('pdftoppm'), 'Poppler is missing')
    def test_image(self):
        response = self.client.get(self.url)
        self.assertEqual((response.status_code, response['Content-Type']), (200, 'image/jpeg'))
        first = b''.join(response.streaming_content)
        self.assertEqual(Image.open(BytesIO(first)).width, processing.THUMBNAIL_WIDTH)
        self.assertEqual(self.client.get(self.url, HTTP_IF_NONE_MATCH=response['ETag']).status_code, 304)
        # a new file with the same name gets a new image, the old one is removed
        with open(self.path, 'wb') as f:
            f.write(make_pdf('Etwas ganz anderes mit mehr Text'))
        second = b''.join(self.client.get(self.url).streaming_content)
        self.assertNotEqual(first, second)
        self.assertEqual(len(os.listdir(self.thumbs)), 2)
        self.client.get('/inbox/')
        self.assertEqual(len(os.listdir(self.thumbs)), 1)
        os.remove(self.path)
        self.client.get('/inbox/')
        self.assertEqual(os.listdir(self.thumbs), [])


class SuggestionTests(DMSTestCase):
    today = date(2026, 12, 19)

    def setUp(self):
        super().setUp()
        self.path = self.make_scan("Anna's_Scan für_Öl.pdf")
        self.page = reverse('inbox_file', args=['scan', os.path.basename(self.path)])
        self.url = self.page + '/suggestions'

    def template(self, name='Vorlage', persons=(), tags=(), **kwargs):
        template = ArchiveTemplate.objects.create(name=name, **kwargs)
        template.persons.set(persons)
        template.tags.set(tags)
        return template

    def test_name(self):
        for filename, name in [
                ('Scan_2026_12.pdf', 'Scan 2026 12'), ('_a__b_.PDF', 'a b'), ('v1.2 Brief.pdf', 'v1.2 Brief'),
                ('ohne', 'ohne')]:
            self.assertEqual(suggest_name(filename), name)

    def test_find_dates(self):
        for text, expected in [
                ('Musterstadt, 18.12.2026', date(2026, 12, 18)),
                ('Musterstadt, den 8. Dezember 2026', date(2026, 12, 8)),
                ('Berlin, den 3. März 2025\nEinladung zum 14.4.2025', date(2025, 3, 3)),
                ('Datum: 18. 12. 2026', date(2026, 12, 18)),
                ('Datum 5.1.26', date(2026, 1, 5)),
                ('Rechnungsdatum 2026-11-30', date(2026, 11, 30)),
                ('am 01/12/2026 erstellt', date(2026, 12, 1)),
                # not the first one
                ('Geb. am 01.02.2010\nMax, geboren 01.02.2011\nBescheid vom 11.12.2026', date(2026, 12, 11)),
                ('Lieferdatum: 01.12.2026\nRechnungsdatum: 05.12.2026\nzahlbar bis 19.12.2026', date(2026, 12, 5)),
                ('Ihr Schreiben vom 01.12.2026\nBonn, 10.12.2026', date(2026, 12, 10)),
                ('Zeitraum 01.11.2026 - 30.11.2026\nKontoauszug\n02.12.2026\n', date(2026, 12, 2)),
                ('Elternabend am 20.01.2027\n10.12.2026', date(2026, 12, 10)),
                ('Rechnungsdatum\nKundennummer\n17.12.2026', date(2026, 12, 17)),
                # the only one
                ('Elternabend am 20.01.2027', date(2027, 1, 20)),
                # none
                ('geb. 01.02.2010', None), ('31.02.2026, 12.13.2026, 1.2.3, 192.168.10.12', None),
                ('Telefon 0123/12.12.20261, 12 Stück 2026', None), ('', None)]:
            with self.subTest(text):
                dates = find_dates(text, self.today)
                self.assertEqual(dates[0][0] if dates else None, expected)
        # all of them, each one once, the most likely first, but no date of birth
        self.assertEqual(find_dates(
            'geb. 01.02.2010\nLieferdatum: 01.12.2026\nRechnungsdatum:  05.12.2026 Seite 1\n'
            'zahlbar bis 19.12.2026\nRechnung vom 5. Dezember 2026', self.today), [
                (date(2026, 12, 5), 'Rechnungsdatum:'), (date(2026, 12, 1), 'Lieferdatum:'),
                (date(2026, 12, 19), 'zahlbar bis')])
        for text, label in [
                ('Rechnungsdatum\nKundennummer\n17.12.2026', 'Rechnungsdatum'), ('Kopf\n17.12.2026 Seite 1\nX', 'Seite 1'),
                ('17.12.2026', ''), ('Kopf\n17.12.2026\nFuß', ''),
                ('Wir bestätigen hiermit gerne Ihre Bestellung vom 17.12.2026', '… hiermit gerne Ihre Bestellung vom')]:
            self.assertEqual(find_dates(text, self.today), [(date(2026, 12, 17), label)])

    def test_find_term(self):
        text = 'rechnungsnummer 12 der stadtwerke\nmusterstadt, größe c++ (a.b)'
        for term, found in [
                ('Rechnung', False), ('Rechnung*', True), ('*NUMMER', True), ('Stadtwerke Musterstadt', True),
                ('GRÖSSE', False), ('Größe', True), ('a.b', True), ('axb', False), ('C++', True), ('(a.b)', True),
                ('12', True), ('1', False)]:
            # as in matching_templates
            self.assertEqual(find_term(term, text.casefold()), found or term == 'GRÖSSE', term)
        person = Person(person='Becker, Lars')
        for text, found in [('herr lars becker,', True), ('becker, lars', True), ('becker\nlars', True),
                            ('lars beckers', False), ('becker und lars', False)]:
            self.assertEqual(find_person(person, text), found, text)
        self.assertTrue(find_person(Person(person='Firma Öl'), 'die firma öl'))

    def test_templates(self):
        lars, eva = [Person.objects.create(person=name) for name in ('Becker, Lars', 'Wolf, Eva')]
        folder = Folder.objects.create(name='Strom')
        bill, power = [Tag.objects.create(tag=name) for name in ('Rechnung', 'Energie')]
        other = Doctype.objects.create(doctype='Rechnung')
        self.template('Allgemein', keywords='Rechnung\nMahnung', doctype=self.doctype, status=self.status, tags=[bill])
        self.template('Strom', keywords='Rechnung\nStadtwerke', match_all=True, doctype=other, folder=folder,
                      tags=[power])
        self.template('Personal', persons=[lars, eva])
        self.template('Leer', doctype=other)

        def check(text, templates, **values):
            result = suggest(text, self.today)
            self.assertEqual(result['templates'], templates)
            self.assertEqual(result['values'], {'docdate': '2026-12-19', **values})

        check('Nichts', [])
        check('', [])
        check('Mahnung', ['Allgemein'], doctype=self.doctype.pk, status=1, tags=[bill.pk])
        # the one with more matches wins, the tags are combined
        check('Rech-\nnung der STADTWERKE', ['Strom', 'Allgemein'],
              doctype=other.pk, folder=folder.pk, status=1, tags=[bill.pk, power.pk])
        check('Stadtwerke', [])
        check('Frau Eva Wolf', ['Personal'], person=eva.pk)
        # not clear which one
        check('Eva Wolf und Lars Becker', ['Personal'])
        self.template('Chefin', keywords='Eva', person=eva)
        check('Eva Wolf und Lars Becker', ['Personal', 'Chefin'], person=eva.pk)

    def test_page(self):
        response = self.client.get(self.page)
        self.assertContains(response, 'value="Anna&#x27;s Scan für Öl"')
        self.assertContains(response, f'value="{timezone.localdate().isoformat()}"')
        self.assertContains(response, 'id="suggestions"')
        # the input of the user is kept
        response = self.client.post(self.page, self.form_data(name='Meiner', status=''))
        self.assertContains(response, 'value="Meiner"')
        self.assertNotContains(response, 'id="suggestions"')

    def test_request(self):
        self.template(keywords='Rechnung', doctype=self.doctype)
        with mock.patch('ocr.views.read_inbox_text', return_value='Rechnung\nBonn, 10.12.2020'):
            response = self.client.get(self.url)
        self.assertEqual(response.json(), {
            'has_text': True, 'values': {'docdate': '2020-12-10', 'doctype': self.doctype.pk},
            'dates': [{'date': '2020-12-10', 'label': 'Bonn'}], 'templates': ['Vorlage'], 'persons': []})
        self.assertIn('no-store', response['Cache-Control'])
        for name in ('fehlt.pdf', '..', '../secret.pdf'):
            self.assertEqual(self.client.get(f'/inbox/scan/{name}/suggestions').status_code, 404, name)
        self.make_scan('kaputt.pdf', b'nichts')
        with self.assertLogs('ocr.processing', 'WARNING'):
            response = self.client.get('/inbox/scan/kaputt.pdf/suggestions')
        self.assertEqual(response.json(), {
            'has_text': False, 'values': {'docdate': timezone.localdate().isoformat()}, 'dates': [],
            'templates': [], 'persons': []})

    def test_person_without_template(self):
        lars, eva, becker, school, power = [Person.objects.create(person=name) for name in (
            'Becker, Lars', 'Wolf, Eva-Maria', 'Becker', 'Schule', 'Stadtwerke Bonn')]
        self.template('Schulmanager', keywords='Schulmanager')
        for text, persons in [
                ('Schulmanager\nErziehungsberechtigte von Lars Becker,\nbitte', [lars]),
                ('An Becker, Lars (07B)', [lars]), ('Lars\nBecker', [lars]), ('Eva-Maria Wolf;', [eva]),
                # full names are preferred, others are only found alone
                ('Schule: Herr Becker, Lars Becker.', [lars]), ('Herr Becker', [becker]),
                ('Schule, Frau Becker', [becker, school]),
                ('Stadtwerke Bonn an Lars Becker', [lars, power]), ('Larsen Becker-Wolf und Eva', [becker]),
                ('niemand', [])]:
            with self.subTest(text):
                result = suggest(text, self.today)
                self.assertEqual(result['persons'], [person.person for person in persons])
                self.assertEqual(result['values'].get('person'), persons[0].pk if len(persons) == 1 else None)
        # the person of a template wins
        self.template('Strom', keywords='Stadtwerke*', person=power)
        result = suggest('Stadtwerke Bonn an Lars Becker', self.today)
        self.assertEqual((result['values']['person'], result['persons']), (power.pk, []))

    def test_permission(self):
        template = self.template(keywords='Geheim', doctype=self.doctype)
        self.client.force_login(User.objects.create_user('ben'))
        for url in (self.url, '/templates/', '/templates/new', f'/templates/{template.pk}'):
            self.assertEqual(self.client.get(url).status_code, 403, url)
        self.assertEqual(self.client.post(f'/templates/{template.pk}', {'delete': 1}).status_code, 403)
        self.assertNotContains(self.client.get('/tags/'), 'Archivierungsvorlagen')
        self.client.force_login(self.user)
        self.assertContains(self.client.get('/tags/'), 'href="/templates/"')

    @skipUnless(shutil.which('pdftoppm'), 'Poppler is missing')
    def test_read_text(self):
        with mock.patch('ocr.processing.pytesseract.image_to_string', return_value='Erkannt\ud800') as recognize:
            self.assertEqual(processing.read_inbox_text(self.path), 'Erkannt?')
            self.assertEqual(processing.read_inbox_text(self.path), 'Erkannt?')
        recognize.assert_called_once()
        # the file itself is not changed, and the saved text disappears together with it
        self.assertEqual(os.listdir(os.path.join(self.media, 'thumbs', 'inbox'))[0][-4:], '.txt')
        self.client.get('/inbox/')
        self.assertEqual(len(os.listdir(os.path.join(self.media, 'thumbs', 'inbox'))), 1)
        os.remove(self.path)
        self.client.get('/inbox/')
        self.assertEqual(os.listdir(os.path.join(self.media, 'thumbs', 'inbox')), [])

    def test_manage(self):
        person = Person.objects.create(person='Becker, Lars')
        tag = Tag.objects.create(tag='Haus')
        parent = Folder.objects.create(name='Finanzen')
        folder = Folder.objects.create(name='Strom', parent=parent)
        self.assertContains(self.client.get('/templates/'), 'noch keine Vorlagen')
        values = {'name': 'Strom', 'keywords': ' Stadtwerke  Bonn \r\n\r\nstadtwerke bonn\r\nStrom*',
                  'match_all': 'True', 'folder': folder.pk, 'tags': [tag.pk]}
        self.assertRedirects(self.client.post('/templates/new', values), '/templates/')
        template = ArchiveTemplate.objects.get()
        self.assertEqual(template.keyword_list, ['Stadtwerke Bonn', 'Strom*'])
        self.assertTrue(template.match_all)
        response = self.client.get('/templates/')
        for text in ('Strom*', 'Finanzen / Strom', 'Haus', 'alles vorkommt'):
            self.assertContains(response, text)
        url = f'/templates/{template.pk}'
        self.assertContains(self.client.get(url), '<option value="True" selected>')

        for change, error in [
                ({'keywords': ''}, 'mindestens ein Schlagwort'), ({'keywords': '*'}, 'weder Buchstaben'),
                ({'folder': '', 'tags': []}, 'mindestens eine Angabe'), ({'name': ''}, 'Name'),
                ({'match_all': 'x'}, 'Bedingung')]:
            response = self.client.post(url, {**values, **change})
            self.assertContains(response, 'alert-danger')
            self.assertContains(response, error)
            # still the old name in the question before deleting
            self.assertContains(response, '<strong>Strom</strong>')
        self.assertContains(self.client.post('/templates/new', values), 'alert-danger')
        # a person is enough
        self.client.post(url, {'name': 'Lars', 'keywords': '', 'match_all': 'False', 'persons': [person.pk]})
        template.refresh_from_db()
        self.assertEqual((template.name, template.keywords, template.match_all, template.folder),
                         ('Lars', '', False, None))
        self.assertContains(self.client.get('/templates/'), 'gefundene Person')
        self.assertRedirects(self.client.post(url, {'delete': 1}), '/templates/')
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_used_categories_are_kept(self):
        tag, person, found = Tag.objects.create(tag='Haus'), Person.objects.create(person='A'), Person.objects.create(person='B')
        folder = Folder.objects.create(name='Strom')
        self.template(keywords='x', doctype=self.doctype, folder=folder, person=person, persons=[found], tags=[tag])
        for url, objects in [('/tags/', [tag]), ('/persons/', [person, found]), ('/doctypes/', [self.doctype]),
                             ('/folders/', [folder])]:
            self.assertNotContains(self.client.get(url), 'unbenutzt</span>')
            for obj in objects:
                self.assertContains(self.client.post(url, {'delete': obj.pk}, follow=True), 'wird noch benutzt')
                obj.refresh_from_db()


class EmailTests(DMSTestCase):
    def draft(self, *documents, client=None):
        response = (client or self.client).get('/email/', {'document': [document.pk for document in documents]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'message/rfc822')
        self.assertEqual(response['Cache-Control'], 'no-store')
        return response, message_from_bytes(response.content, policy=default_policy)

    def test_one_document(self):
        document = self.make_document('Rechnung für März\r\nBcc: x@example.org', content=make_pdf())
        os.rename(document.path, os.path.join(os.path.dirname(document.path), 'Rechnung für März (2).pdf'))
        Document.objects.filter(pk=document.pk).update(filename='Rechnung für März (2).pdf')
        document.refresh_from_db()
        response, message = self.draft(document)
        self.assertIn('Rechnung%20f%C3%BCr%20M%C3%A4rz%20%282%29.eml', response['Content-Disposition'])
        self.assertTrue(response['Content-Disposition'].startswith('attachment'))
        self.assertEqual(message['X-Unsent'], '1')
        self.assertEqual(message['Subject'], 'Rechnung für März Bcc: x@example.org')
        self.assertIsNone(message['Bcc'])
        self.assertIsNone(message['From'])
        attachment, = message.iter_attachments()
        self.assertEqual(attachment.get_content_type(), 'application/pdf')
        self.assertEqual(attachment.get_filename(), 'Rechnung für März (2).pdf')
        with open(document.path, 'rb') as f:
            self.assertEqual(attachment.get_content(), f.read())
        # only ASCII and no long lines, otherwise mail programs may break it
        response.content.decode('ascii')
        self.assertNotIn(b'\n', response.content.replace(b'\r\n', b''))
        self.assertLess(max(map(len, response.content.split(b'\r\n'))), 998)

    def test_long_filename(self):
        document = self.make_document(content=b'%PDF-')
        name = 'ü' * 100 + '.pdf'
        with mock.patch.object(Document, 'path', document.path):
            Document.objects.filter(pk=document.pk).update(filename=name)
            _, message = self.draft(document)
        self.assertEqual(next(message.iter_attachments()).get_filename(), name)

    def test_several_documents(self):
        documents = [self.make_document(f'Brief {number}', content=b'%PDF-' + str(number).encode()) for number in range(3)]
        _, message = self.draft(*documents)
        self.assertEqual(message['Subject'], '3 Dokumente')
        self.assertEqual(sorted(part.get_content() for part in message.iter_attachments()),
                         [b'%PDF-0', b'%PDF-1', b'%PDF-2'])

    def test_permissions(self):
        mine, shared = self.make_document('Geheim'), self.make_document('Geteilt')
        trash = self.make_document('Weg', deleted_at=timezone.now())
        ben = User.objects.create_user('ben')
        DocumentPermission.objects.create(document=shared, user=ben)
        other = Client()
        other.force_login(ben)
        self.draft(shared, client=other)
        for client, query in [
                (other, f'document={mine.pk}'), (other, f'document={mine.pk}&document={shared.pk}'),
                (self.client, f'document={trash.pk}'), (self.client, ''), (self.client, 'document=x')]:
            self.assertEqual(client.get('/email/?' + query).status_code, 404, query)
        self.assertEqual(Client().get(f'/email/?document={mine.pk}').status_code, 302)

    def test_problems_with_files(self):
        document = self.make_document(content=b'%PDF-123')
        with mock.patch('ocr.mail.MAX_SIZE', 5):
            response = self.client.get(f'/email/?document={document.pk}', follow=True)
        self.assertContains(response, 'zu groß für eine E-Mail')
        os.remove(document.path)
        self.assertEqual(self.client.get(f'/email/?document={document.pk}').status_code, 404)

    def test_buttons(self):
        document = self.make_document()
        link = f'href="/email/?document={document.pk}"'
        for url in ('/', f'/archive/{document.pk}'):
            self.assertContains(self.client.get(url), link)
        Document.objects.filter(pk=document.pk).update(deleted_at=timezone.now())
        for url in ('/?trash=only', f'/archive/{document.pk}'):
            response = self.client.get(url)
            self.assertContains(response, document.name)
            self.assertNotContains(response, link)


class DownloadTests(DMSTestCase):
    def download(self, *documents, client=None):
        response = (client or self.client).get('/download/', {'document': [document.pk for document in documents]})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['Content-Disposition'].startswith('attachment'))
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        return response, b''.join(response.streaming_content)

    def rename(self, document, filename):
        os.rename(document.path, os.path.join(os.path.dirname(document.path), filename))
        Document.objects.filter(pk=document.pk).update(filename=filename)

    def test_one_document(self):
        document = self.make_document(content=b'%PDF-1')
        self.rename(document, 'Rechnung für März.pdf')
        response, content = self.download(document)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('Rechnung%20f%C3%BCr%20M%C3%A4rz.pdf', response['Content-Disposition'])
        self.assertEqual(content, b'%PDF-1')

    def test_several_documents(self):
        names = ['Größe.pdf', 'GRÖßE.pdf', 'größe.pdf', 'Brief.pdf']
        documents = [self.make_document(f'Brief {number}', content=b'%PDF-' + str(number).encode()) for number in range(4)]
        for document, name in zip(documents, names):
            self.rename(document, name)
        # must not fail with a date which doesn't exist in ZIP files
        documents[3].refresh_from_db()
        os.utime(documents[3].path, (0, 0))
        response, content = self.download(*documents)
        self.assertEqual(response['Content-Type'], 'application/zip')
        self.assertIn(f'Dokumente {timezone.localdate().isoformat()}.zip', response['Content-Disposition'])
        with zipfile.ZipFile(BytesIO(content)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual({name: archive.read(name) for name in archive.namelist()}, {
                'Brief.pdf': b'%PDF-3', 'größe.pdf': b'%PDF-2', 'GRÖßE (2).pdf': b'%PDF-1', 'Größe (3).pdf': b'%PDF-0'})

    def test_permissions(self):
        mine, shared = self.make_document('Geheim'), self.make_document('Geteilt', content=b'%PDF-')
        trash = self.make_document('Weg', deleted_at=timezone.now())
        ben = User.objects.create_user('ben')
        DocumentPermission.objects.create(document=shared, user=ben)
        other = Client()
        other.force_login(ben)
        self.download(shared, client=other)
        for client, query in [
                (other, f'document={mine.pk}'), (other, f'document={mine.pk}&document={shared.pk}'),
                (self.client, f'document={trash.pk}'), (self.client, f'document={mine.pk}&document={trash.pk}'),
                (self.client, ''), (self.client, 'document=x')]:
            self.assertEqual(client.get('/download/?' + query).status_code, 404, query)
        self.assertEqual(Client().get(f'/download/?document={mine.pk}').status_code, 302)

    def test_missing_file(self):
        documents = [self.make_document(f'Brief {number}', content=b'%PDF-') for number in range(2)]
        os.remove(documents[0].path)
        for query in (f'document={documents[0].pk}', f'document={documents[0].pk}&document={documents[1].pk}'):
            self.assertEqual(self.client.get('/download/?' + query).status_code, 404)

    def test_buttons(self):
        document = self.make_document()
        link = f'href="/download/?document={document.pk}"'
        for url in ('/', f'/archive/{document.pk}'):
            self.assertContains(self.client.get(url), link)
        Document.objects.filter(pk=document.pk).update(deleted_at=timezone.now())
        for url in ('/?trash=only', f'/archive/{document.pk}'):
            self.assertNotContains(self.client.get(url), link)


class SearchableFieldsTests(DMSTestCase):
    def setUp(self):
        super().setUp()
        self.zoe, self.adam = [Person.objects.create(person=name) for name in ('Zoe', 'Adam')]
        self.zoo, self.auto, self.haus = [Tag.objects.create(tag=name) for name in ('Zoo', 'Auto', 'Haus')]
        self.document = self.make_document(person=self.zoe)
        self.document.tags.add(self.zoo, self.haus)

    def assert_fields(self, response, person=None, tags=()):
        self.assertTemplateUsed(response, 'searchable_select.html')
        for name, label in (('person', 'Person (optional):'), ('tags', 'Tags')):
            field = response.context['form'][name]
            # the script needs a label, and a hidden field must not be required
            self.assertContains(response, f'<label for="id_{name}"><strong>{label}')
            self.assertIn('data-searchable', str(field))
            self.assertNotIn('required', str(field))
        empty = response.context['form']['person'].field.empty_label
        for name, names, selected in (
                ('person', [empty, 'Adam', 'Zoe'], [person]), ('tags', ['Auto', 'Haus', 'Zoo'], tags)):
            options = [widget.data for widget in response.context['form'][name].subwidgets]
            self.assertEqual([option['label'] for option in options], names)
            self.assertEqual({option['label'] for option in options if option['selected']} - {empty},
                             {str(obj) for obj in selected if obj})

    def test_pages(self):
        self.make_scan()
        self.assert_fields(self.client.get('/inbox/scan/scan.pdf'))
        url = f'/archive/{self.document.id}'
        self.assert_fields(self.client.get(url), self.zoe, [self.haus, self.zoo])
        # the selection is kept if the form has errors
        self.assert_fields(
            self.client.post(url, self.form_data(name='', person=self.adam.id, tags=[self.auto.id])),
            self.adam, [self.auto])

    def test_save(self):
        url = f'/archive/{self.document.id}'
        self.assertEqual(self.client.post(url, self.form_data(
            person=self.adam.id, tags=[self.auto.id, self.haus.id])).status_code, 302)
        self.document.refresh_from_db()
        self.assertEqual(self.document.person, self.adam)
        self.assertEqual(set(self.document.tags.all()), {self.auto, self.haus})
        self.client.post(url, self.form_data(person=''))
        self.document.refresh_from_db()
        self.assertIsNone(self.document.person)
        self.assertFalse(self.document.tags.exists())


class SampleDataTests(DMSTestCase):
    def test_sample_data(self):
        with self.assertRaises(CommandError):
            call_command('create_sample_data', stdout=StringIO())
        self.assertFalse(Document.objects.exists())

        admin = User.objects.create_superuser('admin')
        tag = Tag.objects.create(tag='Wichtig')
        for count in (30, 60):
            call_command('create_sample_data', documents=30, persons=40, stdout=StringIO())
            self.assertEqual(Document.objects.filter(owner=admin).count(), count)
        self.assertEqual(Tag.objects.get(tag='Wichtig'), tag)
        self.assertTrue(Document.objects.exclude(folder=None).exists())
        paths = [folder.path for folder in get_tree()]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(Person.objects.count(), Person.objects.values('person').distinct().count())
        self.assertGreater(Person.objects.count(), 40)
        for model, field in ((Tag, 'tag'), (Person, 'person'), (Doctype, 'doctype')):
            for obj in model.objects.all():
                obj.full_clean()

        self.assertFalse(Document.objects.filter(status=self.resubmission, resubmission=None).exists())
        self.assertEqual(Document.objects.filter(deleted_at__isnull=False).count(), 2)
        document = Document.objects.visible_to(admin).first()
        self.client.force_login(admin)
        response = self.client.get(f'/media/data/{document.filefolder}/{document.filename}')
        text = PdfReader(BytesIO(b''.join(response.streaming_content))).pages[0].extract_text()
        self.assertIn(document.name, text)
        self.assertContains(self.client.get('/', {'search': document.name}), document.filename)

    def test_files_are_removed_after_an_error(self):
        User.objects.create_superuser('admin')
        with mock.patch('ocr.management.commands.create_sample_data.random.sample', side_effect=ValueError):
            with self.assertRaises(ValueError):
                call_command('create_sample_data', stdout=StringIO())
        self.assertFalse(Document.objects.exists())
        self.assertFalse(Tag.objects.exists())
        self.assertEqual([files for _, _, files in os.walk(self.media) if files], [])


class ProcessingTests(DMSTestCase):
    def test_document_survives_failed_ocr(self):
        document = self.make_document(text='alter Text')
        with self.assertLogs('ocr.processing', 'ERROR'):
            processing.run_ocr(document.id)
        document.refresh_from_db()
        self.assertEqual((document.ocr_status, document.text), ('error', 'alter Text'))
        self.assertContains(self.client.get('/'), 'Texterkennung fehlgeschlagen')
        self.client.post(f'/archive/{document.id}/ocr')
        self.start_ocr.assert_called_once_with(document)

    def test_ocr_keeps_changes_made_in_the_meantime(self):
        document = self.make_document()

        def scan(path):
            Document.objects.filter(id=document.id).update(name='Umbenannt')
            return 'Text', False
        with mock.patch('ocr.processing.ocr_scan', scan):
            processing.run_ocr(document.id)
        document.refresh_from_db()
        self.assertEqual((document.name, document.text, document.ocr_status), ('Umbenannt', 'Text', 'done'))

    def test_broken_pdf_has_no_thumbnail(self):
        document = self.make_document()
        with self.assertLogs('ocr.processing', 'WARNING'):
            self.assertEqual(self.client.get(f'/thumbnail/{document.id}').status_code, 404)

    @skipUnless(shutil.which('pdftoppm'), 'poppler is not installed')
    def test_thumbnail(self):
        document = self.make_document(content=make_pdf())
        self.assertContains(self.client.get('/'), f'/thumbnail/{document.id}')
        with mock.patch('ocr.processing.convert_from_path', wraps=processing.convert_from_path) as convert:
            for _ in range(2):
                response = self.client.get(f'/thumbnail/{document.id}')
                image = Image.open(BytesIO(b''.join(response.streaming_content)))
                self.assertEqual((image.format, image.width), ('JPEG', processing.THUMBNAIL_WIDTH))
        convert.assert_called_once()

    def test_ocr(self):
        processing.configure_tesseract()
        if not shutil.which(processing.pytesseract.pytesseract.tesseract_cmd) or not shutil.which('pdftoppm'):
            self.skipTest('tesseract or poppler is not installed')
        document = self.make_document(content=make_pdf('Rechnung 12345 Haus'))
        processing.run_ocr(document.id)
        document.refresh_from_db()
        self.assertEqual(document.ocr_status, 'done')
        self.assertIn('Rechnung 12345 Haus', document.text)
        # the scan is searchable now
        self.assertIn('12345', processing.PdfReader(document.path).pages[0].extract_text())

    def test_migrations_are_complete(self):
        call_command('makemigrations', check=True, dry_run=True, verbosity=0)


BASE = 'dc=example,dc=org'
DMS_GROUP = f'cn=dms,{BASE}'


class LDAPTests(DMSTestCase):
    ldap_settings = {
        **DMSTestCase.ldap_settings,
        'LDAP_SERVER_URI': 'ldaps://ldap.example.org', 'LDAP_USER_SEARCH_BASE': f'ou=people,{BASE}',
        'LDAP_BIND_DN': f'cn=service,{BASE}', 'LDAP_BIND_PASSWORD': 'service-secret'}

    def setUp(self):
        super().setUp()
        patcher = mock.patch('ocr.ldap_backend.LDAPBackend._connect', side_effect=self.connect)
        self.connect_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self, user, password):
        connection = ldap3.Connection(
            ldap3.Server('fake', get_info=ldap3.NONE), user, password, client_strategy=ldap3.MOCK_SYNC)
        add = connection.strategy.add_entry
        add(f'cn=service,{BASE}', {'userPassword': 'service-secret', 'sn': 'service'})
        add(f'uid=max,ou=people,{BASE}', {
            'uid': 'max', 'userPassword': 'max-secret', 'givenName': 'Max', 'sn': 'Müller',
            'mail': 'max@example.org', 'memberOf': [DMS_GROUP]})
        add(f'uid=eva,ou=people,{BASE}', {'uid': 'eva', 'userPassword': 'eva-secret', 'sn': 'Eva'})
        add(f'uid=anna,ou=people,{BASE}', {'uid': 'anna', 'userPassword': 'anna-secret', 'sn': 'Anna'})
        add(f'cn=admins,{BASE}', {'cn': 'admins', 'member': [f'uid=eva,ou=people,{BASE}']})
        if not connection.bind():
            raise LDAPBindError('invalidCredentials')
        return connection

    def test_login(self):
        self.client.logout()
        for _ in range(2):
            response = self.client.post('/accounts/login/', {'username': 'max', 'password': 'max-secret'})
            self.assertRedirects(response, '/')
            self.client.logout()
        user = User.objects.get(username='max')
        self.assertEqual((user.first_name, user.last_name, user.email), ('Max', 'Müller', 'max@example.org'))
        self.assertFalse(user.has_usable_password() or user.is_staff or user.is_superuser)

    def test_rejected_logins(self):
        for username, password in [('max', 'wrong'), ('max', ''), ('', ''), ('nobody', 'x'),
                                   ('*', 'max-secret'), ('max)(uid=*', 'max-secret')]:
            self.assertIsNone(authenticate(username=username, password=password), username)
        self.assertEqual(User.objects.count(), 1)

    def test_local_account_is_not_taken_over(self):
        with self.assertLogs('ocr.ldap_backend', 'WARNING'):
            self.assertIsNone(authenticate(username='anna', password='anna-secret'))
        self.assertEqual(authenticate(username='anna', password='local-secret'), self.user)

    def test_deactivated_account(self):
        authenticate(username='max', password='max-secret')
        User.objects.filter(username='max').update(is_active=False)
        self.assertIsNone(authenticate(username='max', password='max-secret'))

    def test_required_group(self):
        with override_settings(LDAP_REQUIRE_GROUP=DMS_GROUP.upper()):
            self.assertTrue(authenticate(username='max', password='max-secret'))
            self.assertIsNone(authenticate(username='eva', password='eva-secret'))

    def test_admin_group(self):
        with override_settings(LDAP_ADMIN_GROUP=f'cn=admins,{BASE}'):
            self.assertTrue(authenticate(username='eva', password='eva-secret').is_superuser)
            self.assertFalse(authenticate(username='max', password='max-secret').is_superuser)

    def test_direct_bind(self):
        with override_settings(LDAP_BIND_DN='', LDAP_BIND_PASSWORD='',
                               LDAP_USER_DN_TEMPLATE=f'uid={{username}},ou=people,{BASE}'):
            self.assertTrue(authenticate(username='max', password='max-secret'))
            self.assertIsNone(authenticate(username='max', password='wrong'))

    def test_disabled(self):
        with override_settings(LDAP_SERVER_URI=''):
            self.assertIsNone(authenticate(username='max', password='max-secret'))
        self.connect_mock.assert_not_called()

REAL_RUN = subprocess.run


class KerberosTests(DMSTestCase):
    """The programs of the container are replaced, they don't exist on Windows."""
    ldap_settings = {
        **DMSTestCase.ldap_settings,
        'LDAP_SERVER_URI': 'ldap://dc1.example.org', 'LDAP_KERBEROS_REALM': 'example.org',
        'LDAP_USER_SEARCH_BASE': BASE, 'LDAP_USERNAME_ATTRIBUTE': 'sAMAccountName',
        'LDAP_USER_FILTER': '(sAMAccountName={username})'}

    def setUp(self):
        super().setUp()
        self.calls = []
        self.identity = 'u:EXAMPLE\\Max'
        self.max = (
            f'dn: CN=Max,{BASE}\nsAMAccountName: Max\ngivenName: Max\nsn:: TcO8bGxlcg==\n'
            f'mail: max@example.org\nmemberOf: cn=dms,dc=exam\n ple,dc=org\n\n# refldap://example.org/CN=x\n\n')
        for patcher in (mock.patch('ocr.kerberos.subprocess.run', side_effect=self.run_program),
                        mock.patch('ocr.kerberos.shutil.which', return_value='/usr/bin/x')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_program(self, arguments, env, input, **kwargs):
        self.calls.append((arguments, env, input))
        code, output, error = 0, '', ''
        if arguments[0] == 'kinit':
            with open(env['KRB5_CONFIG']) as file:
                self.config = file.read()
            if arguments[-1] not in ('max@EXAMPLE.ORG', 'alias@EXAMPLE.ORG') or input != 'max-secret\n':
                code, error = 1, 'kinit: Password incorrect'
        elif arguments[0] == 'ldapwhoami':
            output = self.identity + '\n'
        elif '(sAMAccountName=Max)' in arguments:
            output = self.max
        return subprocess.CompletedProcess(arguments, code, output, error)

    def assertRejected(self, username, password, message):
        with self.assertLogs('ocr.ldap_backend', 'WARNING') as logs:
            self.assertIsNone(authenticate(username=username, password=password))
        self.assertIn(message, logs.output[0])
        self.assertNotIn('secret', logs.output[0])

    def test_login(self):
        self.client.logout()
        response = self.client.post('/accounts/login/', {'username': 'max', 'password': 'max-secret'})
        self.assertRedirects(response, '/')
        user = User.objects.get(username='max')
        self.assertEqual((user.first_name, user.last_name, user.email), ('Max', 'Müller', 'max@example.org'))
        self.assertFalse(user.has_usable_password() or user.is_staff or user.is_superuser)
        self.assertIn('kdc = dc1.example.org', self.config)

    def test_password_and_ticket_are_protected(self):
        authenticate(username='max', password='max-secret')
        self.assertEqual([call[0][0] for call in self.calls], ['kinit', 'ldapwhoami', 'ldapsearch'])
        for arguments, env, stdin in self.calls:
            self.assertNotIn('max-secret', ' '.join(arguments) + str(env))
            self.assertEqual('max-secret' in stdin, arguments[0] == 'kinit')
            if arguments[0] != 'kinit':
                self.assertEqual(arguments[arguments.index('-O') + 1], 'minssf=128')
            self.assertFalse(os.path.exists(os.path.dirname(env['KRB5_CONFIG'])))

    def test_rejected_logins(self):
        self.assertRejected('max', 'wrong', 'Password incorrect')
        self.calls.clear()
        for username in ('-k', 'max@OTHER.ORG', 'max/admin', 'EXAMPLE\\max', 'max\nx', '*'):
            self.assertRejected(username, 'max-secret', 'invalid user name')
        self.assertRejected('max', 'max-secret\nx', 'invalid password')
        self.assertIsNone(authenticate(username='max', password=''))
        self.assertEqual(self.calls, [])
        self.assertEqual(User.objects.count(), 1)

    def test_account_is_the_one_of_the_ticket(self):
        self.assertEqual(authenticate(username='alias', password='max-secret').username, 'max')
        self.identity = 'u:EXAMPLE\\somebody'
        self.assertRejected('max', 'max-secret', '0 entries found')
        self.identity = 'anonymous'
        self.assertRejected('max', 'max-secret', 'unexpected answer')

    def test_groups(self):
        with override_settings(LDAP_REQUIRE_GROUP=DMS_GROUP, LDAP_ADMIN_GROUP=DMS_GROUP):
            self.assertTrue(authenticate(username='max', password='max-secret').is_superuser)
        with override_settings(LDAP_ADMIN_GROUP=f'cn=admins,{BASE}'):
            self.assertFalse(authenticate(username='max', password='max-secret').is_superuser)
        with override_settings(LDAP_REQUIRE_GROUP=f'cn=admins,{BASE}'):
            self.assertRejected('max', 'max-secret', 'not a member')

    def test_configuration_and_system_errors(self):
        with override_settings(LDAP_SERVER_URI='ldaps://dc1.example.org'):
            self.assertRejected('max', 'max-secret', 'LDAP_SERVER_URI')
        with mock.patch('ocr.kerberos.shutil.which', return_value=None):
            self.assertRejected('max', 'max-secret', 'not installed: kinit')
        error = subprocess.TimeoutExpired(['kinit'], 15, output='max-secret')
        with mock.patch('ocr.kerberos.subprocess.run', side_effect=error):
            self.assertRejected('max', 'max-secret', 'no answer')

    def test_real_program_gets_input_and_reports_errors(self):
        python = [sys.executable, '-X', 'utf8', '-c']
        with mock.patch('ocr.kerberos.subprocess.run', REAL_RUN):
            output = kerberos.run([*python, 'print(input())'], dict(os.environ), 'Straße\n')
            self.assertEqual(output.strip(), 'Straße')
            with self.assertRaisesMessage(kerberos.KerberosError, 'broken'):
                kerberos.run([*python, 'import sys; sys.exit("broken")'], dict(os.environ))
