import os
import shutil
import tempfile
from datetime import date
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

from . import processing
from .models import Doctype, Document, DocumentPermission, Person, Status, Tag, Version


def make_pdf(text='Rechnung 12345'):
    image = Image.new('RGB', (1240, 1754), 'white')
    ImageDraw.Draw(image).text((100, 100), text, fill='black', font_size=60)
    data = BytesIO()
    image.save(data, 'PDF', resolution=150)
    return data.getvalue()


class DMSTestCase(TestCase):
    ldap_settings = {
        'LDAP_SERVER_URI': '', 'LDAP_BIND_DN': '', 'LDAP_BIND_PASSWORD': '', 'LDAP_USER_DN_TEMPLATE': '',
        'LDAP_USER_SEARCH_BASE': '', 'LDAP_USER_FILTER': '(uid={username})',
        'LDAP_USERNAME_ATTRIBUTE': 'uid', 'LDAP_REQUIRE_GROUP': '', 'LDAP_ADMIN_GROUP': ''}

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        # independent of the .env of the developer
        settings = override_settings(
            MEDIA_ROOT=self.media, ALLOW_REGISTRATION=False, REGISTRATION_REQUIRES_APPROVAL=True,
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
        for url in ['/', '/inbox/', '/scaninput/', '/inbox_scaninput/', '/tags/', '/doctypes/', '/persons/',
                    f'/archive/{document.id}', f'/archive/{document.id}/ocr',
                    f'/archive/{document.id}/trash', f'/archive/{document.id}/restore',
                    f'/archive/{document.id}/purge', f'/thumbnail/{document.id}',
                    '/download/folder-0/a.pdf', '/download_inbox/a.pdf', '/media/data/folder-0/a.pdf',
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
        self.assertContains(self.client.get('/'), 'Warten auf Freischaltung: 1')
        User.objects.filter(username='neu').update(is_active=True)
        self.assertTrue(self.client.login(username='neu', password='Xk29-dkeoP'))
        self.assertNotContains(self.client.get('/'), 'Warten auf Freischaltung')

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
        for name in ['data/x/lost.pdf', 'thumbs/a.jpg', 'inbox/scan.pdf', 'secret.pdf']:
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

    def test_scaninput(self):
        open(os.path.join(self.media, 'inbox', 'scan.pdf'), 'wb').close()
        for url in ['/scaninput/', '/inbox_scaninput/', '/download_inbox/scan.pdf']:
            self.assertEqual(self.other.get(url).status_code, 403, url)
        response = self.other.post('/inbox_scaninput/', self.form_data(save='scan.pdf'))
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(self.other.get('/'), '/scaninput/')
        self.group.permissions.add(Permission.objects.get(codename='access_scaninput'))
        self.ben.groups.add(self.group)
        self.assertContains(self.other.get('/scaninput/'), 'scan.pdf')

    def test_share_on_upload(self):
        self.client.post('/inbox/', self.form_data(
            file=SimpleUploadedFile('a.pdf', make_pdf()),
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
                ('trash=only', ['Vertrag']), ('trash=include', ['Brief', 'Vertrag', 'Vertrag neu']),
                ('search=vertrag', ['Vertrag neu']), ('search=vertrag&trash=include', ['Vertrag', 'Vertrag neu']),
                ('search=brief&trash=only', []), ('status=3&trash=include', ['Vertrag']),
                ('status=1&trash=only', []),
            ]:
                self.assertEqual(self.names(client, query), names, query)
        self.assertContains(self.client.get('/?trash=only'), 'Im Papierkorb seit')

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
        self.assertContains(self.client.get('/inbox/'), '>Offen</option>')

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


class DocumentTests(DMSTestCase):
    def test_upload(self):
        for _ in range(2):
            response = self.client.post('/inbox/', self.form_data(
                file=SimpleUploadedFile('Schöner Brief.pdf', make_pdf())))
            self.assertRedirects(response, '/')
        first, second = Document.objects.order_by('id')
        self.assertNotEqual(first.filefolder, second.filefolder)
        self.assertEqual(self.start_ocr.call_count, 2)
        response = self.client.get(reverse('download', args=[first.filefolder, first.filename]))
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertEqual(response['X-Frame-Options'], 'SAMEORIGIN')
        self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF-'))

    def test_upload_rejects_other_files(self):
        for name, content in [('a.pdf', b'<html>'), ('a.html', b'%PDF-<script>')]:
            response = self.client.post('/inbox/', self.form_data(file=SimpleUploadedFile(name, content)))
            self.assertContains(response, 'nicht um eine lesbare PDF-Datei')
        self.assertFalse(Document.objects.exists())

    def test_names_are_escaped(self):
        self.client.post('/inbox/', self.form_data(
            name='<script>x</script>', file=SimpleUploadedFile('a.pdf', make_pdf())))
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

    def test_scaninput(self):
        with open(os.path.join(self.media, 'inbox', 'scan 1.pdf'), 'wb') as f:
            f.write(make_pdf())
        tag = Tag.objects.create(tag='Haus')
        self.assertContains(self.client.get('/scaninput/'), 'scan 1.pdf')
        self.assertContains(self.client.post('/inbox_scaninput/', {'inbox_file': 'scan 1.pdf'}), 'scan 1.pdf')
        self.client.post('/inbox_scaninput/', self.form_data(save='scan 1.pdf', tags=[tag.id]))
        document = Document.objects.get()
        self.assertEqual(document.tags.get(), tag)
        self.assertTrue(os.path.isfile(document.path))
        self.assertTrue(os.path.samefile(document.path, document.file.path))
        self.assertEqual(os.listdir(os.path.join(self.media, 'inbox')), [])

    def test_no_access_outside_of_the_folders(self):
        secret = os.path.join(self.media, 'secret.pdf')
        open(secret, 'wb').close()
        for name in ['../secret.pdf', '..\\secret.pdf', secret]:
            self.client.post('/inbox_scaninput/', self.form_data(save=name))
        for url in ['/download/../secret.pdf', '/download/%2e%2e/secret.pdf', '/download/x/..%5C..%5Csecret.pdf',
                    '/download/..%5C..%5C/secret.pdf', '/download_inbox/..%5Csecret.pdf', '/download_inbox/%2e%2e']:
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
        for name, names, selected in (
                ('person', ['---------', 'Adam', 'Zoe'], [person]), ('tags', ['Auto', 'Haus', 'Zoo'], tags)):
            options = [widget.data for widget in response.context['form'][name].subwidgets]
            self.assertEqual([option['label'] for option in options], names)
            self.assertEqual({option['label'] for option in options if option['selected']} - {'---------'},
                             {str(obj) for obj in selected if obj})

    def test_pages(self):
        with open(os.path.join(self.media, 'inbox', 'scan.pdf'), 'wb') as f:
            f.write(b'%PDF-')
        self.assert_fields(self.client.get('/inbox/'))
        self.assert_fields(self.client.post('/inbox_scaninput/', {'inbox_file': 'scan.pdf'}))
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
