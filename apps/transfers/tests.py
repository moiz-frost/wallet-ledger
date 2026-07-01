import pytest
from django.db import IntegrityError, transaction

from apps.accounts.factories import AccountFactory
from apps.accounts.models import Account
from apps.common.exceptions import RuleViolationError
from apps.transfers.factories import TransferFactory
from apps.transfers.models import Transfer
from apps.transfers.validators import (
    check_accounts_active,
    check_currencies_match,
    check_distinct_accounts,
)


# --- model: structure + defaults ------------------------------------------------

@pytest.mark.django_db
def test_create_transfer_defaults():
    t = TransferFactory()
    assert t.status == Transfer.Status.PENDING
    assert t.kind == Transfer.Kind.TRANSFER
    assert t.id.version == 7  # UUIDv7


# --- DB uniques -----------------------------------------------------------------

@pytest.mark.django_db
def test_idempotency_unique_per_sender():
    sender = AccountFactory()
    TransferFactory(sender=sender, idempotency_key="k1")
    with pytest.raises(IntegrityError), transaction.atomic():
        TransferFactory(sender=sender, idempotency_key="k1")


@pytest.mark.django_db
def test_same_idempotency_key_different_sender_ok():
    TransferFactory(idempotency_key="k1")  # distinct sender via SubFactory
    TransferFactory(idempotency_key="k1")  # distinct sender via SubFactory
    assert Transfer.objects.filter(idempotency_key="k1").count() == 2


@pytest.mark.django_db
def test_one_reversal_per_transfer():
    original = TransferFactory()
    TransferFactory(kind=Transfer.Kind.REVERSAL, reverses_transfer=original)
    with pytest.raises(IntegrityError), transaction.atomic():
        TransferFactory(kind=Transfer.Kind.REVERSAL, reverses_transfer=original)


# --- business-domain validators: pure, no DB -----------------------------------

def test_distinct_accounts():
    with pytest.raises(RuleViolationError):
        check_distinct_accounts("a", "a")
    check_distinct_accounts("a", "b")  # ok


def test_currencies_must_match():
    with pytest.raises(RuleViolationError):
        check_currencies_match("AED", "AED", "USD")  # receiver differs
    with pytest.raises(RuleViolationError):
        check_currencies_match("USD", "AED", "AED")  # amount currency differs from the accounts
    with pytest.raises(RuleViolationError):
        check_currencies_match("AED", "USD", "AED")  # sender differs
    check_currencies_match("AED", "AED", "AED")  # ok


def test_accounts_must_be_active():
    with pytest.raises(RuleViolationError):
        check_accounts_active(Account.Status.FROZEN, Account.Status.ACTIVE)
    with pytest.raises(RuleViolationError):
        check_accounts_active(Account.Status.ACTIVE, Account.Status.CLOSED)
    check_accounts_active(Account.Status.ACTIVE, Account.Status.ACTIVE)  # ok
