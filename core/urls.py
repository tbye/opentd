from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("gallery/", views.gallery, name="gallery"),
    path("play/<str:share_code>/", views.play_game, name="play_game"),
    path(
        "play/<str:share_code>/export.json",
        views.export_game_json,
        name="export_game",
    ),
    path("dashboard/import/", views.import_game, name="import_game"),
    path(
        "dashboard/game/<int:game_id>/delete/",
        views.delete_game,
        name="game_delete",
    ),
    path(
        "dashboard/draft/<int:draft_id>/delete/",
        views.delete_draft,
        name="draft_delete",
    ),
    path("editor/", views.editor, name="editor"),
    path("api/draft/", views.draft_api, name="draft_api"),
    path("api/stash-signup/", views.stash_and_signup, name="stash_and_signup"),
    path("api/game/new/", views.create_game_from_editor, name="game_create"),
    path("api/game/<int:game_id>/", views.save_owned_game, name="game_save"),
    path("accounts/beta-pending/", views.beta_pending, name="beta_pending"),
    path("staff/beta-signups/", views.beta_moderation_list, name="beta_moderation"),
    path(
        "staff/beta-signups/<int:app_id>/",
        views.beta_moderation_action,
        name="beta_moderation_action",
    ),
]
