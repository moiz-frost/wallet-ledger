from django.urls import path

from .views import healthz

app_name = "common"

urlpatterns = [
    path("healthz", healthz, name="healthz"),
]
