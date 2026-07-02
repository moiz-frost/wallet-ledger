from django.urls import path

from apps.accounts import views

app_name = "accounts"

urlpatterns = [
    path("accounts/", views.create_account, name="create"),
    path("accounts/<uuid:account_id>/balance/", views.account_balance, name="balance"),
    path("accounts/<uuid:account_id>/ledger/", views.account_ledger, name="ledger"),
]
