from django.urls import path

from apps.playground import views

app_name = "playground"

urlpatterns = [
    path("", views.index, name="index"),
    path("api/bootstrap", views.bootstrap, name="bootstrap"),
    path("api/stuck", views.stuck, name="stuck"),
    path("api/relay", views.relay, name="relay"),
    path("api/sweep", views.sweep, name="sweep"),
    path("api/dead-letter", views.dead_letter, name="dead_letter"),
    path("api/replay-dead", views.replay_dead, name="replay_dead"),
    path("api/reconcile", views.reconcile_view, name="reconcile"),
    path("api/transfer/<uuid:public_id>", views.transfer_detail, name="transfer_detail"),
]
