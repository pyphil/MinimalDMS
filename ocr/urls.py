from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy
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
    path('archive/<int:id>', views.edit, name="edit"),
    path('archive/<int:id>/ocr', views.repeat_ocr, name="repeat_ocr"),
    path('archive/<int:id>/trash', views.move_to_trash, name="move_to_trash"),
    path('archive/<int:id>/restore', views.restore, name="restore"),
    path('archive/<int:id>/purge', views.purge_document, name="purge"),
    path('thumbnail/<int:id>', views.thumbnail, name="thumbnail"),
    path('inbox/', views.inbox, name="inbox"),
    path('scaninput/', views.scaninput, name="scaninput"),
    path('inbox_scaninput/', views.inbox_scaninput, name="inbox_scaninput"),
    path('tags/', views.tags, name="tags"),
    path('doctypes/', views.doctypes, name="doctypes"),
    path('persons/', views.persons, name="persons"),
    path('download/<filefolder>/<filename>', views.download, name='download'),
    # MEDIA_URL of a file, used by the links in the admin. There must never be a
    # route (or web server rule) which serves the media folder without checks.
    path('media/data/<filefolder>/<filename>', views.download),
    path('download_inbox/<file>', views.download_inbox, name='download_inbox'),
]
