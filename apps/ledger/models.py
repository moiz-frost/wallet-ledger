from django.db import models


class LedgerEntry(models.Model):
    """Immutable, append-only double-entry posting; balance is derived from these rows."""

    class Direction(models.TextChoices):
        DEBIT = "DEBIT", "Debit"
        CREDIT = "CREDIT", "Credit"

    class Kind(models.TextChoices):
        TRANSFER = "TRANSFER", "Transfer"
        TOPUP = "TOPUP", "Topup"
        ADJUSTMENT = "ADJUSTMENT", "Adjustment"

    id = models.BigAutoField(primary_key=True)
    transfer = models.ForeignKey(
        "transfers.Transfer",
        null=True, blank=True,  # null for funding / adjustments that aren't a transfer
        on_delete=models.PROTECT,
        related_name="ledger_entries",
        db_constraint=False,  # app-level FK check -> shard-friendly
    )
    reference = models.CharField(max_length=64)  # movement dedup key (= transfer.public_id, or a funding id)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    account = models.ForeignKey(
        "accounts.Account",
        on_delete=models.PROTECT,
        related_name="entries",
        db_constraint=False,  # app-level FK check -> shard-friendly
    )
    direction = models.CharField(max_length=6, choices=Direction.choices)
    amount_minor = models.BigIntegerField()  # magnitude, > 0 (validated by ledger validators)
    balance_after = models.BigIntegerField()  # running balance for this account (minor units)
    currency = models.CharField(max_length=3)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ledger_entries"
        constraints = [
            # One DEBIT + one CREDIT per reference: exactly-once posting, atomic with the insert.
            models.UniqueConstraint(
                fields=["reference", "direction"], name="uq_ledger_reference_direction"
            ),
            # Amount is a positive magnitude, guaranteed at the DB, not just the validators.
            models.CheckConstraint(
                condition=models.Q(amount_minor__gt=0), name="ck_ledger_amount_positive"
            ),
        ]
        indexes = [
            models.Index(fields=["account", "-id"], name="ledger_account_latest"),
            models.Index(fields=["reference"], name="ledger_reference"),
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
