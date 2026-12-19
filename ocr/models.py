from django.conf import settings
from django.db import models
from django.db.models import Q
import os
from uuid import uuid4


def document_upload_path(instance, filename):
    return f'data/{uuid4()}/{filename}'


class Status(models.Model):
    status = models.CharField(max_length=30)

    def __str__(self):
        return self.status


class Doctype(models.Model):
    doctype = models.CharField(max_length=30)

    def __str__(self):
        return self.doctype

    @property
    def get_number_of_items(self):
        number_of_items = len(Document.objects.filter(doctype=self.id))

        return number_of_items


class Person(models.Model):
    person = models.CharField(max_length=50)

    def __str__(self):
        return self.person
    
    @property
    def get_number_of_items(self):
        number_of_items = len(Document.objects.filter(person=self.id))

        return number_of_items


class Tag(models.Model):
    tag = models.CharField(max_length=30)

    def __str__(self):
        return self.tag

    @property
    def get_number_of_items(self):
        number_of_items = len(Document.objects.filter(tags=self.id))

        return number_of_items


class Folder(models.Model):
    name = models.CharField(max_length=50)
    # folders which are still in use can't be deleted
    parent = models.ForeignKey(
        'self', on_delete=models.PROTECT, blank=True, null=True, related_name='subfolders')

    def __str__(self):
        return self.name

    @property
    def get_number_of_items(self):
        return Document.objects.filter(folder=self.id).count()


class ArchiveTemplate(models.Model):
    """Suggestions for archiving files in which certain words or persons occur."""
    name = models.CharField('Name', max_length=60, unique=True)

    keywords = models.TextField('Schlagworte', max_length=1000, blank=True)
    persons = models.ManyToManyField(
        Person, blank=True, related_name='+', verbose_name='Personen')
    match_all = models.BooleanField('Bedingung', default=False)

    # entries which are still in use can't be deleted
    status = models.ForeignKey(
        Status, on_delete=models.PROTECT, blank=True, null=True, related_name='+', verbose_name='Status')
    doctype = models.ForeignKey(
        Doctype, on_delete=models.PROTECT, blank=True, null=True, related_name='+', verbose_name='Dokumentenart')
    folder = models.ForeignKey(
        Folder, on_delete=models.PROTECT, blank=True, null=True, related_name='+', verbose_name='Ordner')
    person = models.ForeignKey(
        Person, on_delete=models.PROTECT, blank=True, null=True, related_name='+', verbose_name='Person')
    tags = models.ManyToManyField(Tag, blank=True, related_name='+', verbose_name='Tags')

    class Meta:
        verbose_name = 'Archivierungsvorlage'
        verbose_name_plural = 'Archivierungsvorlagen'

    def __str__(self):
        return self.name

    @property
    def keyword_list(self):
        return [line.strip() for line in self.keywords.splitlines() if line.strip()]

    @classmethod
    def used_ids(cls, model):
        """The ids of all folders, tags, document types or persons in the templates."""
        return {
            pk for field in cls._meta.get_fields() if field.related_model is model
            for pk in cls.objects.filter(**{f'{field.name}__isnull': False}).values_list(field.name, flat=True)}


class DocumentQuerySet(models.QuerySet):
    def _allowed(self, user, **permission):
        if not user.is_active:
            return self.none()
        if user.is_superuser:
            return self
        permissions = DocumentPermission.objects.filter(
            Q(user=user) | Q(group__in=user.groups.all()), **permission)
        return self.filter(Q(owner=user) | Q(pk__in=permissions.values('document')))

    def visible_to(self, user):
        return self._allowed(user).filter(deleted_at=None)

    def editable_by(self, user):
        return self._allowed(user, can_edit=True).filter(deleted_at=None)

    def trash_of(self, user):
        """Shared documents in the trash are only visible to the owner and administrators."""
        if not user.is_active:
            return self.none()
        trash = self.filter(deleted_at__isnull=False)
        return trash if user.is_superuser else trash.filter(owner=user)

    def with_trash(self, user):
        return self.visible_to(user) | self.trash_of(user)


class Document(models.Model):
    OCR_PENDING = 'pending'
    OCR_DONE = 'done'
    OCR_ERROR = 'error'
    OCR_STATUS = [
        (OCR_PENDING, 'Texterkennung läuft'),
        (OCR_DONE, 'Texterkennung abgeschlossen'),
        (OCR_ERROR, 'Texterkennung fehlgeschlagen'),
    ]

    # Documents without owner are only visible to administrators and to users
    # and groups with a DocumentPermission.
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True,
        related_name='documents')
    name = models.CharField(max_length=260)
    status = models.ForeignKey(Status, on_delete=models.DO_NOTHING)
    doctype = models.ForeignKey(Doctype, on_delete=models.DO_NOTHING)
    person = models.ForeignKey(Person, on_delete=models.DO_NOTHING, blank=True, null=True)
    tags = models.ManyToManyField(Tag, blank=True)
    folder = models.ForeignKey(
        Folder, on_delete=models.PROTECT, blank=True, null=True, related_name='documents')
    date = models.DateTimeField(auto_now=True, null=True, blank=True)
    docdate = models.DateField()
    resubmission = models.DateField(null=True, blank=True)
    text = models.TextField(null=True, blank=True)
    # 42 characters are the folder, Django shortens longer file names
    file = models.FileField(upload_to=document_upload_path, max_length=200)
    filename = models.CharField(max_length=260, null=True, blank=True)
    filefolder = models.CharField(max_length=36, null=True, blank=True)
    notes = models.TextField(max_length=500, blank=True)
    ocr_status = models.CharField(
        max_length=10, choices=OCR_STATUS, default=OCR_DONE, editable=False)

    # set while the document is in the trash
    deleted_at = models.DateTimeField(null=True, blank=True, editable=False)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, editable=False,
        related_name='+')

    objects = DocumentQuerySet.as_manager()

    class Meta:
        permissions = [('access_scaninput', 'Darf Dateien im Scaninput sehen und archivieren')]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # file.name is data/<filefolder>/<filename>, the name is only known now
        path = self.file.name.split('/') if self.file else []
        if len(path) > 1 and path[-2:] != [self.filefolder, self.filename]:
            self.filefolder, self.filename = path[-2:]
            super().save(update_fields=['filefolder', 'filename'])

    def can_edit(self, user):
        return Document.objects.editable_by(user).filter(pk=self.pk).exists()

    def is_managed_by(self, user):
        """May change the permissions, move to the trash and restore."""
        return user.is_superuser or (self.owner_id is not None and self.owner_id == user.pk)

    @property
    def path(self):
        return os.path.join(settings.MEDIA_ROOT, 'data', self.filefolder or '', self.filename or '')


class DocumentPermission(models.Model):
    """Access for exactly one user or one group."""
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name='permissions')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, blank=True, null=True,
        related_name='document_permissions')
    group = models.ForeignKey(
        'auth.Group', on_delete=models.CASCADE, blank=True, null=True,
        related_name='document_permissions')
    can_edit = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(user__isnull=True, group__isnull=False) | Q(user__isnull=False, group__isnull=True),
                name='permission_for_user_or_group'),
            models.UniqueConstraint(fields=['document', 'user'], name='one_permission_per_user'),
            models.UniqueConstraint(fields=['document', 'group'], name='one_permission_per_group'),
        ]

    def __str__(self):
        return f'{self.document}: {self.user or self.group}'


class Version(models.Model):
    docid = models.IntegerField()
    version = models.IntegerField(blank=True, null=True)
    date = models.DateTimeField()
    file = models.FileField()
    filename = models.CharField(max_length=260, null=True, blank=True)
    filefolder = models.CharField(max_length=36, null=True, blank=True)
