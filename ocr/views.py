from django.shortcuts import get_object_or_404, redirect, render
from .forms import (
    ArchiveTemplateForm, DocumentFormEdit, DocumentFormInput, FolderForm, TagForm, DoctypeForm,
    PermissionForm, PersonForm, RegistrationForm, is_pdf,
)
from .folders import get_tree, sort_key, subtree_ids
from .inbox import get_all_paths, get_file, get_files, move_to_archive, new_archive_name, save_upload
from .models import ArchiveTemplate, Document, Folder, Version, Tag, Status, Doctype, Person
from .mail import DraftTooLarge, create_draft
from .processing import (
    clean_inbox_thumbnails, get_inbox_thumbnail, get_thumbnail, purge, read_inbox_text, start_ocr,
)
from .suggestions import suggest, suggest_name
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q
import os
import tempfile
import zipfile
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied, SuspiciousFileOperation
from django.urls import reverse
from django.utils import timezone
from django.utils._os import safe_join
from django.utils.cache import get_conditional_response
from django.utils.html import format_html
from django.utils.http import content_disposition_header
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST


def process_document(request, document):
    """Recognize the text in the background and tell the user about it."""
    start_ocr(document)
    messages.info(request, format_html(
        '<i class="bi bi-hourglass-split"></i> <b>{}</b> wird im Hintergrund verarbeitet.',
        document.name))


def scaninput_required(view):
    # the templates are maintained by those who archive the scans
    return login_required(permission_required('ocr.access_scaninput', raise_exception=True)(view))


def register(request):
    if not settings.ALLOW_REGISTRATION:
        raise Http404
    if request.user.is_authenticated:
        return redirect('archive')
    form = RegistrationForm(request.POST or None)
    if form.is_valid():
        user = form.save(commit=False)
        user.is_active = not settings.REGISTRATION_REQUIRES_APPROVAL
        user.save()
        if not user.is_active:
            messages.info(request, 'Das Konto wurde erstellt. Du kannst dich anmelden, sobald es ein '
                                   'Administrator freigeschaltet hat.')
            return redirect('login')
        login(request, user, backend='django.contrib.auth.backends.ModelBackend')
        return redirect('archive')
    return render(request, 'accounts/register.html', {'form': form})


@login_required
def inbox(request):
    clean_inbox_thumbnails(get_all_paths())
    files = get_files(request.user)
    for file in files:
        file.discardable = file.can_discard(request.user)
    return render(request, 'inbox.html', {'inbox_files': files})


@login_required
@require_POST
def upload(request):
    """Put one file into the inbox of the user, the page sends them one after the other."""
    file = request.FILES.get('file')
    if file is None:
        return JsonResponse({'error': 'Es wurde keine Datei übertragen.'}, status=400)
    if not is_pdf(file):
        return JsonResponse({'error': 'Es handelt sich nicht um eine lesbare PDF-Datei.'}, status=400)
    try:
        # milliseconds
        modified = int(request.POST.get('modified', '')) / 1000
    except (ValueError, OverflowError):
        modified = None
    saved = save_upload(request.user, file, modified)
    return JsonResponse({'url': reverse('inbox_file', args=[saved.source, saved.name])})


def no_longer_there(request, name):
    messages.info(request, format_html('<b>{}</b> liegt nicht mehr in der Inbox.', name))
    return redirect('inbox')


@login_required
def inbox_file(request, source, name):
    """Archive a file. suggest_inbox adds the other suggestions as soon as its text has been read."""
    try:
        file = get_file(source, name, request.user)
    except FileNotFoundError:
        return no_longer_there(request, name)

    files = [(other.source, other.name) for other in get_files(request.user)]
    position = files.index((source, name)) if (source, name) in files else 0
    # those after this file come first
    others = files[position + 1:] + files[:position]

    data = request.POST if request.method == 'POST' else None
    form = DocumentFormInput(data, initial={
        'name': suggest_name(name), 'docdate': file.date.date().isoformat()})
    permission_form = PermissionForm(data, user=request.user)
    if form.is_valid() and permission_form.is_valid():
        try:
            # if the file can't be moved, the document isn't saved either
            with transaction.atomic():
                document = form.save(commit=False)
                document.owner = request.user
                document.file = new_archive_name(file)
                document.save()
                form.save_m2m()
                permission_form.save(document)
                move_to_archive(file, document.path)
        except FileNotFoundError:
            return no_longer_there(request, name)
        except OSError:
            messages.error(request, format_html(
                '<b>{}</b> wurde nicht archiviert, die Datei lässt sich nicht verschieben. '
                'Ist sie gerade geöffnet?', name))
        else:
            process_document(request, document)
            if 'next' in request.POST:
                return redirect('inbox_file', *others[0]) if others else redirect('inbox')
            return redirect('archive')

    return render(request, 'inbox_file.html', {
        'form': form, 'file': file, 'permission_form': permission_form, 'others': len(others),
        'discardable': file.can_discard(request.user)})


@login_required
@require_POST
def discard_inbox_file(request, source, name):
    """Delete a file which is not archived, there is no trash for these."""
    try:
        file = get_file(source, name, request.user)
        if not file.can_discard(request.user):
            raise PermissionDenied
        os.remove(file.path)
    except FileNotFoundError:
        return no_longer_there(request, name)
    except OSError:
        messages.error(request, format_html(
            '<b>{}</b> wurde nicht gelöscht, die Datei lässt sich nicht entfernen. Ist sie gerade geöffnet?', name))
    else:
        messages.info(request, format_html('<b>{}</b> wurde gelöscht.', name))
    return redirect('inbox')


def get_inbox_file_or_404(request, source, name):
    try:
        return get_file(source, name, request.user)
    except FileNotFoundError:
        raise Http404


@login_required
def suggest_inbox(request, source, name):
    file = get_inbox_file_or_404(request, source, name)
    try:
        text = read_inbox_text(file.path)
    except FileNotFoundError:
        raise Http404
    response = JsonResponse(suggest(text or '', file.date.date()))
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
def edit(request, id):
    obj = get_object_or_404(Document.objects.with_trash(request.user), id=id)
    # a document in the trash has to be restored before it can be changed
    can_edit = obj.can_edit(request.user)
    can_manage = obj.is_managed_by(request.user)
    oldfile = obj.file
    versions = Version.objects.filter(docid=id)
    last_version = versions.last()

    f = DocumentFormEdit(instance=obj)
    permission_form = None
    if can_manage and can_edit:
        permission_form = PermissionForm(request.POST or None, user=request.user, document=obj)
    if not can_edit:
        for field in f.fields.values():
            field.disabled = True
    if request.method == 'POST':
        if not can_edit:
            raise PermissionDenied
        f = DocumentFormEdit(request.POST, request.FILES, instance=obj)
        if f.is_valid() and (permission_form is None or permission_form.is_valid()):
            new_file = 'file' in f.changed_data
            # check if new version and save old file in Version model
            if new_file:
                Version.objects.create(
                    docid=id,
                    version=(last_version.version or 0) + 1 if last_version else 1,
                    date=obj.date,
                    file=oldfile,
                    filefolder=obj.filefolder,
                    filename=obj.filename,
                )
            document = f.save()
            if permission_form:
                permission_form.save(document)
            if new_file:
                process_document(request, document)
            return back_to_archive(request)

    return render(request, 'edit.html', {
        'form': f,
        'doc': obj,
        'date': obj.date,
        'filename': obj.filename,
        'versions': versions,
        'can_edit': can_edit,
        'can_manage': can_manage,
        'permission_form': permission_form,
        }
    )


@login_required
@require_POST
def repeat_ocr(request, id):
    document = get_object_or_404(Document.objects.visible_to(request.user), id=id)
    if not document.can_edit(request.user):
        raise PermissionDenied
    process_document(request, document)
    return redirect('edit', id=id)


def back_to_archive(request):
    # the query string contains the search the user came from
    query = request.GET.urlencode()
    return redirect(f'/?{query}' if query else '/')


def get_managed_document(request, id):
    document = get_object_or_404(Document.objects.with_trash(request.user), id=id)
    if not document.is_managed_by(request.user):
        raise PermissionDenied
    return document


@login_required
@require_POST
def move_to_trash(request, id):
    document = get_managed_document(request, id)
    if not document.deleted_at:
        Document.objects.filter(pk=document.pk).update(deleted_at=timezone.now(), deleted_by=request.user)
        messages.info(request, format_html(
            '<i class="bi bi-trash3-fill"></i> <b>{}</b> liegt jetzt im Papierkorb.', document.name))
    return back_to_archive(request)


@login_required
@require_POST
def restore(request, id):
    document = get_managed_document(request, id)
    if document.deleted_at:
        Document.objects.filter(pk=document.pk).update(deleted_at=None, deleted_by=None)
        messages.info(request, format_html('<b>{}</b> wurde wiederhergestellt.', document.name))
    return back_to_archive(request)


@login_required
@require_POST
def purge_document(request, id):
    if not request.user.is_superuser:
        raise PermissionDenied
    document = get_object_or_404(Document.objects.trash_of(request.user), id=id)
    try:
        purge(document)
    except OSError:
        messages.error(request, format_html(
            '<b>{}</b> wurde nicht gelöscht, die Datei lässt sich nicht entfernen. Ist sie gerade geöffnet?',
            document.name))
    else:
        messages.info(request, format_html('<b>{}</b> wurde endgültig gelöscht.', document.name))
    return back_to_archive(request)


def selected_ids(data, name):
    # more than 18 digits don't fit into the database
    return [int(value) for value in data.getlist(name) if value.isdecimal() and len(value) <= 18]


@login_required
@require_POST
def move_documents(request):
    """Put documents into a folder, used by the list in the archive."""
    ids = set(selected_ids(request.POST, 'document'))
    folder_ids = selected_ids(request.POST, 'folder')
    if not ids or not (folder_ids or request.POST.get('folder') == 'none'):
        return HttpResponseBadRequest()
    folder = get_object_or_404(Folder, id=folder_ids[0]) if folder_ids else None
    documents = Document.objects.editable_by(request.user).filter(pk__in=ids)
    # all or none
    if documents.count() != len(ids):
        raise PermissionDenied
    # update() keeps the date of the document
    documents.update(folder=folder)
    return JsonResponse({'moved': len(ids)})


@login_required
def archive(request):
    """The page updates the list with the same URL while the user changes the filter."""
    # the trash is a view of its own with the same filter
    trash = request.GET.get('trash') == 'only'
    if trash:
        docs = Document.objects.trash_of(request.user)
    else:
        docs = Document.objects.visible_to(request.user)
    search_text = request.GET.get('search', '')
    # every word has to be found, but not necessarily in the same field
    for word in search_text.split():
        docs = docs.filter(
            Q(text__icontains=word) |
            Q(name__icontains=word) |
            Q(filename__icontains=word) |
            Q(notes__icontains=word)
        )
    selected = {name: selected_ids(request.GET, name) for name in ('status', 'doctype', 'person', 'tag')}
    for name in ('status', 'doctype', 'person'):
        if selected[name]:
            docs = docs.filter(**{f'{name}__in': selected[name]})
    # a document needs all selected tags
    for tag in selected['tag']:
        docs = docs.filter(tags=tag)

    tree = get_tree()
    folder = request.GET.get('folder', '')
    folder_path = ''
    if folder == 'none':
        docs = docs.filter(folder=None)
        folder_path = 'Ohne Ordner'
    elif selected_ids(request.GET, 'folder'):
        folder_id = selected_ids(request.GET, 'folder')[0]
        docs = docs.filter(folder__in=subtree_ids(tree, folder_id))
        folder_path = next((item.path for item in tree if item.pk == folder_id), 'Unbekannter Ordner')
    else:
        folder = ''

    count = docs.count()
    docs = docs.select_related('status', 'doctype', 'person', 'owner').prefetch_related('tags')
    docs = docs.order_by('-docdate', '-id')[:100]
    paths = {item.pk: item.path for item in tree}
    for doc in docs:
        doc.folder_path = paths.get(doc.folder_id)
    return render(request, 'archive.html', {
        'docs': docs,
        'count': count,
        'editable': set(Document.objects.editable_by(request.user).filter(
            pk__in=[doc.pk for doc in docs]).values_list('pk', flat=True)),
        'search_text': search_text,
        'trash': trash,
        'folder': folder,
        'folder_path': folder_path,
        'folders': tree,
        'selected': selected,
        'tags': Tag.objects.order_by('tag'),
        'status_options': Status.objects.all(),
        'doctypes': Doctype.objects.order_by('doctype'),
        'persons': Person.objects.order_by('person'),
        }
    )


def manage_category(request, form_class, name, parameter, field, icon, title, new, change, delete):
    """List, add, rename and delete folders, tags, document types or persons.

    name is the field with the name, parameter the one of the filter in the
    archive, field the one of the document.
    """
    model = form_class.Meta.model
    hierarchical = model is Folder
    form = form_class()
    if request.method == 'POST':
        # the search is part of the address and kept
        response = redirect(request.get_full_path())
        if 'delete' in request.POST:
            obj = get_object_or_404(model, pk__in=selected_ids(request.POST, 'delete'))
            if (obj.get_number_of_items or hierarchical and obj.subfolders.exists()
                    or obj.pk in ArchiveTemplate.used_ids(model)):
                messages.error(request, format_html('<b>{}</b> wird noch benutzt und wurde nicht gelöscht.', obj))
            else:
                obj.delete()
            return response
        obj = None
        if 'save_edited' in request.POST:
            obj = get_object_or_404(model, pk__in=selected_ids(request.POST, 'save_edited'))
        form = form_class(request.POST, instance=obj)
        if form.is_valid():
            form.save()
            return response

    # all documents, also those the user can't see or in the trash
    numbers = dict(Document.objects.order_by().values_list(field).annotate(Count('pk')))
    if hierarchical:
        entries = get_tree()
    else:
        entries = sorted(model.objects.all(), key=sort_key)
        for entry in entries:
            entry.depth, entry.path, entry.has_children = 0, str(entry), False
    used_in_templates = ArchiveTemplate.used_ids(model)
    for entry in entries:
        entry.number = numbers.get(entry.pk, 0)
        entry.in_use = entry.number > 0 or entry.has_children or entry.pk in used_in_templates
    return render(request, 'categories.html', {
        'entries': entries,
        'form': form,
        'name_field': form[name],
        'hierarchical': hierarchical,
        'category': {
            'parameter': parameter, 'icon': icon, 'title': title, 'new': new, 'change': change, 'delete': delete},
    })


@login_required
def folders(request):
    return manage_category(
        request, FolderForm, 'name', 'folder', 'folder', 'bi-folder-fill', 'Ordner',
        'Neuen Ordner erstellen', 'Ordner ändern', 'Ordner löschen')


@login_required
def tags(request):
    return manage_category(
        request, TagForm, 'tag', 'tag', 'tags', 'bi-tags-fill', 'Tags',
        'Neuen Tag erstellen', 'Tag ändern', 'Tag löschen')


@login_required
def doctypes(request):
    return manage_category(
        request, DoctypeForm, 'doctype', 'doctype', 'doctype', 'bi-file-earmark-text-fill', 'Dokumentenarten',
        'Neue Dokumentenart erstellen', 'Dokumentenart ändern', 'Dokumentenart löschen')


@login_required
def persons(request):
    return manage_category(
        request, PersonForm, 'person', 'person', 'person', 'bi-person-vcard-fill', 'Personen',
        'Neue Person erstellen', 'Person ändern', 'Person löschen')


@scaninput_required
def archive_templates(request):
    templates = sorted(ArchiveTemplate.objects.select_related(
        'status', 'doctype', 'person').prefetch_related('persons', 'tags'), key=sort_key)
    paths = {folder.pk: folder.path for folder in get_tree()}
    for template in templates:
        template.folder_path = paths.get(template.folder_id, '')
    return render(request, 'archive_templates.html', {'templates': templates})


@scaninput_required
def edit_archive_template(request, id=None):
    """Change a template, or add a new one without id."""
    template = get_object_or_404(ArchiveTemplate, id=id) if id else ArchiveTemplate()
    # the form changes the template, even if the new name is not valid
    name = template.name
    if id and 'delete' in request.POST:
        template.delete()
        messages.info(request, format_html('Die Vorlage <b>{}</b> wurde gelöscht.', name))
        return redirect('archive_templates')
    form = ArchiveTemplateForm(request.POST or None, instance=template)
    if form.is_valid():
        form.save()
        return redirect('archive_templates')
    return render(request, 'archive_template_form.html', {'form': form, 'name': name})


def pdf_response(path, as_attachment=False):
    try:
        file = open(path, 'rb')
    except OSError:
        raise Http404
    # always PDF, so that a browser never executes an uploaded HTML file
    response = FileResponse(
        file, as_attachment=as_attachment, filename=os.path.basename(path), content_type='application/pdf')
    # otherwise the browser could show the file after logging out
    response['Cache-Control'] = 'private, no-store'
    return response


def is_plain_name(name):
    return name not in ('.', '..') and '/' not in name and '\\' not in name


@login_required
@xframe_options_sameorigin
def download(request, filefolder, filename):
    if not is_plain_name(filefolder) or not is_plain_name(filename):
        raise Http404
    # the file has to belong to a document (or an old version of it) which the user may see
    old_versions = Version.objects.filter(filefolder=filefolder, filename=filename)
    if not Document.objects.with_trash(request.user).filter(
            Q(filefolder=filefolder, filename=filename) | Q(pk__in=old_versions.values('docid'))).exists():
        raise Http404
    try:
        return pdf_response(safe_join(settings.MEDIA_ROOT, 'data', filefolder, filename))
    except SuspiciousFileOperation:
        raise Http404


def get_selected_documents(request):
    """The documents in the URL, all or none."""
    ids = set(selected_ids(request.GET, 'document'))
    documents = list(Document.objects.visible_to(request.user).filter(pk__in=ids).order_by('-docdate', '-id'))
    if not documents or len(documents) != len(ids):
        raise Http404
    return documents


@login_required
def download_documents(request):
    """Save the file of one document or a ZIP archive with those of several documents.

    Not every browser can save several files at once.
    """
    documents = get_selected_documents(request)
    if len(documents) == 1:
        return pdf_response(documents[0].path, as_attachment=True)
    # on the disk, there is no limit for the size
    file = tempfile.TemporaryFile()
    try:
        used = set()
        # PDF files are already compressed
        with zipfile.ZipFile(file, 'w', zipfile.ZIP_STORED, strict_timestamps=False) as archive:
            for document in documents:
                archive.write(document.path, unique_name(document.filename, used))
    except OSError:
        file.close()
        raise Http404
    file.seek(0)
    response = FileResponse(
        file, as_attachment=True, filename=f'Dokumente {timezone.localdate().isoformat()}.zip',
        content_type='application/zip')
    response['Cache-Control'] = 'private, no-store'
    return response


def unique_name(name, used):
    """Add a number if the name is already used. Windows and macOS ignore upper and lower case."""
    base, extension = os.path.splitext(name)
    number = 1
    while name.casefold() in used:
        number += 1
        name = f'{base} ({number}){extension}'
    used.add(name.casefold())
    return name


@login_required
def email_draft(request):
    """Download an e-mail draft with one or more documents as attachments."""
    documents = get_selected_documents(request)
    try:
        content = create_draft(documents)
    except DraftTooLarge:
        messages.error(request, 'Die ausgewählten Dateien sind zusammen zu groß für eine E-Mail.')
        return redirect('archive')
    except FileNotFoundError:
        raise Http404
    name = os.path.splitext(documents[0].filename)[0] if len(documents) == 1 else 'Dokumente'
    response = HttpResponse(content, content_type='message/rfc822')
    response['Content-Disposition'] = content_disposition_header(True, f'{name}.eml')
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@xframe_options_sameorigin
def download_inbox(request, source, name):
    return pdf_response(get_inbox_file_or_404(request, source, name).path)


@login_required
def thumbnail(request, id):
    return thumbnail_response(request, get_thumbnail(
        get_object_or_404(Document.objects.with_trash(request.user), id=id)))


@login_required
def thumbnail_inbox(request, source, name):
    return thumbnail_response(
        request, get_inbox_thumbnail(get_inbox_file_or_404(request, source, name).path))


def thumbnail_response(request, path):
    if path is None:
        raise Http404
    # The browser may keep the image, but has to ask each time, so that the
    # permission is always checked.
    etag = f'"{os.path.splitext(os.path.basename(path))[0]}"'
    response = get_conditional_response(request, etag=etag)
    if response is None:
        response = FileResponse(open(path, 'rb'), content_type='image/jpeg')
    response['ETag'] = etag
    response['Cache-Control'] = 'private, no-cache'
    return response
