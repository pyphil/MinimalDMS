from django.forms import ModelForm
from .models import Document, DocumentPermission, Tag, Doctype, Person
from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import Group, User
from django.db.models import Q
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


class PDFFileMixin:
    def clean_file(self):
        file = self.cleaned_data['file']
        if 'file' in self.changed_data:
            header = file.read(1024)
            file.seek(0)
            if not file.name.lower().endswith('.pdf') or b'%PDF-' not in header:
                raise forms.ValidationError('Es handelt sich nicht um eine lesbare PDF-Datei.')
        return file


class SearchableFieldsMixin:
    """Long lists, searchable_select.html adds the search field."""
    widgets = {
        'person': forms.Select(attrs={
            'class': 'form-select', 'data-searchable': True, 'data-empty': '(keine)'}),
        'tags': forms.SelectMultiple(attrs={
            'class': 'form-select', 'data-searchable': True, 'data-empty': '(keine)', 'data-badges': True}),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['person'].queryset = Person.objects.order_by('person')
        self.fields['tags'].queryset = Tag.objects.order_by('tag')


class DocumentForm(SearchableFieldsMixin, PDFFileMixin, ModelForm):
    class Meta:
        model = Document
        fields = (
            'name',
            'status',
            'doctype',
            'docdate',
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
        #     'file': mark_safe('<strong>Dateiupload</strong>'),
        #     'notes': mark_safe('<strong>Notizen</strong>'),
        # }

        widgets = {
            'name': forms.TextInput(attrs={'onfocus': 'hide_spinner()', 'class': 'form-control'}),
            'status': forms.Select(attrs={'class': 'form-select'}),
            'doctype': forms.Select(attrs={'class': 'form-select'}),
            'docdate': forms.TextInput({'type': 'date', 'class': 'form-control'}),
            **SearchableFieldsMixin.widgets,
            'file': forms.FileInput(attrs={'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'class': 'form-control', 'style': 'height: 120px'}),
        }


class DocumentFormInput(SearchableFieldsMixin, ModelForm):
    class Meta:
        model = Document

        fields = (
            'name',
            'status',
            'doctype',
            'docdate',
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


class TagForm(ModelForm):
    class Meta:
        model = Tag
        fields = [
            'tag'
        ]

        widgets = {
            'tag': forms.TextInput(attrs={'class': 'form-control'})
        }


class DoctypeForm(ModelForm):
    class Meta:
        model = Doctype
        fields = [
            'doctype'
        ]

        widgets = {
            'doctype': forms.TextInput(attrs={'class': 'form-control'})
        }


class PersonForm(ModelForm):
    class Meta:
        model = Person
        fields = [
            'person'
        ]

        widgets = {
            'person': forms.TextInput(attrs={'class': 'form-control'})
        }
