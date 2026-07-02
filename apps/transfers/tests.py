import random
import threading
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.factories import AccountFactory
from apps.accounts.models import Account
from apps.common.exceptions import InsufficientFundsError, RuleViolationError
from apps.events.models import OutboxEvent
from apps.events.tasks import relay_outbox
from apps.ledger.models import LedgerEntry
from apps.ledger.reconciliation import reconcile
from apps.ledger.services import post_double_entry
from apps.transfers.factories import TransferFactory
from apps.transfers.models import Transfer
from apps.transfers.services import initiate_transfer, process_transfer
from apps.transfers.tasks import sweep_stuck_transfers
from apps.transfers.validators import (
    check_accounts_active,
    check_currencies_match,
    check_distinct_accounts,
)


def _balance(account):
    last = LedgerEntry.objects.filter(account=account).order_by("-id").first()
    return last.balance_after if last else 0


def _fund(account, amount):
    system = AccountFactory(system=True)
    post_double_entry(reference=f"tp-{account.account_id}", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=account, amount_minor=amount)


# --- model: structure + defaults ------------------------------------------------

@pytest.mark.django_db
def test_create_transfer_defaults():
    t = TransferFactory()
    assert t.status == Transfer.Status.PENDING
    assert t.kind == Transfer.Kind.TRANSFER
    assert t.public_id.version == 7  # UUIDv7 public identifier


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


# --- transfer service: initiate ------------------------------------------------

@pytest.mark.django_db
def test_initiate_creates_pending_and_outbox():
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    transfer, created = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                                          currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    assert created is True
    assert transfer.status == Transfer.Status.PENDING
    assert OutboxEvent.objects.filter(event_type="TransferRequested",
                                      aggregate_id=str(transfer.public_id)).count() == 1


@pytest.mark.django_db
def test_initiate_duplicate_key_replays():
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    t1, c1 = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                               currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    t2, c2 = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                               currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    assert c1 is True and c2 is False and t1.id == t2.id
    assert Transfer.objects.count() == 1
    assert OutboxEvent.objects.filter(event_type="TransferRequested").count() == 1


@pytest.mark.django_db
def test_initiate_replay_after_account_frozen_still_replays():
    # Redis-first: a duplicate of an accepted transfer replays the original (200/created=False) even if
    # the sender was frozen after acceptance. The account-state check runs only on the first delivery.
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    t1, c1 = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                               currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    assert c1 is True
    sender.status = Account.Status.FROZEN
    sender.save(update_fields=["status", "updated_at"])
    t2, c2 = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                               currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    assert c2 is False and t2.id == t1.id  # replay, not a rule_violation
    assert Transfer.objects.count() == 1


@pytest.mark.django_db
def test_initiate_insufficient_balance_fails_fast():
    sender, receiver = AccountFactory(), AccountFactory()  # sender balance 0
    with pytest.raises(InsufficientFundsError):
        initiate_transfer(sender=sender, receiver=receiver, amount_minor=100,
                          currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    assert Transfer.objects.count() == 0


# --- transfer service: process -------------------------------------------------

@pytest.mark.django_db
def test_process_completes_and_moves_balance():
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    transfer, _ = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                                    currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    process_transfer(transfer.public_id)
    transfer.refresh_from_db()
    assert transfer.status == Transfer.Status.COMPLETED
    assert LedgerEntry.objects.filter(transfer=transfer).count() == 2  # debit + credit linked back
    assert _balance(sender) == 700 and _balance(receiver) == 300
    assert OutboxEvent.objects.filter(event_type="TransferCompleted",
                                      aggregate_id=str(transfer.public_id)).count() == 1


@pytest.mark.django_db
def test_process_idempotent_on_redelivery():
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    transfer, _ = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                                    currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    process_transfer(transfer.public_id)
    process_transfer(transfer.public_id)  # redelivery → no double-post
    assert _balance(sender) == 700
    assert LedgerEntry.objects.filter(reference=str(transfer.public_id)).count() == 2  # one debit + one credit
    assert OutboxEvent.objects.filter(event_type="TransferCompleted").count() == 1


@pytest.mark.django_db
def test_process_unknown_public_id_is_dropped_not_retried():
    # A task for a public_id with no Transfer row is logged and dropped (returns), never raising - so the
    # task doesn't retry into a silent no-op. Guards the "never silently dropped" property.
    assert process_transfer(str(uuid.uuid4())) is None
    assert Transfer.objects.count() == 0


@pytest.mark.django_db
def test_process_marks_failed_when_funds_gone():
    # A PENDING transfer the worker can't satisfy (factory bypasses initiate's fast check).
    sender, receiver = AccountFactory(), AccountFactory()  # sender balance 0
    transfer = TransferFactory(sender=sender, receiver=receiver, amount_minor=500, currency="AED")
    process_transfer(transfer.public_id)
    transfer.refresh_from_db()
    assert transfer.status == Transfer.Status.FAILED
    assert transfer.failure_reason == "insufficient_funds"
    assert LedgerEntry.objects.filter(transfer=transfer).count() == 0  # nothing posted
    assert OutboxEvent.objects.filter(event_type="TransferFailed",
                                      aggregate_id=str(transfer.public_id)).count() == 1


@pytest.mark.django_db
def test_process_fails_on_account_frozen_after_accept():
    # Freeze the receiver after the transfer is created → the in-lock require_active check fails it.
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    transfer = TransferFactory(sender=sender, receiver=receiver, amount_minor=100, currency="AED")
    receiver.status = Account.Status.FROZEN
    receiver.save(update_fields=["status", "updated_at"])
    process_transfer(transfer.public_id)
    transfer.refresh_from_db()
    assert transfer.status == Transfer.Status.FAILED
    assert transfer.failure_reason == "rule_violation"
    assert LedgerEntry.objects.filter(transfer=transfer).count() == 0  # nothing posted


# --- sweeper -------------------------------------------------------------------

@pytest.mark.django_db
def test_sweeper_reenqueues_stuck_processing():
    t = TransferFactory(status=Transfer.Status.PROCESSING)
    # updated_at is auto_now → age it via a raw update to look stuck.
    Transfer.objects.filter(id=t.id).update(updated_at=timezone.now() - timedelta(seconds=600))
    with patch("apps.transfers.tasks.process_transfer_task.delay") as delay:
        n = sweep_stuck_transfers()
    delay.assert_called_once_with(str(t.public_id))
    assert n == 1


@pytest.mark.django_db
def test_sweeper_ignores_recent_and_already_completed():
    TransferFactory(status=Transfer.Status.PROCESSING)  # recent → skip
    done = TransferFactory(status=Transfer.Status.PROCESSING)
    Transfer.objects.filter(id=done.id).update(
        status=Transfer.Status.COMPLETED, updated_at=timezone.now() - timedelta(seconds=600),
    )  # old but no longer PENDING/PROCESSING → skip
    with patch("apps.transfers.tasks.process_transfer_task.delay") as delay:
        n = sweep_stuck_transfers()
    delay.assert_not_called()
    assert n == 0


# --- end-to-end: initiate → relay → worker (eager) -----------------------------

@pytest.fixture
def celery_eager():
    from config import celery_app
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = True
    yield
    celery_app.conf.task_always_eager = False
    celery_app.conf.task_eager_propagates = False


@pytest.mark.django_db
def test_end_to_end_initiate_relay_process(celery_eager):
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    transfer, _ = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                                    currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    relay_outbox()  # enqueues process_transfer_task, which runs eagerly
    transfer.refresh_from_db()
    assert transfer.status == Transfer.Status.COMPLETED
    assert _balance(sender) == 700 and _balance(receiver) == 300


# --- API: POST /transfers, GET /transfers/{id} ---------------------------------

@pytest.fixture
def api_user():
    return get_user_model().objects.create(username="apitester")


@pytest.fixture
def api_client(api_user):
    client = APIClient()
    client.force_authenticate(user=api_user)
    return client


def _post_body(sender, receiver, amount=300):
    return {"sender_account_id": str(sender.account_id), "receiver_account_id": str(receiver.account_id),
            "amount_minor": amount, "currency": "AED"}


@pytest.mark.django_db
def test_api_post_transfer_returns_202(api_client, api_user):
    sender, receiver = AccountFactory(owner=api_user), AccountFactory()
    _fund(sender, 1000)
    resp = api_client.post("/api/v1/transfers/", _post_body(sender, receiver),
                           format="json", HTTP_IDEMPOTENCY_KEY="k1")
    assert resp.status_code == 202
    assert resp.json()["data"]["status"] == "PENDING"


@pytest.mark.django_db
def test_api_idempotency_key_conflict_on_different_body(api_client, api_user):
    sender, receiver = AccountFactory(owner=api_user), AccountFactory()
    _fund(sender, 10000)
    r1 = api_client.post("/api/v1/transfers/", _post_body(sender, receiver, amount=100),
                         format="json", HTTP_IDEMPOTENCY_KEY="dup")
    assert r1.status_code == 202
    # same key, different amount → conflict, not a silent replay
    r2 = api_client.post("/api/v1/transfers/", _post_body(sender, receiver, amount=500),
                         format="json", HTTP_IDEMPOTENCY_KEY="dup")
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "idempotency_key_conflict"
    # same key, same body → 200 replay of the original
    r3 = api_client.post("/api/v1/transfers/", _post_body(sender, receiver, amount=100),
                         format="json", HTTP_IDEMPOTENCY_KEY="dup")
    assert r3.status_code == 200
    assert r3.json()["data"]["transfer_id"] == r1.json()["data"]["transfer_id"]


@pytest.mark.django_db
def test_api_post_transfer_missing_idempotency_key_400(api_client, api_user):
    sender, receiver = AccountFactory(owner=api_user), AccountFactory()
    _fund(sender, 1000)
    resp = api_client.post("/api/v1/transfers/", _post_body(sender, receiver), format="json")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_request"


@pytest.mark.django_db
def test_api_post_transfer_duplicate_key_replays_200(api_client, api_user):
    sender, receiver = AccountFactory(owner=api_user), AccountFactory()
    _fund(sender, 1000)
    body = _post_body(sender, receiver)
    r1 = api_client.post("/api/v1/transfers/", body, format="json", HTTP_IDEMPOTENCY_KEY="k1")
    r2 = api_client.post("/api/v1/transfers/", body, format="json", HTTP_IDEMPOTENCY_KEY="k1")
    assert r1.status_code == 202 and r2.status_code == 200
    assert r1.json()["data"]["transfer_id"] == r2.json()["data"]["transfer_id"]
    assert Transfer.objects.count() == 1


@pytest.mark.django_db
def test_api_post_transfer_insufficient_422(api_client, api_user):
    sender, receiver = AccountFactory(owner=api_user), AccountFactory()  # sender balance 0
    resp = api_client.post("/api/v1/transfers/", _post_body(sender, receiver, amount=100),
                           format="json", HTTP_IDEMPOTENCY_KEY="k1")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "insufficient_funds"


@pytest.mark.django_db
def test_api_cannot_transfer_from_unowned_account(api_client):
    sender, receiver = AccountFactory(), AccountFactory()  # sender owned by someone else
    _fund(sender, 1000)
    resp = api_client.post("/api/v1/transfers/", _post_body(sender, receiver),
                           format="json", HTTP_IDEMPOTENCY_KEY="k1")
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "forbidden"


@pytest.mark.django_db
def test_api_get_transfer_detail(api_client, api_user):
    sender, receiver = AccountFactory(owner=api_user), AccountFactory()
    _fund(sender, 1000)
    transfer, _ = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                                    currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    resp = api_client.get(f"/api/v1/transfers/{transfer.public_id}/")
    assert resp.status_code == 200
    assert resp.json()["data"]["transfer_id"] == str(transfer.public_id)


@pytest.mark.django_db
def test_api_requires_authentication():
    resp = APIClient().post("/api/v1/transfers/", {}, format="json", HTTP_IDEMPOTENCY_KEY="k1")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"


@pytest.mark.django_db
def test_api_transfers_rate_limited(api_client, api_user, monkeypatch):
    from apps.common.throttling import TransfersRateThrottle
    monkeypatch.setattr(TransfersRateThrottle, "rate", "1/min", raising=False)
    sender, receiver = AccountFactory(owner=api_user), AccountFactory()
    _fund(sender, 10000)
    r1 = api_client.post("/api/v1/transfers/", _post_body(sender, receiver, amount=100),
                         format="json", HTTP_IDEMPOTENCY_KEY="k1")
    r2 = api_client.post("/api/v1/transfers/", _post_body(sender, receiver, amount=100),
                         format="json", HTTP_IDEMPOTENCY_KEY="k2")
    assert r1.status_code == 202
    assert r2.status_code == 429
    assert r2.json()["error"]["code"] == "rate_limited"


# --- concurrency: the same transfer delivered to two workers at once -----------

@pytest.mark.django_db(transaction=True)
def test_concurrent_double_process_posts_once():
    """Two workers process the same transfer simultaneously → exactly one posting + one event."""
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    transfer, _ = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                                    currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    tid = str(transfer.public_id)

    start = threading.Barrier(2)

    def worker():
        start.wait()
        try:
            process_transfer(tid)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    transfer.refresh_from_db()
    assert transfer.status == Transfer.Status.COMPLETED
    assert LedgerEntry.objects.filter(reference=tid).count() == 2   # one DEBIT + one CREDIT, not four
    assert OutboxEvent.objects.filter(event_type="TransferCompleted", aggregate_id=tid).count() == 1
    assert _balance(sender) == 700 and _balance(receiver) == 300


@pytest.mark.django_db(transaction=True)
def test_concurrent_double_process_fails_once():
    """Two workers process the same UNfunded transfer at once → exactly one TransferFailed event."""
    sender, receiver = AccountFactory(), AccountFactory()  # sender has no funds
    transfer = TransferFactory(sender=sender, receiver=receiver, amount_minor=300, currency="AED")
    tid = str(transfer.public_id)

    start = threading.Barrier(2)

    def worker():
        start.wait()
        try:
            process_transfer(tid)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    transfer.refresh_from_db()
    assert transfer.status == Transfer.Status.FAILED
    assert LedgerEntry.objects.filter(reference=tid).count() == 0
    assert OutboxEvent.objects.filter(event_type="TransferFailed", aggregate_id=tid).count() == 1


# --- consistency: money rules hold after a concurrent workload -----------------

@pytest.mark.django_db(transaction=True)
def test_ledger_stays_consistent_under_concurrent_transfers():
    """Randomised concurrent transfers (some fail) → reconciliation finds no money created or lost."""
    random.seed(1234)
    accounts = [AccountFactory() for _ in range(5)]
    for a in accounts:
        _fund(a, 1000)

    plan = []
    for i in range(30):
        src, dst = random.sample(range(5), 2)
        amount = random.choice([100, 300, 500, 900])
        plan.append((src, dst, amount, f"k{i}"))

    def run_one(src, dst, amount, key):
        try:
            transfer, _ = initiate_transfer(sender=accounts[src], receiver=accounts[dst],
                                            amount_minor=amount, currency="AED", idempotency_key=key,
                                            requester_id=accounts[src].owner_id)
            process_transfer(transfer.public_id)
        except InsufficientFundsError:
            pass  # rejected at the sync fast-check - fine
        finally:
            connection.close()

    threads = [threading.Thread(target=run_one, args=args) for args in plan]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert reconcile() == []                              # balances consistent, zero-sum, no negative USER
    assert sum(_balance(a) for a in accounts) == 5000     # money only moved between users; none created/lost


@pytest.mark.django_db(transaction=True)
def test_concurrent_same_idempotency_key_creates_one_transfer():
    """Five concurrent requests with the SAME idempotency key → exactly one transfer; all replay it."""
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 10000)
    ids = []
    start = threading.Barrier(5)

    def worker():
        start.wait()
        try:
            transfer, _ = initiate_transfer(sender=sender, receiver=receiver, amount_minor=100,
                                            currency="AED", idempotency_key="same-key",
                                            requester_id=sender.owner_id)
            ids.append(str(transfer.public_id))
        finally:
            connection.close()

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert Transfer.objects.filter(sender=sender).count() == 1
    assert len(set(ids)) == 1  # all five got the same transfer id


@pytest.mark.django_db
def test_sweeper_recovers_crashed_processing_transfer(celery_eager):
    """A transfer stuck PROCESSING (worker crashed before posting) is re-driven to COMPLETED."""
    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    transfer, _ = initiate_transfer(sender=sender, receiver=receiver, amount_minor=300,
                                    currency="AED", idempotency_key="k1", requester_id=sender.owner_id)
    # Simulate a crash after the PENDING→PROCESSING claim but before posting, aged past the threshold.
    Transfer.objects.filter(id=transfer.id).update(
        status=Transfer.Status.PROCESSING, updated_at=timezone.now() - timedelta(seconds=600))

    sweep_stuck_transfers()  # re-enqueues process_transfer_task (eager → runs inline)

    transfer.refresh_from_db()
    assert transfer.status == Transfer.Status.COMPLETED
    assert LedgerEntry.objects.filter(transfer=transfer).count() == 2  # debit + credit linked back
    assert _balance(sender) == 700


@pytest.mark.django_db
def test_process_transfer_task_dead_letters_poison_message(celery_eager, monkeypatch):
    """An unexpected (infra) error that never clears → retries exhausted → terminal FAILED, not a loop."""
    from apps.transfers.tasks import process_transfer_task

    sender, receiver = AccountFactory(), AccountFactory()
    _fund(sender, 1000)
    transfer, _ = initiate_transfer(sender=sender, receiver=receiver, amount_minor=100,
                                    currency="AED", idempotency_key="poison-key",
                                    requester_id=sender.owner_id)

    def boom(_tid):
        raise RuntimeError("db exploded")

    monkeypatch.setattr("apps.transfers.tasks.process_transfer", boom)
    monkeypatch.setattr(process_transfer_task, "max_retries", 0)  # exhaust immediately

    process_transfer_task.delay(str(transfer.public_id))

    transfer.refresh_from_db()
    assert transfer.status == Transfer.Status.FAILED
    assert transfer.failure_reason == "processing_error"
