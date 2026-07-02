from rest_framework import serializers

from apps.common.api_helpers import normalize_currency
from apps.transfers.models import Transfer


class TransferCreateSerializer(serializers.Serializer):
    sender_account_id = serializers.UUIDField()  # public account id
    receiver_account_id = serializers.UUIDField()
    amount_minor = serializers.IntegerField(min_value=1)  # positive integer minor units
    currency = serializers.CharField(min_length=3, max_length=3)

    def validate_currency(self, value):
        return normalize_currency(value)


class TransferSerializer(serializers.ModelSerializer):
    transfer_id = serializers.UUIDField(source="public_id", read_only=True)

    class Meta:
        model = Transfer
        fields = [
            "transfer_id", "status", "kind", "amount_minor", "currency", "failure_reason",
            "created_at", "updated_at", "completed_at",
        ]
