from django.urls import path

from apps.accounts import views

app_name = "accounts"

urlpatterns = [
    path("accounts/", views.create_account, name="create"),
    path("accounts/<uuid:account_id>/balance/", views.AccountBalanceView.as_view(), name="balance"),
    path("accounts/<uuid:account_id>/ledger/", views.AccountLedgerView.as_view(), name="ledger"),
]
