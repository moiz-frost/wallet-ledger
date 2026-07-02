from rest_framework import serializers


class AccountCreateSerializer(serializers.Serializer):
    account_id = serializers.CharField(max_length=64)
    currency = serializers.CharField(min_length=3, max_length=3)
