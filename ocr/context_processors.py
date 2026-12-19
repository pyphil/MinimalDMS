from django.conf import settings
from django.contrib.auth.models import User
from .models import Document
from datetime import date


def get_resubmission_files(request):
    # document names must not show up on the login page
    if not request.user.is_authenticated:
        return {'files': [], 'allow_registration': settings.ALLOW_REGISTRATION}
    today = date.today()
    obj = Document.objects.visible_to(request.user).filter(resubmission__lte=today).select_related('status').order_by('resubmission')
    files = []
    for file in obj:
        if file.status.id == 3:
            files.append({'name': file.name, 'id': file.id, 'resubmission_date': file.resubmission})
    context = {'files': files}
    if request.user.is_superuser:
        # registered, but never activated
        context['waiting_accounts'] = User.objects.filter(is_active=False, last_login=None).count()
    return context
