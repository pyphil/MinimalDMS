"""Files which are waiting to be archived.

media/inbox/ is filled by the scanner, see may_see_scans for who sees these files.
media/uploads/<user id>/ contains what a user has uploaded, nobody else sees it.
"""
import os
import re
import shutil
import unicodedata
from datetime import datetime
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.utils import timezone

from .suggestions import creation_time

SCAN = 'scan'
UPLOAD = 'upload'
# created by the file managers
IGNORED = {'thumbs.db', 'desktop.ini'}
WINDOWS_DEVICES = re.compile(r'(con|prn|aux|nul|com\d|lpt\d)(\.|$)', re.IGNORECASE)


class InboxFile:
    def __init__(self, source, directory, name):
        self.source = source
        self.name = name
        self.path = os.path.join(directory, name)
        if source == UPLOAD:
            status = os.stat(self.path)
            # save_upload sets the modification time to the one of the original, which
            # the browser knows. ctime is the time of the upload on every system.
            self.added = datetime.fromtimestamp(status.st_ctime)
            self.date = datetime.fromtimestamp(status.st_mtime)
        else:
            self.added = self.date = creation_time(self.path)

    def can_discard(self, user):
        """Only administrators delete files of others for good."""
        return self.source == UPLOAD or user.is_superuser


def may_see_scans(user):
    return user.is_active and (settings.SCANINPUT_FOR_ALL or user.has_perm('ocr.access_scaninput'))


def get_directory(source, user):
    if source == UPLOAD:
        return os.path.join(settings.MEDIA_ROOT, 'uploads', str(user.pk))
    if source != SCAN:
        raise Http404
    if not may_see_scans(user):
        raise PermissionDenied
    return os.path.join(settings.MEDIA_ROOT, 'inbox')


def list_names(directory):
    if not os.path.isdir(directory):
        return []
    with os.scandir(directory) as entries:
        return [entry.name for entry in entries
                if entry.is_file() and entry.name[0] != '.' and entry.name.lower() not in IGNORED]


def visible_directories(user):
    sources = [UPLOAD, SCAN] if may_see_scans(user) else [UPLOAD]
    return [(source, get_directory(source, user)) for source in sources]


def get_files(user):
    """All files the user may see, the newest first."""
    files = []
    for source, directory in visible_directories(user):
        for name in list_names(directory):
            try:
                files.append(InboxFile(source, directory, name))
            except FileNotFoundError:
                pass  # has just been archived by someone else
    return sorted(files, key=lambda file: file.added, reverse=True)


def count_files(user):
    return sum(len(list_names(directory)) for _, directory in visible_directories(user))


def get_file(source, name, user):
    """Raises FileNotFoundError if it is not (or no longer) there."""
    directory = get_directory(source, user)
    # only accept files which are really in the folder, never a path
    if name not in list_names(directory):
        raise FileNotFoundError(name)
    return InboxFile(source, directory, name)


def get_all_paths():
    """The files of all users."""
    uploads = os.path.join(settings.MEDIA_ROOT, 'uploads')
    directories = [os.path.join(settings.MEDIA_ROOT, 'inbox')]
    if os.path.isdir(uploads):
        directories += [os.path.join(uploads, name) for name in os.listdir(uploads)]
    return [os.path.join(directory, name) for directory in directories for name in list_names(directory)]


def clean_name(name):
    """A file name which is allowed on Windows and Linux."""
    stem = os.path.splitext(unicodedata.normalize('NFC', name))[0]
    stem = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', stem)
    # the database and Linux limit the length
    stem = stem[:120].encode('utf-8', 'ignore')[:200].decode('utf-8', 'ignore').strip(' .')
    if WINDOWS_DEVICES.match(stem):
        stem = '_' + stem
    return (stem or 'Dokument') + '.pdf'


def save_upload(user, upload, modified=None):
    """Save an uploaded file, modified is the time stamp of the original in seconds."""
    directory = get_directory(UPLOAD, user)
    os.makedirs(directory, exist_ok=True)
    stem = os.path.splitext(clean_name(upload.name))[0]
    number = 1
    while True:
        name = f'{stem}.pdf' if number == 1 else f'{stem} ({number}).pdf'
        path = os.path.join(directory, name)
        try:
            # x: never overwrites another file
            target = open(path, 'xb')
            break
        except FileExistsError:
            number += 1
    try:
        with target:
            for chunk in upload.chunks():
                target.write(chunk)
        if modified and 0 < modified < timezone.now().timestamp():
            os.utime(path, (modified, modified))
    except BaseException:
        os.remove(path)
        raise
    return InboxFile(UPLOAD, directory, name)


def new_archive_name(file):
    """A folder of its own for every document, relative to the media folder."""
    return f'data/{uuid4()}/{file.name}'


def move_to_archive(file, target):
    """Move the file to the path of the document."""
    folder = os.path.dirname(target)
    os.makedirs(folder)
    try:
        shutil.move(file.path, target)
    except OSError:
        # Windows: the file is open. It may have been copied, the original is still there.
        shutil.rmtree(folder, ignore_errors=True)
        raise
