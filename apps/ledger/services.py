"""Double-entry posting service — the only writer of ledger_entries."""

import uuid

from django.db import transaction

from apps.accounts.models import Account
from apps.common.exceptions import InsufficientFundsError, RuleViolationError
from apps.ledger.models import LedgerEntry
from apps.ledger.validators import check_amount_positive


def _latest_balance(account):
    last = LedgerEntry.objects.filter(account=account).order_by("-id").first()
    return last.balance_after if last else 0


@transaction.atomic
def post_double_entry(*, reference, kind, debit_account, credit_account, amount_minor,
                      transaction_id=None, require_active=False):
    """Atomically append a balanced DEBIT+CREDIT pair and return them.

    Locks both accounts (ascending id) to serialize concurrent posters, then enforces
    no-overdraft for USER debits under that lock. SYSTEM accounts may go negative.
    Both accounts are assumed to share a currency (checked synchronously before enqueue).
    ``require_active=True`` (the transfer path) rejects a non-ACTIVE account under the lock —
    closing the freeze-after-pre-check race; admin ops (topup) leave it False.
    """
    check_amount_positive(amount_minor)
    if debit_account.id == credit_account.id:
        raise RuleViolationError("debit and credit accounts must differ.")

    # Lock each account in a consistent sorted order (all posters agree) to avoid deadlock.
    ids = sorted([debit_account.id, credit_account.id])
    locked = {aid: Account.objects.select_for_update().get(id=aid) for aid in ids}
    debit = locked[debit_account.id]
    credit = locked[credit_account.id]
    if require_active:
        for acct in (debit, credit):
            if acct.status != Account.Status.ACTIVE:
                raise RuleViolationError(f"account {acct.account_id} is not active.")

    debit_after = _latest_balance(debit) - amount_minor
    credit_after = _latest_balance(credit) + amount_minor
    if debit.account_type == Account.Type.USER and debit_after < 0:
        raise InsufficientFundsError(details={"shortfall_minor": -debit_after})

    txn = transaction_id or uuid.uuid4()
    common = {"transaction_id": txn, "reference": reference, "kind": kind, "currency": debit.currency}
    debit_entry = LedgerEntry.objects.create(
        account=debit, direction=LedgerEntry.Direction.DEBIT,
        amount_minor=amount_minor, balance_after=debit_after, **common,
    )
    credit_entry = LedgerEntry.objects.create(
        account=credit, direction=LedgerEntry.Direction.CREDIT,
        amount_minor=amount_minor, balance_after=credit_after, **common,
    )
    return debit_entry, credit_entry
