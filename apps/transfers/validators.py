"""Transfer business-domain validators — the synchronous pre-checks run before enqueue.

Pure functions taking primitives; they raise RuleViolationError (→ 422), never hit the database or
touch HTTP (the `Account.Status` import is an enum, not a query), so they unit-test without a DB. The
stateful pre-checks (fast balance check, no-overdraft) live in the transfer service under the account
row lock, not here. See AGENTS.md §5,§6 / DESIGN.md §8.
"""

from apps.accounts.models import Account
from apps.common.exceptions import RuleViolationError


def check_distinct_accounts(sender_id, receiver_id):
    if sender_id == receiver_id:
        raise RuleViolationError("sender and receiver must be different accounts.")


def check_currencies_match(amount_currency, sender_currency, receiver_currency):
    if not (amount_currency == sender_currency == receiver_currency):
        raise RuleViolationError("transfer, sender, and receiver currencies must all match.")


def check_accounts_active(sender_status, receiver_status):
    if sender_status != Account.Status.ACTIVE:
        raise RuleViolationError("sender account is not active.")
    if receiver_status != Account.Status.ACTIVE:
        raise RuleViolationError("receiver account is not active.")
