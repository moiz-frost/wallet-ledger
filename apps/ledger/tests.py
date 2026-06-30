import uuid

import pytest
from django.contrib.auth import get_user_model

from apps.accounts.models import Account
from apps.common.exceptions import RuleViolationError
from apps.ledger.models import LedgerEntry
from apps.ledger.validators import check_amount_positive

User = get_user_model()


@pytest.fixture
def user_account(db):
    user = User.objects.create_user("alice", password="x")
    return Account.objects.create(account_id="acc_alice", owner=user, currency="AED")


def _entry(account, **overrides):
    fields = {
        "transaction_id": uuid.uuid4(),
        "reference": "txf_1",
        "kind": LedgerEntry.Kind.TRANSFER,
        "account": account,
        "direction": LedgerEntry.Direction.CREDIT,
        "amount_minor": 100,
        "balance_after": 100,
        "currency": "AED",
    }
    fields.update(overrides)
    return LedgerEntry.objects.create(**fields)


# --- model: structure only (thin, no self-validation) --------------------------

@pytest.mark.django_db
def test_can_post_an_entry(user_account):
    entry = _entry(user_account)
    assert entry.pk is not None
    assert entry.balance_after == 100


# --- validators: pure, no DB ---------------------------------------------------

def test_amount_must_be_positive():
    with pytest.raises(RuleViolationError):
        check_amount_positive(0)
    with pytest.raises(RuleViolationError):
        check_amount_positive(-5)
    with pytest.raises(RuleViolationError):
        check_amount_positive(None)  # explicit reject branch: guards against None <= 0 TypeError


def test_positive_amount_passes():
    check_amount_positive(100)  # should not raise


# Note: the model is thin — it does NOT guard amount > 0 or append-only. amount > 0 lives in
# apps/ledger/validators.py; no-overdraft (USER) and currency match live in the posting service
# under the row lock; append-only is enforced by the posting service (insert-only) and, in
# production, a restricted DB role (REVOKE UPDATE, DELETE). See AGENTS.md §4,§6 / DESIGN.md §8.
