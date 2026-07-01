from django.urls import path

from apps.playground import views

app_name = "playground"

urlpatterns = [
    path("", views.index, name="index"),
    path("api/bootstrap", views.bootstrap, name="bootstrap"),
    path("api/stuck", views.stuck, name="stuck"),
    path("api/relay", views.relay, name="relay"),
    path("api/sweep", views.sweep, name="sweep"),
    path("api/reconcile", views.reconcile_view, name="reconcile"),
    path("api/transfer/<uuid:transfer_id>", views.transfer_detail, name="transfer_detail"),
]
