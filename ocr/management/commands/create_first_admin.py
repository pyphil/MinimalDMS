import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Create an administrator from DJANGO_SUPERUSER_* in .env, if there is none yet.'

    def handle(self, *args, **options):
        User = get_user_model()
        if User.objects.filter(is_superuser=True).exists():
            self.stdout.write('An administrator already exists, nothing to do.')
            return
        username = os.environ.get('DJANGO_SUPERUSER_USERNAME')
        password = os.environ.get('DJANGO_SUPERUSER_PASSWORD')
        if not username or not password:
            self.stderr.write(
                'No administrator created: set DJANGO_SUPERUSER_USERNAME and '
                'DJANGO_SUPERUSER_PASSWORD in .env or run "manage.py createsuperuser".')
            return
        User.objects.create_superuser(username, os.environ.get('DJANGO_SUPERUSER_EMAIL', ''), password)
        self.stdout.write(f'Administrator {username} created.')
