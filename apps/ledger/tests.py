import pytest

from apps.accounts.factories import AccountFactory
from apps.common.exceptions import InsufficientFundsError, RuleViolationError
from apps.ledger.factories import LedgerEntryFactory
from apps.ledger.models import LedgerEntry
from apps.ledger.services import post_double_entry
from apps.ledger.validators import check_amount_positive


def _balance(account):
    last = LedgerEntry.objects.filter(account=account).order_by("-id").first()
    return last.balance_after if last else 0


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
        check_amount_positive(None)


def test_amount_must_be_integer():
    with pytest.raises(RuleViolationError):
        check_amount_positive(1.5)
    with pytest.raises(RuleViolationError):
        check_amount_positive(True)  # bool is not a valid amount


def test_positive_amount_passes():
    check_amount_positive(100)


# --- posting service -----------------------------------------------------------

@pytest.mark.django_db
def test_posts_balanced_double_entry():
    system = AccountFactory(system=True, account_id="clearing")
    sender = AccountFactory()
    receiver = AccountFactory()
    post_double_entry(reference="tp_1", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=sender, amount_minor=1000)
    debit, credit = post_double_entry(reference="txf_1", kind=LedgerEntry.Kind.TRANSFER,
                                      debit_account=sender, credit_account=receiver, amount_minor=300)
    # Both legs share the transaction, and each carries the correct direction + per-leg balance.
    assert debit.transaction_id == credit.transaction_id
    assert debit.direction == LedgerEntry.Direction.DEBIT
    assert credit.direction == LedgerEntry.Direction.CREDIT
    assert debit.account_id == sender.id
    assert credit.account_id == receiver.id
    assert debit.balance_after == 700
    assert credit.balance_after == 300
    assert _balance(sender) == 700
    assert _balance(receiver) == 300


@pytest.mark.django_db
def test_insufficient_funds_raises_before_any_write():
    # The guard fires before either leg is written — this checks the pre-write guard, not rollback.
    sender = AccountFactory()
    receiver = AccountFactory()
    with pytest.raises(InsufficientFundsError):
        post_double_entry(reference="txf_2", kind=LedgerEntry.Kind.TRANSFER,
                          debit_account=sender, credit_account=receiver, amount_minor=50)
    assert LedgerEntry.objects.count() == 0


@pytest.mark.django_db
def test_partial_double_entry_rolls_back(monkeypatch):
    # Force the credit leg to fail AFTER the debit leg is written; @transaction.atomic must undo both.
    system = AccountFactory(system=True, account_id="clearing")
    sender = AccountFactory()
    receiver = AccountFactory()
    post_double_entry(reference="tp_2", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=sender, amount_minor=1000)
    before = LedgerEntry.objects.count()

    real_create = LedgerEntry.objects.create
    calls = {"n": 0}

    def flaky_create(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:  # second create = the credit leg
            raise RuntimeError("boom on the credit leg")
        return real_create(*args, **kwargs)

    monkeypatch.setattr(LedgerEntry.objects, "create", flaky_create)
    with pytest.raises(RuntimeError):
        post_double_entry(reference="txf_x", kind=LedgerEntry.Kind.TRANSFER,
                          debit_account=sender, credit_account=receiver, amount_minor=300)
    assert LedgerEntry.objects.count() == before  # debit leg rolled back with the failed credit leg


@pytest.mark.django_db
def test_system_account_may_go_negative():
    system = AccountFactory(system=True, account_id="clearing")
    user = AccountFactory()
    post_double_entry(reference="tp_3", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=user, amount_minor=500)
    assert _balance(system) == -500


@pytest.mark.django_db
def test_zero_amount_rejected_by_service():
    sender = AccountFactory()
    receiver = AccountFactory()
    with pytest.raises(RuleViolationError):
        post_double_entry(reference="txf_4", kind=LedgerEntry.Kind.TRANSFER,
                          debit_account=sender, credit_account=receiver, amount_minor=0)


@pytest.mark.django_db
def test_same_account_rejected():
    account = AccountFactory()
    with pytest.raises(RuleViolationError):
        post_double_entry(reference="txf_5", kind=LedgerEntry.Kind.TRANSFER,
                          debit_account=account, credit_account=account, amount_minor=100)


# Note: append-only is enforced by service discipline (this is the only writer) + a restricted
# prod DB role (REVOKE UPDATE, DELETE). True concurrency (select_for_update under real races) is
# covered later with a transactional test. See AGENTS.md §4,§6 / DESIGN.md §8.
