"""Shared API-layer helpers reused across app views/serializers."""

from rest_framework import serializers
from rest_framework.exceptions import NotFound

from apps.accounts.models import Account

ALLOWED_CURRENCIES = {"AED", "USD", "EUR", "GBP", "SAR"}


def account_or_404(account_id):
    account = Account.objects.filter(account_id=account_id).first()
    if account is None:
        raise NotFound(f"Account {account_id} not found.")
    return account


def normalize_currency(value):
    """Uppercase + allowlist a client-supplied currency (serializer-level validation)."""
    code = (value or "").upper()
    if code not in ALLOWED_CURRENCIES:
        raise serializers.ValidationError(f"Unsupported currency '{value}'.")
    return code
