"""DEBUG-only interactive tester. Every endpoint 404s when DEBUG=False — never exposed in prod."""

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
    last = LedgerEntry.objects.filter(account=account).order_by("-id").first()
    return last.balance_after if last else 0


def _provision(fund):
    """Create a demo user + token + system/sender/receiver accounts; fund the sender."""
    sfx = _sfx()
    user = get_user_model().objects.create(username=f"demo_{sfx}")
    token = Token.objects.create(user=user).key
    system = Account.objects.create(
        account_id=f"sys_{sfx}", account_type=Account.Type.SYSTEM, currency="AED")
    sender = Account.objects.create(account_id=f"snd_{sfx}", owner=user, currency="AED")
    receiver = Account.objects.create(account_id=f"rcv_{sfx}", owner=user, currency="AED")
    if fund:
        post_double_entry(reference=f"seed-{sfx}", kind=LedgerEntry.Kind.TOPUP,
                          debit_account=system, credit_account=sender, amount_minor=fund)
    return token, sender, receiver


@_dev_only
def index(request):
    return render(request, "playground/index.html")


@csrf_exempt
@require_POST
@_dev_only
def bootstrap(request):
    fund = int(request.GET.get("fund", 100000))
    token, sender, receiver = _provision(fund)
    return JsonResponse({
        "token": token,
        "sender": {"account_id": sender.account_id, "balance_minor": _balance(sender)},
        "receiver": {"account_id": receiver.account_id, "balance_minor": _balance(receiver)},
        "currency": "AED",
    })


@csrf_exempt
@require_POST
@_dev_only
def stuck(request):
    """Create a transfer stuck in PROCESSING (old timestamp, nothing posted) for the sweeper to recover."""
    fund = int(request.GET.get("fund", 100000))
    token, sender, receiver = _provision(fund)
    t = Transfer.objects.create(
        sender=sender, receiver=receiver, amount_minor=25000, currency="AED",
        idempotency_key=f"stuck-{_sfx()}", status=Transfer.Status.PROCESSING, attempts=1,
    )
    old = timezone.now() - timedelta(seconds=600)  # older than STUCK_AFTER_SECONDS → sweep-eligible
    Transfer.objects.filter(id=t.id).update(updated_at=old, processing_started_at=old)
    return JsonResponse({"token": token, "transfer_id": str(t.id),
                         "sender": sender.account_id, "receiver": receiver.account_id})


@csrf_exempt
@require_POST
@_dev_only
def relay(request):
    return JsonResponse({"published": relay_outbox()})


@csrf_exempt
@require_POST
@_dev_only
def sweep(request):
    return JsonResponse({"re_enqueued": sweep_stuck_transfers()})


@csrf_exempt
@require_POST
@_dev_only
def reconcile_view(request):
    violations = reconcile()
    return JsonResponse({"ok": not violations, "violations": violations})


@_dev_only
def transfer_detail(request, transfer_id):
    """Full picture for one transfer: the row + its ledger legs + its outbox events."""
    t = Transfer.objects.filter(id=transfer_id).select_related("sender", "receiver").first()
    if t is None:
        raise Http404()
    legs = [
        {"direction": e.direction, "account": e.account.account_id, "amount_minor": e.amount_minor,
         "balance_after": e.balance_after, "transaction_id": str(e.transaction_id),
         "created_at": e.created_at.isoformat()}
        for e in LedgerEntry.objects.filter(reference=str(t.id)).select_related("account").order_by("id")
    ]
    events = [
        {"event_type": e.event_type, "status": e.status, "created_at": e.created_at.isoformat()}
        for e in OutboxEvent.objects.filter(aggregate_id=str(t.id)).order_by("id")
    ]
    return JsonResponse({
        "transfer": {
            "transfer_id": str(t.id), "status": t.status, "kind": t.kind,
            "sender": t.sender.account_id, "receiver": t.receiver.account_id,
            "amount_minor": t.amount_minor, "currency": t.currency,
            "failure_reason": t.failure_reason, "attempts": t.attempts,
            "ledger_transaction_id": str(t.ledger_transaction_id) if t.ledger_transaction_id else None,
            "created_at": t.created_at.isoformat(),
            "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        },
        "ledger": legs,
        "events": events,
    })
