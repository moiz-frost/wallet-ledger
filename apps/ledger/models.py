import uuid

from django.db import models


class LedgerEntry(models.Model):
    """Immutable, append-only double-entry posting. Account balance is derived from these rows.

    The model is intentionally thin — structure only, no guards. Rows are never updated or
    deleted; corrections are new compensating entries (REVERSAL). Append-only is enforced by
    (a) service discipline — only the posting service inserts, nothing updates/deletes — and
    (b) in production, a restricted DB role (REVOKE UPDATE, DELETE). Value/balance rules
    (amount > 0 via apps/ledger/validators.py; no-overdraft in the posting service under the
    account row lock) live in app code, not on the model — see AGENTS.md §4 / DESIGN.md §8.
    """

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
    transaction_id = models.UUIDField(default=uuid.uuid4, editable=False)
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
        indexes = [
            models.Index(fields=["account", "-id"], name="ledger_account_latest"),
            models.Index(fields=["transaction_id"], name="ledger_txn"),
            models.Index(fields=["reference"], name="ledger_reference"),
        ]

    def __str__(self):
        return (
            f"{self.direction} {self.amount_minor} {self.currency} "
            f"acct={self.account_id} ({self.kind})"
        )
