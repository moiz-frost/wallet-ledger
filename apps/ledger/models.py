import uuid

from django.db import models


class LedgerEntry(models.Model):
    """Immutable, append-only double-entry posting; balance is derived from these rows."""

    class Direction(models.TextChoices):
        DEBIT = "DEBIT", "Debit"
        CREDIT = "CREDIT", "Credit"

    class Kind(models.TextChoices):
        TRANSFER = "TRANSFER", "Transfer"
        TOPUP = "TOPUP", "Topup"
        REVERSAL = "REVERSAL", "Reversal"
        ADJUSTMENT = "ADJUSTMENT", "Adjustment"

    id = models.BigAutoField(primary_key=True)
    # Groups the legs of ONE movement; the posting service assigns one shared value per movement.
    transaction_id = models.UUIDField(default=uuid.uuid7, editable=False)
    reference = models.CharField(max_length=64)  # business id (e.g. the transfer_id)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    account = models.ForeignKey(
        "accounts.Account",
        on_delete=models.PROTECT,
        related_name="entries",
        db_constraint=False,  # referential integrity enforced in the app, not the DB
    )
    direction = models.CharField(max_length=6, choices=Direction.choices)
    amount_minor = models.BigIntegerField()  # magnitude, > 0 (validated by ledger validators)
    balance_after = models.BigIntegerField()  # running balance for this account (minor units)
    currency = models.CharField(max_length=3)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ledger_entries"
        constraints = [
            # Ledger-level idempotency: one DEBIT + one CREDIT per reference (exactly-once posting).
            models.UniqueConstraint(
                fields=["reference", "direction"], name="uq_ledger_reference_direction"
            ),
            # Financial integrity guaranteed at the DB, not just the validators: amount is a magnitude.
            models.CheckConstraint(
                condition=models.Q(amount_minor__gt=0), name="ck_ledger_amount_positive"
            ),
        ]
        indexes = [
            models.Index(fields=["account", "-id"], name="ledger_account_latest"),
            models.Index(fields=["transaction_id"], name="ledger_txn"),
        ]

    def __str__(self):
        return (
            f"{self.direction} {self.amount_minor} {self.currency} "
            f"acct={self.account_id} ({self.kind})"
        )

    @classmethod
    def balance_for(cls, account_id):
        """Derived balance: balance_after of the account's latest entry (0 if none)."""
        last = cls.objects.filter(account_id=account_id).order_by("-id").first()
        return last.balance_after if last else 0
