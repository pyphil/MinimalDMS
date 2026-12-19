"""Text recognition, preview images and deletion of PDF files."""
import hashlib
import logging
import os
import shutil
from io import BytesIO
from threading import Thread
from uuid import uuid4

import pytesseract
from django.conf import settings
from django.db import connection, transaction
from pdf2image import convert_from_bytes, convert_from_path
from pypdf import PdfReader, PdfWriter

from .models import Document, Version

logger = logging.getLogger(__name__)

THUMBNAIL_WIDTH = 240


def configure_tesseract():
    """Find tesseract even if it is not in PATH (default on Windows)."""
    candidates = [
        settings.TESSERACT_CMD,
        shutil.which('tesseract'),
        os.path.expandvars(r'%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe'),
        os.path.expandvars(r'%PROGRAMFILES%\Tesseract-OCR\tesseract.exe'),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            pytesseract.pytesseract.tesseract_cmd = candidate
            return


def ocr_scan(filepath):
    """Return (text, error). The file is only changed if everything worked."""
    text = ""
    try:
        configure_tesseract()
        # get text from pdf
        reader = PdfReader(filepath)
        for page in reader.pages:
            text += page.extract_text()

        # always add complete text from images to text variable as well
        # if no text in pdf: convert to image and then to searchable pdf
        images = convert_from_path(filepath, dpi=300, fmt='tiff')
        if text.strip() == "":
            writer = PdfWriter()
            for image in images:
                page = pytesseract.image_to_pdf_or_hocr(image, lang="deu", extension='pdf')
                pdf = PdfReader(BytesIO(page))
                text += pytesseract.image_to_string(image, lang="deu")
                writer.add_page(pdf.pages[0])
            # export pdf to same filename as searchable pdf if only image
            searchable_pdf = BytesIO()
            writer.write(searchable_pdf)
            with open(filepath, 'wb') as f:
                f.write(searchable_pdf.getvalue())
        else:
            for image in images:
                text += pytesseract.image_to_string(image, lang="deu")
    except Exception:
        logger.exception('Text recognition failed for %s', filepath)
        return text, True

    return text, False


def run_ocr(document_id):
    document = Document.objects.get(pk=document_id)
    text, error = ocr_scan(document.path)
    values = {'ocr_status': Document.OCR_ERROR if error else Document.OCR_DONE}
    if text or not error:
        values['text'] = text
    # Only touch the OCR fields, the user may have edited the document in the
    # meantime. Skip the result if a new file version was uploaded.
    Document.objects.filter(
        pk=document_id, filefolder=document.filefolder, filename=document.filename,
    ).update(**values)


def start_ocr(document):
    """Recognize the text of a saved document in the background."""
    def target():
        try:
            run_ocr(document.pk)
        except Exception:
            logger.exception('Text recognition failed for document %s', document.pk)
        finally:
            connection.close()

    Document.objects.filter(pk=document.pk).update(ocr_status=Document.OCR_PENDING)
    Thread(target=target).start()


def thumbnail_path(document):
    key = hashlib.sha256(f'{document.filefolder}/{document.filename}'.encode()).hexdigest()
    return os.path.join(settings.MEDIA_ROOT, 'thumbs', key + '.jpg')


def get_thumbnail(document):
    return create_thumbnail(document.path, thumbnail_path(document))


def inbox_thumbnail_path(path):
    # Files in the inbox can be replaced by others with the same name. Two users
    # can have files with the same name, so the folder is part of the key.
    status = os.stat(path)
    name = os.path.relpath(path, settings.MEDIA_ROOT)
    key = hashlib.sha256(f'{name}/{status.st_mtime_ns}/{status.st_size}'.encode()).hexdigest()
    return os.path.join(settings.MEDIA_ROOT, 'thumbs', 'inbox', key + '.jpg')


def get_inbox_thumbnail(path):
    try:
        return create_thumbnail(path, inbox_thumbnail_path(path))
    except FileNotFoundError:
        return None


def read_inbox_text(path):
    """Return the text of the first pages of a file in the inbox, None if it can't be read.

    Scans without text have to be recognized, so the result is kept next to the preview image.
    """
    cache = os.path.splitext(inbox_thumbnail_path(path))[0] + '.txt'
    try:
        with open(cache, encoding='utf-8') as f:
            return f.read()
    except FileNotFoundError:
        pass
    try:
        # not opened any longer than necessary, Windows can't archive an open file
        with open(path, 'rb') as f:
            content = f.read()
        text = '\n'.join(page.extract_text() for page in PdfReader(BytesIO(content)).pages[:20])
        if not text.strip():
            configure_tesseract()
            images = convert_from_bytes(content, dpi=300, last_page=3, grayscale=True, timeout=60)
            text = '\n'.join(pytesseract.image_to_string(image, lang='deu', timeout=60) for image in images)
    except Exception:
        logger.warning('No suggestions for %s', path, exc_info=True)
        return None
    # some PDF files contain characters which can't be saved
    text = text.encode('utf-8', 'replace').decode('utf-8')
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    temporary = os.path.join(os.path.dirname(cache), f'{uuid4()}.tmp')
    with open(temporary, 'w', encoding='utf-8') as f:
        f.write(text)
    try:
        os.replace(temporary, cache)
    except OSError:
        remove_file(temporary)  # Windows: another request is reading it
    return text


def clean_inbox_thumbnails(paths):
    """Remove the preview images and texts of files which are no longer in the inbox.

    paths: the files of all users
    """
    directory = os.path.join(settings.MEDIA_ROOT, 'thumbs', 'inbox')
    if not os.path.isdir(directory):
        return
    try:
        needed = {os.path.splitext(os.path.basename(inbox_thumbnail_path(path)))[0] for path in paths}
    except FileNotFoundError:
        return  # has just been removed, next time
    for name in os.listdir(directory):
        if name.endswith(('.jpg', '.txt')) and os.path.splitext(name)[0] not in needed:
            try:
                remove_file(os.path.join(directory, name))
            except OSError:
                pass  # Windows: is being sent at the moment


def create_thumbnail(path, thumbnail):
    """Return the path of a cached JPEG of the first page, None if impossible."""
    directory = os.path.dirname(thumbnail)
    if os.path.isfile(thumbnail):
        return thumbnail

    temporary = os.path.join(directory, f'{uuid4()}.tmp')
    try:
        pages = convert_from_path(
            path, first_page=1, last_page=1, size=(THUMBNAIL_WIDTH, None), timeout=20)
        os.makedirs(directory, exist_ok=True)
        pages[0].convert('RGB').save(temporary, 'JPEG', quality=80)
        os.replace(temporary, thumbnail)
    except Exception:
        logger.warning('No preview for %s', path, exc_info=True)
        if os.path.exists(temporary):
            os.remove(temporary)
        # another request may have created it at the same time
        return thumbnail if os.path.isfile(thumbnail) else None
    return thumbnail


def remove_file(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def remove_files(obj):
    """Remove the PDF, its folder and the preview image of a document or version."""
    if not obj.filefolder or not obj.filename:
        return
    for model in (Document, Version):
        others = model.objects.filter(filefolder=obj.filefolder, filename=obj.filename)
        if isinstance(obj, model):
            others = others.exclude(pk=obj.pk)
        if others.exists():
            return
    data = os.path.abspath(os.path.join(settings.MEDIA_ROOT, 'data'))
    path = os.path.abspath(os.path.join(data, obj.filefolder, obj.filename))
    folder = os.path.dirname(path)
    # only ever touch data/<filefolder>/<filename>
    if os.path.dirname(folder) != data:
        logger.error('Unexpected path, file not removed: %s', path)
        return
    remove_file(path)
    remove_file(thumbnail_path(obj))
    try:
        os.rmdir(folder)
    except OSError:
        pass  # not empty or already gone


def purge(obj):
    """Delete a document with all its versions, or one version, irrevocably.

    The files are removed first. If that fails (Windows: file is open), an
    OSError is raised and the entry is kept, so that no file is left behind
    unnoticed and it can be tried again.
    """
    versions = Version.objects.none()
    if isinstance(obj, Document):
        versions = Version.objects.filter(docid=obj.pk)
    for version in versions:
        remove_files(version)
    remove_files(obj)
    with transaction.atomic():
        versions.delete()
        obj.delete()
