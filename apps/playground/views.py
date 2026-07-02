"""DEBUG-only interactive tester. Every endpoint 404s when DEBUG=False - never exposed in prod."""

import uuid
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework.authtoken.models import Token

from apps.accounts.models import Account
from apps.events.models import OutboxEvent
from apps.events.tasks import relay_outbox
from apps.ledger.models import LedgerEntry
from apps.ledger.reconciliation import reconcile
from apps.ledger.services import post_double_entry
from apps.transfers.models import Transfer
from apps.transfers.services import initiate_transfer
from apps.transfers.tasks import sweep_stuck_transfers


def _dev_only(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not settings.DEBUG:
            raise Http404()
        return view(request, *args, **kwargs)

    return wrapped


def _sfx():
    return uuid.uuid4().hex[:8]


def _balance(account):
    return LedgerEntry.balance_for(account.id)


def _provision(fund):
    """Create a demo user + token + system/sender/receiver accounts; fund the sender."""
    user = get_user_model().objects.create(username=f"demo_{_sfx()}")
    token = Token.objects.create(user=user).key
    system = Account.objects.create(account_type=Account.Type.SYSTEM, currency="AED")
    sender = Account.objects.create(owner=user, currency="AED")
    receiver = Account.objects.create(owner=user, currency="AED")
    if fund:
        post_double_entry(reference=f"seed-{system.account_id}", kind=LedgerEntry.Kind.TOPUP,
                          debit_account=system, credit_account=sender, amount_minor=fund)
    return token, sender, receiver


@_dev_only
def index(request):
    return render(request, "playground/index.html")


@_dev_only
@csrf_exempt
@require_POST
def bootstrap(request):
    fund = int(request.GET.get("fund", 100000))
    token, sender, receiver = _provision(fund)
    return JsonResponse({
        "token": token,
        "sender": {"account_id": str(sender.account_id), "balance_minor": _balance(sender)},
        "receiver": {"account_id": str(receiver.account_id), "balance_minor": _balance(receiver)},
        "currency": "AED",
    })


@_dev_only
@csrf_exempt
@require_POST
def stuck(request):
    """Create a transfer stuck in PROCESSING (old timestamp, nothing posted) for the sweeper to recover."""
    fund = int(request.GET.get("fund", 100000))
    token, sender, receiver = _provision(fund)
    t = Transfer.objects.create(
        sender=sender, receiver=receiver, amount_minor=25000, currency="AED",
        status=Transfer.Status.PROCESSING, attempts=1,
    )
    old = timezone.now() - timedelta(seconds=600)  # older than STUCK_AFTER_SECONDS -> sweep-eligible
    Transfer.objects.filter(id=t.id).update(updated_at=old)
    return JsonResponse({"token": token, "transfer_id": str(t.public_id),
                         "sender": str(sender.account_id), "receiver": str(receiver.account_id)})


@_dev_only
@csrf_exempt
@require_POST
def relay(request):
    return JsonResponse({"published": relay_outbox()})


@_dev_only
@csrf_exempt
@require_POST
def sweep(request):
    return JsonResponse({"re_enqueued": sweep_stuck_transfers()})


@_dev_only
@csrf_exempt
@require_POST
def dead_letter(request):
    """Outbox dead-letter demo: initiate a real transfer, then make its TransferRequested event fail to
    publish on every relay run until the relay gives up and marks it DEAD (after OUTBOX_MAX_ATTEMPTS)."""
    from unittest.mock import patch

    _, sender, receiver = _provision(100000)
    transfer, _ = initiate_transfer(
        sender=sender, receiver=receiver, amount_minor=25000, currency="AED",
        idempotency_key=f"dlq-{_sfx()}", requester_id=sender.owner_id,
    )
    event = OutboxEvent.objects.get(aggregate_id=str(transfer.public_id), event_type="TransferRequested")
    max_attempts = settings.OUTBOX_MAX_ATTEMPTS
    # Simulate an unreachable broker: every publish attempt raises. Fast-forward this event past its
    # backoff each run so the real relay retries it to exhaustion (others just back off out of the batch).
    with patch("apps.transfers.tasks.process_transfer_task.delay",
               side_effect=RuntimeError("broker unreachable")):
        for _ in range(max_attempts):
            OutboxEvent.objects.filter(id=event.id).update(available_at=timezone.now())
            relay_outbox()
            event.refresh_from_db()
            if event.status == OutboxEvent.Status.DEAD:
                break
    return JsonResponse({
        "transfer_id": str(transfer.public_id),
        "event": {"type": event.event_type, "status": event.status, "attempts": event.attempts},
        "max_attempts": max_attempts,
    })


@_dev_only
@csrf_exempt
@require_POST
def replay_dead(request):
    """Recover dead-lettered outbox events (the manage.py replay_dead_events / admin action): reset every
    DEAD event to PENDING, then a normal relay publishes them so the worker can finish the transfer."""
    reset = OutboxEvent.objects.filter(status=OutboxEvent.Status.DEAD).update(
        status=OutboxEvent.Status.PENDING, available_at=timezone.now(), attempts=0)
    published = relay_outbox()
    return JsonResponse({"reset": reset, "published": published})


@_dev_only
@csrf_exempt
@require_POST
def reconcile_view(request):
    violations = reconcile()
    return JsonResponse({"ok": not violations, "violations": violations})


@_dev_only
def transfer_detail(request, public_id):
    """Full picture for one transfer: the row + its ledger entries + its outbox events."""
    t = Transfer.objects.filter(public_id=public_id).select_related("sender", "receiver").first()
    if t is None:
        raise Http404()
    entries = [
        {"direction": e.direction, "account": str(e.account.account_id), "amount_minor": e.amount_minor,
         "balance_after": e.balance_after, "reference": e.reference, "created_at": e.created_at.isoformat()}
        for e in LedgerEntry.objects.filter(transfer=t).select_related("account").order_by("id")
    ]
    events = [
        {"event_type": e.event_type, "status": e.status, "created_at": e.created_at.isoformat()}
        for e in OutboxEvent.objects.filter(aggregate_id=str(t.public_id)).order_by("id")
    ]
    return JsonResponse({
        "transfer": {
            "transfer_id": str(t.public_id), "status": t.status, "kind": t.kind,
            "sender": str(t.sender.account_id), "receiver": str(t.receiver.account_id),
            "amount_minor": t.amount_minor, "currency": t.currency,
            "failure_reason": t.failure_reason, "attempts": t.attempts,
            "created_at": t.created_at.isoformat(),
            "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        },
        "ledger": entries,
        "events": events,
    })
