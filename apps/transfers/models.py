import uuid

from django.db import models


class Transfer(models.Model):
    """A transfer job/saga record (thin). UUIDv7 id doubles as the ledger reference."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"

    class Kind(models.TextChoices):
        TRANSFER = "TRANSFER", "Transfer"
        REVERSAL = "REVERSAL", "Reversal"

    id = models.UUIDField(primary_key=True, default=uuid.uuid7, editable=False)
    idempotency_key = models.CharField(max_length=255)
    sender = models.ForeignKey(
        "accounts.Account", on_delete=models.PROTECT, related_name="transfers_sent",
        db_constraint=False,
    )
    receiver = models.ForeignKey(
        "accounts.Account", on_delete=models.PROTECT, related_name="transfers_received",
        db_constraint=False,
    )
    amount_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.TRANSFER)
    failure_reason = models.CharField(max_length=255, blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    ledger_transaction_id = models.UUIDField(null=True, blank=True)  # set once posted to the ledger
    reverses_transfer = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="reversal",
        db_constraint=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    processing_started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "transfers"
        constraints = [
            models.UniqueConstraint(
                fields=["sender", "idempotency_key"], name="uq_transfer_idempotency"
            ),
            models.UniqueConstraint(
                fields=["reverses_transfer"], name="uq_one_reversal_per_transfer"
            ),
        ]
        indexes = [models.Index(fields=["status"], name="transfer_status")]

    def __str__(self):
        return f"{self.kind} {self.amount_minor} {self.currency} [{self.status}]"
