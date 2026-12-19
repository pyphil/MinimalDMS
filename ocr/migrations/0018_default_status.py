from django.db import migrations

# The app uses these ids, e.g. 3 shows the date of the resubmission
DEFAULT_STATUS = {1: 'Erledigt', 2: 'Offen', 3: 'Wiedervorlage'}


def create_default_status(apps, schema_editor):
    Status = apps.get_model('ocr', 'Status')
    # only for the first installation, never change existing entries
    if not Status.objects.exists():
        for id, status in DEFAULT_STATUS.items():
            Status.objects.create(id=id, status=status)


class Migration(migrations.Migration):

    dependencies = [
        ('ocr', '0017_document_permissions'),
    ]

    operations = [
        migrations.RunPython(create_default_status, migrations.RunPython.noop),
    ]
