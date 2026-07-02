import uuid

from django.db import models


class Transfer(models.Model):
    """A transfer job/saga record (thin). The UUIDv7 public_id doubles as the ledger reference."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"

    class Kind(models.TextChoices):
        TRANSFER = "TRANSFER", "Transfer"

    id = models.BigAutoField(primary_key=True)  # internal incremental PK
    public_id = models.UUIDField(default=uuid.uuid7, editable=False, unique=True)  # client-facing id + ledger reference
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.TRANSFER)
    sender = models.ForeignKey(
        "accounts.Account", on_delete=models.PROTECT, related_name="transfers_sent",
        db_constraint=False,  # app-level FK check -> shard-friendly
    )
    receiver = models.ForeignKey(
        "accounts.Account", on_delete=models.PROTECT, related_name="transfers_received",
        db_constraint=False,
    )
    amount_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    failure_reason = models.CharField(max_length=255, blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)  # worker processing attempts (redelivery/retry count)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "transfers"
        indexes = [models.Index(fields=["status"], name="transfer_status")]

    def __str__(self):
        return f"transfer {self.public_id} {self.amount_minor} {self.currency} [{self.status}]"
