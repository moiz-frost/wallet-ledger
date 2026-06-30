from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("apps.common.urls")),
    # API routes are mounted under /api/v1/ as they are built, e.g.:
    #   path("api/v1/", include("apps.accounts.urls")),
    #   path("api/v1/", include("apps.transfers.urls")),
]
