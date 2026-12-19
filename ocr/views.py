from django.shortcuts import get_object_or_404, redirect, render
from .forms import (
    DocumentForm, DocumentFormEdit, DocumentFormInput, TagForm, DoctypeForm, PermissionForm, PersonForm,
    RegistrationForm,
)
from .models import Document, Version, Tag, Status, Doctype, Person
from .processing import get_thumbnail, purge, start_ocr
from django.http import FileResponse, Http404
from django.conf import settings
from django.db import transaction
from django.db.models import Q
import os
import datetime
import shutil
from uuid import uuid4
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied, SuspiciousFileOperation
from django.utils import timezone
from django.utils._os import safe_join
from django.utils.cache import get_conditional_response
from django.utils.html import format_html
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST


def process_document(request, document):
    """Recognize the text in the background and tell the user about it."""
    start_ocr(document)
    messages.info(request, format_html(
        '<i class="bi bi-hourglass-split"></i> <b>{}</b> wird im Hintergrund verarbeitet.',
        document.name))


def scaninput_required(view):
    # Files in the inbox folder don't belong to anyone yet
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
    f = DocumentForm()
    permission_form = PermissionForm(request.POST or None, user=request.user)

    if request.method == 'POST':
        f = DocumentForm(request.POST, request.FILES)
        if f.is_valid() and permission_form.is_valid():
            with transaction.atomic():
                f.instance.owner = request.user
                document = f.save()
                permission_form.save(document)
            process_document(request, document)
            return redirect('archive')

    return render(request, 'inbox.html', {'form': f, 'permission_form': permission_form})


@scaninput_required
def scaninput(request):
    inbox_files = get_inbox_files()

    return render(request, 'scaninput.html', {'inbox_files': inbox_files})


@scaninput_required
def inbox_scaninput(request):
    file = request.POST.get('save') or request.POST.get('inbox_file')
    # only accept files which are really in the inbox, never a path
    if file not in [f['filename'] for f in get_inbox_files()]:
        return redirect('scaninput')

    f = DocumentFormInput()
    permission_form = PermissionForm(request.POST if request.POST.get('save') else None, user=request.user)
    if request.POST.get('save'):
        f = DocumentFormInput(request.POST)
        if f.is_valid() and permission_form.is_valid():
            uuid_dir = str(uuid4())
            dest_path = os.path.join(settings.MEDIA_ROOT, 'data', uuid_dir)
            # if the file can't be moved, the document isn't saved either
            with transaction.atomic():
                document = f.save(commit=False)
                document.owner = request.user
                document.file = f'data/{uuid_dir}/{file}'
                document.save()
                f.save_m2m()
                permission_form.save(document)
                os.makedirs(dest_path)
                shutil.move(os.path.join(settings.MEDIA_ROOT, 'inbox', file), dest_path)
            process_document(request, document)
            return redirect('archive')

    return render(request, 'inbox_scaninput.html', {
        'form': f, 'file': file, 'permission_form': permission_form})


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


def selected_ids(request, name):
    # more than 18 digits don't fit into the database
    return [int(value) for value in request.GET.getlist(name) if value.isdecimal() and len(value) <= 18]


@login_required
def archive(request):
    """The page updates the list with the same URL while the user changes the filter."""
    trash = request.GET.get('trash', '')
    if trash == 'only':
        docs = Document.objects.trash_of(request.user)
    elif trash == 'include':
        docs = Document.objects.with_trash(request.user)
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
    selected = {name: selected_ids(request, name) for name in ('status', 'doctype', 'person', 'tag')}
    for name in ('status', 'doctype', 'person'):
        if selected[name]:
            docs = docs.filter(**{f'{name}__in': selected[name]})
    # a document needs all selected tags
    for tag in selected['tag']:
        docs = docs.filter(tags=tag)

    count = docs.count()
    docs = docs.select_related('status', 'doctype', 'person', 'owner').prefetch_related('tags')
    docs = docs.order_by('-docdate', '-id')[:100]
    return render(request, 'archive.html', {
        'docs': docs,
        'count': count,
        'editable': set(Document.objects.editable_by(request.user).filter(
            pk__in=[doc.pk for doc in docs]).values_list('pk', flat=True)),
        'search_text': search_text,
        'trash': trash,
        'selected': selected,
        'tags': Tag.objects.order_by('tag'),
        'status_options': Status.objects.all(),
        'doctypes': Doctype.objects.order_by('doctype'),
        'persons': Person.objects.order_by('person'),
        }
    )


def get_inbox_files():
    # Define the directory path
    directory_path = os.path.join(settings.MEDIA_ROOT, 'inbox')

    # Initialize a list to store file information
    file_list = []

    # Check if the directory exists
    if os.path.exists(directory_path) and os.path.isdir(directory_path):
        # List all files in the directory
        files = os.listdir(directory_path)

        # Loop through the files and gather information
        for file_name in files:
            file_path = os.path.join(directory_path, file_name)

            # Check if the path is a file (not a directory)
            if os.path.isfile(file_path):
                # Get file creation time (you can also use other attributes like modification time)
                creation_time = os.path.getctime(file_path)

                # Append file information to the list
                file_list.append({
                    'filename': file_name,
                    'creation_time': datetime.datetime.fromtimestamp(creation_time),
                })

    # Render the template and pass the file_list data to it
    return file_list


@login_required
def tags(request):
    tags = Tag.objects.all()
    new_form = TagForm()
    forms = []
    for tag in tags:
        forms.append(TagForm(instance=tag))

    if request.method == 'POST':
        if request.POST.get('save_new'):
            new_form = TagForm(request.POST)
            if new_form.is_valid():
                new_form.save()
                return redirect('tags')
        if request.POST.get('save_edited'):
            obj = Tag.objects.get(id=request.POST.get('save_edited'))
            edited_form = TagForm(request.POST, instance=obj)
            if edited_form.is_valid():
                edited_form.save()
                return redirect('tags')
        if request.POST.get('delete'):
            obj = Tag.objects.get(id=request.POST.get('delete'))
            if obj.get_number_of_items == 0:
                obj.delete()
                return redirect('tags')

    return render(request, "tags.html", {
        'tags': tags,
        'forms': forms,
        'new_form': new_form,
        }
    )


@login_required
def doctypes(request):
    doctypes = Doctype.objects.all()
    new_form = DoctypeForm()
    forms = []
    for doctype in doctypes:
        forms.append(DoctypeForm(instance=doctype))

    if request.method == 'POST':
        if request.POST.get('save_new'):
            new_form = DoctypeForm(request.POST)
            if new_form.is_valid():
                new_form.save()
                return redirect('doctypes')
        if request.POST.get('save_edited'):
            obj = Doctype.objects.get(id=request.POST.get('save_edited'))
            edited_form = DoctypeForm(request.POST, instance=obj)
            if edited_form.is_valid():
                edited_form.save()
                return redirect('doctypes')
        if request.POST.get('delete'):
            obj = Doctype.objects.get(id=request.POST.get('delete'))
            if obj.get_number_of_items == 0:
                obj.delete()
                return redirect('doctypes')

    return render(request, "doctypes.html", {
        'doctypes': doctypes,
        'forms': forms,
        'new_form': new_form,
        }
    )


@login_required
def persons(request):
    persons = Person.objects.all()
    new_form = PersonForm()
    forms = []
    for person in persons:
        forms.append(PersonForm(instance=person))

    if request.method == 'POST':
        if request.POST.get('save_new'):
            new_form = PersonForm(request.POST)
            if new_form.is_valid():
                new_form.save()
                return redirect('persons')
        if request.POST.get('save_edited'):
            obj = Person.objects.get(id=request.POST.get('save_edited'))
            edited_form = PersonForm(request.POST, instance=obj)
            if edited_form.is_valid():
                edited_form.save()
                return redirect('persons')
        if request.POST.get('delete'):
            obj = Person.objects.get(id=request.POST.get('delete'))
            if obj.get_number_of_items == 0:
                obj.delete()
                return redirect('persons')

    return render(request, "persons.html", {
        'persons': persons,
        'forms': forms,
        'new_form': new_form,
        }
    )


def pdf_response(*path):
    try:
        file = open(safe_join(settings.MEDIA_ROOT, *path), 'rb')
    except (OSError, SuspiciousFileOperation):
        raise Http404
    # always PDF, so that a browser never executes an uploaded HTML file
    response = FileResponse(file, filename=path[-1], content_type='application/pdf')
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
    return pdf_response('data', filefolder, filename)


@scaninput_required
@xframe_options_sameorigin
def download_inbox(request, file):
    if not is_plain_name(file):
        raise Http404
    return pdf_response('inbox', file)


@login_required
def thumbnail(request, id):
    path = get_thumbnail(get_object_or_404(Document.objects.with_trash(request.user), id=id))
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
