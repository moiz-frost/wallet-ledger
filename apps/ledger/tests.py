import pytest

from apps.common.exceptions import RuleViolationError
from apps.ledger.factories import LedgerEntryFactory
from apps.ledger.validators import check_amount_positive


# --- model: structure only (thin, no self-validation) --------------------------

@pytest.mark.django_db
def test_can_post_an_entry():
    entry = LedgerEntryFactory()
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
