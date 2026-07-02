"""Ledger reconciliation - verify the money invariants; never mutates."""

from django.db.models import F, Q, Sum
from django.db.models.functions import Coalesce

from apps.accounts.models import Account
from apps.ledger.models import LedgerEntry

D = LedgerEntry.Direction


def reconcile():
    """Return a list of invariant violations (empty = healthy)."""
    violations = []

    # 1. Per account: every entry's balance_after is the running signed sum; USER never goes negative.
    # O(total entries) in Python - fine at this scale; at production volume this becomes a windowed
    # SQL SUM() OVER (PARTITION BY account ORDER BY id) comparison, or a per-partition incremental check.
    for account in Account.objects.all():
        running = 0
        for entry in LedgerEntry.objects.filter(account=account).order_by("id"):
            running += entry.amount_minor if entry.direction == D.CREDIT else -entry.amount_minor
            if entry.balance_after != running:
                violations.append(
                    f"account {account.account_id}: entry {entry.id} balance_after="
                    f"{entry.balance_after} != running {running}"
                )
        if account.account_type == Account.Type.USER and running < 0:
            violations.append(f"account {account.account_id}: USER balance is negative ({running})")

    # 2. Per transaction_id: credits must equal debits (each movement is balanced).
    unbalanced = (
        LedgerEntry.objects.values("transaction_id")
        .annotate(
            credits=Coalesce(Sum("amount_minor", filter=Q(direction=D.CREDIT)), 0),
            debits=Coalesce(Sum("amount_minor", filter=Q(direction=D.DEBIT)), 0),
        )
        .exclude(credits=F("debits"))
    )
    for row in unbalanced:
        violations.append(
            f"transaction {row['transaction_id']}: not zero-sum "
            f"(credits={row['credits']}, debits={row['debits']})"
        )

    # 3. System-wide, per currency: total credits == total debits (no money created or destroyed).
    #    Grouped by currency so a broken multi-currency book can't net to zero by coincidence.
    per_currency = (
        LedgerEntry.objects.values("currency")
        .annotate(
            credits=Coalesce(Sum("amount_minor", filter=Q(direction=D.CREDIT)), 0),
            debits=Coalesce(Sum("amount_minor", filter=Q(direction=D.DEBIT)), 0),
        )
        .exclude(credits=F("debits"))
    )
    for row in per_currency:
        violations.append(
            f"system-wide not zero-sum for {row['currency']} "
            f"(credits={row['credits']}, debits={row['debits']})"
        )

    return violations
