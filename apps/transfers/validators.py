"""Transfer domain pre-checks - pure functions, raise RuleViolationError."""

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
