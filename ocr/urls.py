from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy
from django.views.generic import RedirectView
from . import views

urlpatterns = [
    path('accounts/login/', auth_views.LoginView.as_view(
        template_name='accounts/login.html', redirect_authenticated_user=True), name='login'),
    path('accounts/logout/', auth_views.LogoutView.as_view(
        http_method_names=['post', 'options']), name='logout'),
    path('accounts/password/', auth_views.PasswordChangeView.as_view(
        template_name='accounts/password_change.html',
        success_url=reverse_lazy('archive')), name='change_password'),
    path('accounts/register/', views.register, name='register'),
    path('', views.archive, name="archive"),
    path('archive/move', views.move_documents, name="move_documents"),
    path('archive/<int:id>', views.edit, name="edit"),
    path('archive/<int:id>/ocr', views.repeat_ocr, name="repeat_ocr"),
    path('archive/<int:id>/trash', views.move_to_trash, name="move_to_trash"),
    path('archive/<int:id>/restore', views.restore, name="restore"),
    path('archive/<int:id>/purge', views.purge_document, name="purge"),
    path('thumbnail/<int:id>', views.thumbnail, name="thumbnail"),
    path('inbox/', views.inbox, name="inbox"),
    path('inbox/upload', views.upload, name="upload"),
    # source: scan or upload
    path('inbox/<source>/<name>', views.inbox_file, name="inbox_file"),
    path('inbox/<source>/<name>/discard', views.discard_inbox_file, name="discard_inbox_file"),
    path('inbox/<source>/<name>/pdf', views.download_inbox, name="download_inbox"),
    path('inbox/<source>/<name>/suggestions', views.suggest_inbox, name="suggest_inbox"),
    path('inbox/<source>/<name>/thumbnail', views.thumbnail_inbox, name="thumbnail_inbox"),
    # former page, for bookmarks
    path('scaninput/', RedirectView.as_view(pattern_name='inbox')),
    path('folders/', views.folders, name="folders"),
    path('tags/', views.tags, name="tags"),
    path('doctypes/', views.doctypes, name="doctypes"),
    path('persons/', views.persons, name="persons"),
    path('templates/', views.archive_templates, name="archive_templates"),
    path('templates/new', views.edit_archive_template, name="new_archive_template"),
    path('templates/<int:id>', views.edit_archive_template, name="edit_archive_template"),
    path('download/', views.download_documents, name='download_documents'),
    path('download/<filefolder>/<filename>', views.download, name='download'),
    # MEDIA_URL of a file, used by the links in the admin. There must never be a
    # route (or web server rule) which serves the media folder without checks.
    path('media/data/<filefolder>/<filename>', views.download),
    path('email/', views.email_draft, name='email_draft'),
]
