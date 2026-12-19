from django.contrib import admin, messages
from .forms import ArchiveTemplateForm, FolderForm
from .models import ArchiveTemplate, Document, DocumentPermission, Folder, Tag, Status, Doctype, Version, Person
from .processing import purge


class SuperuserOnlyAdmin(admin.ModelAdmin):
    """The admin ignores document permissions, so staff users must not see these."""
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    has_add_permission = has_module_permission
    has_change_permission = has_view_permission
    has_delete_permission = has_view_permission

    def delete_model(self, request, obj):
        self.delete_queryset(request, [obj])

    def delete_queryset(self, request, queryset):
        # remove the files as well
        for obj in queryset:
            name = str(obj)
            try:
                purge(obj)
            except OSError:
                self.message_user(
                    request, f'"{name}" wurde nicht gelöscht, die Datei lässt sich nicht entfernen. '
                             'Ist sie gerade geöffnet?', messages.ERROR)


class DocumentPermissionInline(admin.TabularInline):
    model = DocumentPermission
    extra = 0


class DocumentCustomAdmin(SuperuserOnlyAdmin):
    list_display = ('name', 'owner', 'status', 'doctype', 'date', 'filename', 'deleted_at')
    list_filter = ('deleted_at', 'owner', 'name', 'status', 'doctype', 'date', 'filename')
    inlines = [DocumentPermissionInline]
    readonly_fields = ('deleted_at', 'deleted_by')


class FolderAdmin(admin.ModelAdmin):
    # prevents a folder from being moved into itself
    form = FolderForm
    list_display = ('name', 'parent')


class ArchiveTemplateAdmin(admin.ModelAdmin):
    form = ArchiveTemplateForm


# Register your models here.
admin.site.register(Document, DocumentCustomAdmin)
admin.site.register(Status)
admin.site.register(Doctype)
admin.site.register(Person)
admin.site.register(Tag)
admin.site.register(Folder, FolderAdmin)
admin.site.register(ArchiveTemplate, ArchiveTemplateAdmin)
admin.site.register(Version, SuperuserOnlyAdmin)
