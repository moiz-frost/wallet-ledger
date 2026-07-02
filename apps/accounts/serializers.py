from rest_framework import serializers

from apps.common.api_helpers import normalize_currency


class AccountCreateSerializer(serializers.Serializer):
    currency = serializers.CharField(min_length=3, max_length=3)  # account_id is server-generated

    def validate_currency(self, value):
        return normalize_currency(value)
