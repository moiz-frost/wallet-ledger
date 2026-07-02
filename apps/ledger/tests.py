import threading

import pytest
from django.db import IntegrityError, connection, transaction

from apps.accounts.factories import AccountFactory
from apps.accounts.models import Account
from apps.common.exceptions import InsufficientFundsError, RuleViolationError
from apps.ledger.factories import LedgerEntryFactory
from apps.ledger.models import LedgerEntry, ReconciliationRun
from apps.ledger.reconciliation import reconcile
from apps.ledger.services import post_double_entry
from apps.ledger.tasks import reconcile_task
from apps.ledger.validators import check_amount_positive


def _balance(account):
    last = LedgerEntry.objects.filter(account=account).order_by("-id").first()
    return last.balance_after if last else 0


def _topup(account, amount):
    system = AccountFactory(system=True)
    post_double_entry(reference=f"tp-{account.account_id}", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=account, amount_minor=amount)


# --- model: structure only (thin, no self-validation) --------------------------

@pytest.mark.django_db
def test_can_post_an_entry():
    entry = LedgerEntryFactory()
    assert entry.pk is not None
    # Round-trips as persisted (not a re-assert of the factory default).
    assert LedgerEntry.objects.get(pk=entry.pk).reference == entry.reference


@pytest.mark.django_db
def test_duplicate_reference_direction_rejected():
    # Ledger-level idempotency: a second entry with the same (reference, direction) is refused.
    account = AccountFactory()
    LedgerEntryFactory(account=account, reference="dup", direction=LedgerEntry.Direction.DEBIT)
    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntryFactory(account=account, reference="dup", direction=LedgerEntry.Direction.DEBIT)


@pytest.mark.django_db
def test_ledger_amount_must_be_positive_at_db():
    # DB CHECK guards financial integrity even against an out-of-band writer.
    account = AccountFactory()
    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntryFactory(account=account, reference="zero", amount_minor=0)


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
    system = AccountFactory(system=True)
    sender = AccountFactory()
    receiver = AccountFactory()
    post_double_entry(reference="tp_1", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=sender, amount_minor=1000)
    debit, credit = post_double_entry(reference="txf_1", kind=LedgerEntry.Kind.TRANSFER,
                                      debit_account=sender, credit_account=receiver, amount_minor=300)
    assert debit.reference == credit.reference  # both entries share the movement reference
    assert debit.direction == LedgerEntry.Direction.DEBIT
    assert credit.direction == LedgerEntry.Direction.CREDIT
    assert debit.account_id == sender.id
    assert credit.account_id == receiver.id
    assert debit.balance_after == 700
    assert credit.balance_after == 300
    assert _balance(sender) == 700
    assert _balance(receiver) == 300


# --- no-overdraft boundaries ---------------------------------------------------

@pytest.mark.django_db
def test_debit_to_exact_zero_succeeds():
    sender = AccountFactory()
    receiver = AccountFactory()
    _topup(sender, 1000)
    post_double_entry(reference="txf", kind=LedgerEntry.Kind.TRANSFER,
                      debit_account=sender, credit_account=receiver, amount_minor=1000)
    assert _balance(sender) == 0  # draining to exactly zero is allowed


@pytest.mark.django_db
def test_debit_over_balance_by_one_raises_with_shortfall():
    sender = AccountFactory()
    receiver = AccountFactory()
    _topup(sender, 1000)
    with pytest.raises(InsufficientFundsError) as exc:
        post_double_entry(reference="txf", kind=LedgerEntry.Kind.TRANSFER,
                          debit_account=sender, credit_account=receiver, amount_minor=1001)
    assert exc.value.details["shortfall_minor"] == 1


@pytest.mark.django_db
def test_insufficient_funds_raises_before_any_write():
    # The guard fires before either entry is written - this checks the pre-write guard, not rollback.
    sender = AccountFactory()
    receiver = AccountFactory()
    with pytest.raises(InsufficientFundsError):
        post_double_entry(reference="txf_2", kind=LedgerEntry.Kind.TRANSFER,
                          debit_account=sender, credit_account=receiver, amount_minor=50)
    assert LedgerEntry.objects.count() == 0


@pytest.mark.django_db
def test_partial_double_entry_rolls_back(monkeypatch):
    # Force the credit entry to fail AFTER the debit entry is written; @transaction.atomic must undo both.
    sender = AccountFactory()
    receiver = AccountFactory()
    _topup(sender, 1000)
    before = LedgerEntry.objects.count()

    real_create = LedgerEntry.objects.create
    calls = {"n": 0}

    def flaky_create(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:  # second create = the credit entry
            raise RuntimeError("boom on the credit entry")
        return real_create(*args, **kwargs)

    monkeypatch.setattr(LedgerEntry.objects, "create", flaky_create)
    with pytest.raises(RuntimeError):
        post_double_entry(reference="txf_x", kind=LedgerEntry.Kind.TRANSFER,
                          debit_account=sender, credit_account=receiver, amount_minor=300)
    assert LedgerEntry.objects.count() == before  # debit entry rolled back with the failed credit entry


@pytest.mark.django_db
def test_system_account_may_go_negative():
    system = AccountFactory(system=True)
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


@pytest.mark.django_db
def test_require_active_rejects_non_active_account():
    system = AccountFactory(system=True)
    frozen = AccountFactory(status=Account.Status.FROZEN)
    # Admin topup (require_active=False) into a frozen account is allowed.
    post_double_entry(reference="tp", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=frozen, amount_minor=100)
    assert _balance(frozen) == 100
    # A transfer entry (require_active=True) touching a non-ACTIVE account is rejected under the lock.
    receiver = AccountFactory()
    with pytest.raises(RuleViolationError):
        post_double_entry(reference="txf", kind=LedgerEntry.Kind.TRANSFER,
                          debit_account=frozen, credit_account=receiver, amount_minor=50,
                          require_active=True)


# --- concurrency: the select_for_update lock must prevent double-spend ----------

@pytest.mark.django_db(transaction=True)
def test_concurrent_debits_cannot_double_spend():
    """Two concurrent debits of the full balance: exactly one succeeds, balance never goes negative."""
    system = AccountFactory(system=True)
    sender = AccountFactory()
    r1 = AccountFactory()
    r2 = AccountFactory()
    post_double_entry(reference="tp", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=sender, amount_minor=100)

    results = []
    start = threading.Barrier(2)

    def worker(receiver, ref):
        start.wait()  # release both threads together to maximise contention
        try:
            post_double_entry(reference=ref, kind=LedgerEntry.Kind.TRANSFER,
                              debit_account=sender, credit_account=receiver, amount_minor=100)
            results.append("ok")
        except InsufficientFundsError:
            results.append("insufficient")
        finally:
            connection.close()  # each thread has its own connection

    threads = [
        threading.Thread(target=worker, args=(r1, "a")),
        threading.Thread(target=worker, args=(r2, "b")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == ["insufficient", "ok"]  # exactly one won the lock
    assert _balance(sender) == 0  # no double-spend, never negative


# --- reconciliation ------------------------------------------------------------

@pytest.mark.django_db
def test_reconcile_healthy_ledger():
    system = AccountFactory(system=True)
    a = AccountFactory()
    b = AccountFactory()
    post_double_entry(reference="tp", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=a, amount_minor=1000)
    post_double_entry(reference="txf", kind=LedgerEntry.Kind.TRANSFER,
                      debit_account=a, credit_account=b, amount_minor=300)
    assert reconcile() == []


@pytest.mark.django_db
def test_reconcile_detects_bad_balance_after():
    a = AccountFactory()
    LedgerEntryFactory(account=a, reference="c1", direction=LedgerEntry.Direction.CREDIT,
                       amount_minor=100, balance_after=100)
    LedgerEntryFactory(account=a, reference="c2", direction=LedgerEntry.Direction.CREDIT,
                       amount_minor=100, balance_after=999)  # should be 200
    assert any("balance_after" in v for v in reconcile())


@pytest.mark.django_db
def test_reconcile_detects_unbalanced_transaction():
    system = AccountFactory(system=True)  # SYSTEM isolates the zero-sum check
    b = AccountFactory()
    LedgerEntryFactory(account=system, reference="u", direction=LedgerEntry.Direction.DEBIT,
                       amount_minor=100, balance_after=-100)
    LedgerEntryFactory(account=b, reference="u", direction=LedgerEntry.Direction.CREDIT,
                       amount_minor=50, balance_after=50)  # same reference, 100 != 50
    assert any("zero-sum" in v for v in reconcile())


@pytest.mark.django_db
def test_reconcile_detects_negative_user_balance():
    a = AccountFactory()  # USER
    b = AccountFactory()
    LedgerEntryFactory(account=a, reference="n", direction=LedgerEntry.Direction.DEBIT,
                       amount_minor=100, balance_after=-100)
    LedgerEntryFactory(account=b, reference="n", direction=LedgerEntry.Direction.CREDIT,
                       amount_minor=100, balance_after=100)
    assert any("negative" in v for v in reconcile())


# --- reconciliation reporting: durable ReconciliationRun audit trail ------------

@pytest.mark.django_db
def test_reconcile_task_records_healthy_run():
    n = reconcile_task()  # empty ledger is trivially consistent
    assert n == 0
    run = ReconciliationRun.objects.latest("id")
    assert run.ok is True and run.violation_count == 0 and run.violations == []


@pytest.mark.django_db
def test_reconcile_task_records_violations():
    a = AccountFactory()
    LedgerEntryFactory(account=a, reference="c1", direction=LedgerEntry.Direction.CREDIT,
                       amount_minor=100, balance_after=100)
    LedgerEntryFactory(account=a, reference="c2", direction=LedgerEntry.Direction.CREDIT,
                       amount_minor=100, balance_after=999)  # corrupt balance_after
    n = reconcile_task()
    assert n >= 1
    run = ReconciliationRun.objects.latest("id")
    assert run.ok is False and run.violation_count == n and len(run.violations) == n
    assert any("balance_after" in v for v in run.violations)  # the details are captured, not just a count


# Note: append-only is enforced by service discipline (this is the only writer) + a restricted
# prod DB role (REVOKE UPDATE, DELETE). See AGENTS.md §4,§6 / DESIGN.md §8.
