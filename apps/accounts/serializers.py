from rest_framework import serializers

from apps.common.api_helpers import normalize_currency


class AccountCreateSerializer(serializers.Serializer):
    account_id = serializers.CharField(max_length=64)
    currency = serializers.CharField(min_length=3, max_length=3)

    def validate_currency(self, value):
        return normalize_currency(value)
