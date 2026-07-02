from django.urls import path

from apps.transfers import views

app_name = "transfers"

urlpatterns = [
    path("transfers/", views.create_transfer, name="create"),
    path("transfers/<uuid:public_id>/", views.TransferDetailView.as_view(), name="detail"),
]
