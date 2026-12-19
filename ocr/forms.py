from django.forms import ModelForm
from .folders import get_tree, subtree_ids
from .models import ArchiveTemplate, Document, DocumentPermission, Folder, Tag, Doctype, Person
from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import Group, User
from django.db.models import Q
from django.forms.models import ModelChoiceIterator
from django.utils.safestring import mark_safe


class RegistrationForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = User
        fields = ('username', 'first_name', 'last_name', 'email')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # the administrator has to know who wants to get access
        for name, autocomplete in [
                ('first_name', 'given-name'), ('last_name', 'family-name'), ('email', 'email')]:
            self.fields[name].required = True
            self.fields[name].widget.attrs['autocomplete'] = autocomplete


class PermissionForm(forms.Form):
    """Access level of every user and group for one document."""
    CHOICES = [('', 'Kein Zugriff'), ('view', 'Lesen'), ('edit', 'Lesen und bearbeiten')]

    def __init__(self, *args, user, document=None, **kwargs):
        super().__init__(*args, prefix='permission', **kwargs)
        levels = {}
        owner_id = user.pk
        if document:
            owner_id = document.owner_id
            for permission in document.permissions.all():
                key = ('user', permission.user_id) if permission.user_id else ('group', permission.group_id)
                levels[key] = 'edit' if permission.can_edit else 'view'
        if document and user.is_superuser:
            self.fields['owner'] = forms.ModelChoiceField(
                User.objects.filter(Q(is_active=True) | Q(pk=owner_id)).order_by('username'),
                required=False, initial=owner_id, label='Besitzer', empty_label='(niemand)',
                widget=forms.Select(attrs={'class': 'form-select'}))

        # owner and administrators always have access
        users = User.objects.filter(
            Q(is_active=True, is_superuser=False) | Q(pk__in=[pk for kind, pk in levels if kind == 'user'])
        ).exclude(pk=owner_id).order_by('username')
        self.subjects = {}
        for kind, subjects in [('group', Group.objects.order_by('name')), ('user', users)]:
            for subject in subjects:
                label = str(subject)
                if kind == 'user' and subject.get_full_name():
                    label = f'{subject} ({subject.get_full_name()})'
                name = f'{kind}_{subject.pk}'
                self.subjects[name] = (kind, subject.pk)
                self.fields[name] = forms.ChoiceField(
                    choices=self.CHOICES, required=False, label=label,
                    initial=levels.get((kind, subject.pk), ''),
                    widget=forms.Select(attrs={'class': 'form-select form-select-sm'}))

    def group_fields(self):
        return [self[name] for name, (kind, _) in self.subjects.items() if kind == 'group']

    def user_fields(self):
        return [self[name] for name, (kind, _) in self.subjects.items() if kind == 'user']

    def save(self, document):
        for name, (kind, pk) in self.subjects.items():
            # not in the submitted page, e.g. because the user was created in the meantime
            if self.add_prefix(name) not in self.data:
                continue
            level = self.cleaned_data[name]
            if level:
                DocumentPermission.objects.update_or_create(
                    document=document, **{f'{kind}_id': pk}, defaults={'can_edit': level == 'edit'})
            else:
                DocumentPermission.objects.filter(document=document, **{f'{kind}_id': pk}).delete()
        if 'owner' in self.fields and self.add_prefix('owner') in self.data:
            Document.objects.filter(pk=document.pk).update(owner=self.cleaned_data['owner'])


def is_pdf(file):
    header = file.read(1024)
    file.seek(0)
    return file.name.lower().endswith('.pdf') and b'%PDF-' in header


class PDFFileMixin:
    def clean_file(self):
        file = self.cleaned_data['file']
        if 'file' in self.changed_data and not is_pdf(file):
            raise forms.ValidationError('Es handelt sich nicht um eine lesbare PDF-Datei.')
        return file


class FolderChoiceIterator(ModelChoiceIterator):
    def __iter__(self):
        if self.field.empty_label is not None:
            yield '', self.field.empty_label
        for folder in get_tree():
            yield self.choice(folder)


class FolderChoiceField(forms.ModelChoiceField):
    """Shows the folders in the order of the tree with their full path."""
    iterator = FolderChoiceIterator

    def label_from_instance(self, folder):
        return folder.path


class SearchableFieldsMixin:
    """Long lists, searchable_select.html adds the search field."""
    widgets = {
        'folder': forms.Select(attrs={
            'class': 'form-select', 'data-searchable': True, 'data-empty': '(kein Ordner)'}),
        'person': forms.Select(attrs={
            'class': 'form-select', 'data-searchable': True, 'data-empty': '(keine)'}),
        'tags': forms.SelectMultiple(attrs={
            'class': 'form-select', 'data-searchable': True, 'data-empty': '(keine)', 'data-badges': True}),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['person'].queryset = Person.objects.order_by('person')
        self.fields['tags'].queryset = Tag.objects.order_by('tag')


class DocumentFormInput(SearchableFieldsMixin, ModelForm):
    class Meta:
        model = Document

        fields = (
            'name',
            'status',
            'doctype',
            'docdate',
            'folder',
            'person',
            'tags',
            'notes',
        )

        # labels = {
        #     'name': mark_safe('<strong>Name/Bemerkung</strong>'),
        #     'status': mark_safe('<strong>Status</strong>'),
        #     'doctype': mark_safe('<strong>Dokumentenart</strong>'),
        #     'docdate': mark_safe('<strong>Datum</strong>'),
        #     'tags': mark_safe('<strong>Tags</strong>'),
        #     'notes': mark_safe('<strong>Notizen</strong>'),
        # }

        field_classes = {'folder': FolderChoiceField}

        widgets = {
            'name': forms.TextInput(attrs={'onfocus': 'hide_spinner()', 'class': 'form-control'}),
            'status': forms.Select(attrs={'class': 'form-select'}),
            'doctype': forms.Select(attrs={'class': 'form-select'}),
            'docdate': forms.TextInput({'type': 'date', 'class': 'form-control'}),
            **SearchableFieldsMixin.widgets,
            'notes': forms.Textarea(attrs={'class': 'form-control', 'style': 'height: 120px'}),
        }


class DocumentFormEdit(SearchableFieldsMixin, PDFFileMixin, ModelForm):
    class Meta:
        model = Document
        fields = (
            'name',
            'status',
            'doctype',
            'docdate',
            'resubmission',
            'folder',
            'person',
            'tags',
            'file',
            'notes',
        )

        # labels = {
        #     'name': mark_safe('<strong>Name/Bemerkung</strong>'),
        #     'status': mark_safe('<strong>Status</strong>'),
        #     'doctype': mark_safe('<strong>Dokumentenart</strong>'),
        #     'docdate': mark_safe('<strong>Datum</strong>'),
        #     'tags': mark_safe('<strong>Tags</strong>'),
        #     'file': mark_safe('<strong>Neue Version hochladen</strong>'),
        #     'notes': mark_safe('<strong>Notizen</strong>'),
        # }

        field_classes = {'folder': FolderChoiceField}

        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'status': forms.Select(attrs={'class': 'form-select'}),
            'doctype': forms.Select(attrs={'class': 'form-select'}),
            'docdate': forms.TextInput({'type': 'date', 'class': 'form-control'}),
            'resubmission': forms.TextInput({'type': 'date', 'class': 'form-control'}),
            **SearchableFieldsMixin.widgets,
            'file': forms.FileInput(attrs={'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'class': 'form-control', 'style': 'height: 120px'}),
        }


class ArchiveTemplateForm(SearchableFieldsMixin, ModelForm):
    match_all = forms.TypedChoiceField(
        label='Bedingung', choices=[
            ('False', 'Mindestens ein Schlagwort oder eine Person kommt vor'),
            ('True', 'Alle Schlagworte und Personen kommen vor')],
        coerce=lambda value: value == 'True', widget=forms.Select(attrs={'class': 'form-select'}))

    class Meta:
        model = ArchiveTemplate
        fields = ['name', 'keywords', 'persons', 'match_all', 'status', 'doctype', 'folder', 'person', 'tags']
        field_classes = {'folder': FolderChoiceField}
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'keywords': forms.Textarea(attrs={
                'class': 'form-control', 'rows': 5, 'aria-describedby': 'keywords_help'}),
            'persons': forms.SelectMultiple(attrs={
                'class': 'form-select', 'data-searchable': True, 'data-empty': '(keine)', 'data-badges': True}),
            'status': forms.Select(attrs={'class': 'form-select'}),
            'doctype': forms.Select(attrs={
                'class': 'form-select', 'data-searchable': True, 'data-empty': '(kein Vorschlag)'}),
            'folder': forms.Select(attrs={
                'class': 'form-select', 'data-searchable': True, 'data-empty': '(kein Vorschlag)'}),
            'person': forms.Select(attrs={
                'class': 'form-select', 'data-searchable': True, 'data-empty': '(gefundene Person)'}),
            'tags': forms.SelectMultiple(attrs={
                'class': 'form-select', 'data-searchable': True, 'data-empty': '(kein Vorschlag)',
                'data-badges': True}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['persons'].queryset = Person.objects.order_by('person')
        self.fields['doctype'].queryset = Doctype.objects.order_by('doctype')
        self.fields['status'].empty_label = '(kein Vorschlag)'

    def clean_keywords(self):
        keywords = []
        for line in self.cleaned_data['keywords'].splitlines():
            line = ' '.join(line.split())
            if line and not any(character.isalnum() for character in line):
                raise forms.ValidationError(f'„{line}“ enthält weder Buchstaben noch Ziffern.')
            if line and line.casefold() not in [keyword.casefold() for keyword in keywords]:
                keywords.append(line)
        return '\n'.join(keywords)

    def clean(self):
        cleaned_data = super().clean()
        if not self.errors:
            if not cleaned_data['keywords'] and not cleaned_data['persons']:
                raise forms.ValidationError('Gib mindestens ein Schlagwort oder eine Person an, nach der gesucht wird.')
            # a person who was found is a suggestion as well
            if not any(cleaned_data[name] for name in ('persons', 'status', 'doctype', 'folder', 'person', 'tags')):
                raise forms.ValidationError('Wähle mindestens eine Angabe aus, die vorgeschlagen werden soll.')
        return cleaned_data


class FolderForm(ModelForm):
    class Meta:
        model = Folder
        fields = ['name', 'parent']
        labels = {'name': 'Name', 'parent': 'Übergeordneter Ordner'}
        field_classes = {'parent': FolderChoiceField}

        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'parent': forms.Select(attrs={
                'class': 'form-select', 'data-searchable': True, 'data-empty': '(oberste Ebene)'}),
        }

    def clean_parent(self):
        parent = self.cleaned_data['parent']
        if parent and self.instance.pk and parent.pk in subtree_ids(get_tree(), self.instance.pk):
            raise forms.ValidationError('Ein Ordner kann nicht in sich selbst oder einen seiner Unterordner verschoben werden.')
        return parent

    def clean(self):
        cleaned_data = super().clean()
        if 'name' in cleaned_data and 'parent' in cleaned_data:
            siblings = Folder.objects.filter(parent=cleaned_data['parent']).exclude(pk=self.instance.pk)
            if cleaned_data['name'].casefold() in [folder.name.casefold() for folder in siblings]:
                self.add_error('name', 'An dieser Stelle gibt es schon einen Ordner mit diesem Namen.')
        return cleaned_data


class UniqueNameMixin:
    """No second entry with the same name, the fields in the database allow that."""
    def clean(self):
        cleaned_data = super().clean()
        field, = self.fields
        if field in cleaned_data:
            others = self.Meta.model.objects.exclude(pk=self.instance.pk).values_list(field, flat=True)
            if cleaned_data[field].casefold() in [name.casefold() for name in others]:
                self.add_error(field, 'Diesen Namen gibt es schon.')
        return cleaned_data


class TagForm(UniqueNameMixin, ModelForm):
    class Meta:
        model = Tag
        fields = [
            'tag'
        ]
        labels = {'tag': 'Name'}

        widgets = {
            'tag': forms.TextInput(attrs={'class': 'form-control'})
        }


class DoctypeForm(UniqueNameMixin, ModelForm):
    class Meta:
        model = Doctype
        fields = [
            'doctype'
        ]
        labels = {'doctype': 'Name'}

        widgets = {
            'doctype': forms.TextInput(attrs={'class': 'form-control'})
        }


class PersonForm(UniqueNameMixin, ModelForm):
    class Meta:
        model = Person
        fields = [
            'person'
        ]
        labels = {'person': 'Name'}

        widgets = {
            'person': forms.TextInput(attrs={'class': 'form-control'})
        }
