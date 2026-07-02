"""Transfer orchestration: initiate_transfer (sync accept) and process_transfer (worker)."""

import logging

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.common import idempotency
from apps.common.exceptions import AuthorizationError, DomainError, InsufficientFundsError
from apps.common.observability import set_correlation_id
from apps.events.models import OutboxEvent
from apps.ledger.models import LedgerEntry
from apps.ledger.services import post_double_entry
from apps.ledger.validators import check_amount_positive
from apps.transfers.models import Transfer
from apps.transfers.validators import (
    check_accounts_active,
    check_currencies_match,
    check_distinct_accounts,
)

logger = logging.getLogger("wallet.transfers")
_SCOPE = "transfer"  # idempotency namespace


def _event_payload(transfer):
    return {
        "public_id": str(transfer.public_id),
        "amount_minor": transfer.amount_minor,
        "currency": transfer.currency,
        "status": transfer.status,
        "failure_reason": transfer.failure_reason,
    }


def _emit(event_type, transfer):
    OutboxEvent.objects.create(
        event_type=event_type, aggregate_type=_SCOPE, aggregate_id=str(transfer.public_id),
        payload=_event_payload(transfer),
    )


def _fail_transfer(public_id, reason):
    """Idempotently mark a transfer FAILED (compare-and-set) + emit TransferFailed. True if it changed."""
    with transaction.atomic():
        changed = (
            Transfer.objects.filter(public_id=public_id)
            .exclude(status__in=[Transfer.Status.COMPLETED, Transfer.Status.FAILED])
            .update(status=Transfer.Status.FAILED, failure_reason=reason,
                    completed_at=timezone.now(), updated_at=timezone.now())
        )
        if changed:
            _emit("TransferFailed", Transfer.objects.get(public_id=public_id))
    return bool(changed)


def dead_letter_transfer(public_id, reason="processing_error"):
    """Terminal give-up for a poison message (worker retries exhausted): fail it once and alert."""
    if _fail_transfer(public_id, reason):
        logger.error("transfer dead-lettered public_id=%s reason=%s", public_id, reason)


def initiate_transfer(*, sender, receiver, amount_minor, currency, idempotency_key, requester_id):
    """Accept a transfer synchronously. Returns (transfer, created).
    Redis idempotency is checked + claimed (atomic SET NX) BEFORE any mutable account-state check or DB
    write, so a duplicate replays the original instead of being re-validated against current state."""
    # Pure/immutable checks stay ahead of the claim (deterministic from the body + fixed account fields).
    # Ownership gates the replay too, so a non-owner can never replay someone else's transfer.
    check_amount_positive(amount_minor)
    check_distinct_accounts(sender.id, receiver.id)
    check_currencies_match(currency, sender.currency, receiver.currency)
    if sender.owner_id != requester_id:  # authorization is a business rule -> lives in the service
        raise AuthorizationError("You do not own the sender account.")

    fp = idempotency.fingerprint(receiver.id, amount_minor, currency)
    if not idempotency.claim(_SCOPE, sender.id, idempotency_key):
        # Seen before: replay the original (200), or 409 (different body / still in progress). Resolved
        # from Redis before any account-state read, so an account frozen since accept still replays.
        return idempotency.resolve_existing(_SCOPE, sender.id, idempotency_key, fp, Transfer)

    try:
        # First delivery only: mutable-state checks run under the claim (worker re-checks authoritatively).
        check_accounts_active(sender.status, receiver.status)
        balance = LedgerEntry.balance_for(sender.id)  # fast, advisory - fail the API early
        if balance < amount_minor:
            raise InsufficientFundsError(details={"shortfall_minor": amount_minor - balance})
        with transaction.atomic():
            transfer = Transfer.objects.create(
                sender=sender, receiver=receiver, amount_minor=amount_minor, currency=currency,
            )
            _emit("TransferRequested", transfer)
    except Exception:
        idempotency.release(_SCOPE, sender.id, idempotency_key)  # free the key so a corrected retry works
        raise
    idempotency.record(_SCOPE, sender.id, idempotency_key, transfer.id, fp)
    logger.info("transfer accepted public_id=%s sender=%s receiver=%s amount=%s",
                transfer.public_id, sender.account_id, receiver.account_id, amount_minor)
    return transfer, True


def process_transfer(public_id):
    """Worker path - exactly-once posting via the ledger UNIQUE(reference, direction); failures
    deduped by a compare-and-set on status. Keyed on the transfer's public_id (= the ledger reference)."""
    set_correlation_id(str(public_id))  # no HTTP request in the worker - key logs by transfer
    try:
        transfer = Transfer.objects.select_related("sender", "receiver").get(public_id=public_id)
    except Transfer.DoesNotExist:
        # A missing row can never succeed; log + drop instead of retrying into a silent no-op.
        logger.error("process_transfer: no transfer for public_id=%s, dropping", public_id)
        return None
    if transfer.status in (Transfer.Status.COMPLETED, Transfer.Status.FAILED):
        return transfer  # already finalised -> no-op

    # Best-effort claim for observability + sweeper recovery (only the first delivery flips PENDING).
    Transfer.objects.filter(public_id=public_id, status=Transfer.Status.PENDING).update(
        status=Transfer.Status.PROCESSING, attempts=F("attempts") + 1, updated_at=timezone.now(),
    )

    reference = str(public_id)
    try:
        with transaction.atomic():
            post_double_entry(
                reference=reference, kind=LedgerEntry.Kind.TRANSFER,
                debit_account=transfer.sender, credit_account=transfer.receiver,
                amount_minor=transfer.amount_minor, transfer=transfer, require_active=True,
            )
            # We won the insert -> finalise atomically with the posting.
            transfer.status = Transfer.Status.COMPLETED
            transfer.completed_at = timezone.now()
            transfer.save(update_fields=["status", "completed_at", "updated_at"])
            _emit("TransferCompleted", transfer)
        logger.info("transfer completed public_id=%s", public_id)
    except IntegrityError:
        # A duplicate delivery already posted this transfer (UNIQUE(reference, direction)) -> no-op.
        if LedgerEntry.objects.filter(reference=reference).exists():
            logger.info("transfer already posted, ignoring duplicate delivery public_id=%s", public_id)
            return Transfer.objects.get(public_id=public_id)
        raise  # a different integrity error - let it propagate so the task retries
    except DomainError as exc:
        # No ledger row was written (e.g. insufficient funds) -> fail exactly once via compare-and-set.
        if _fail_transfer(public_id, exc.code):
            logger.warning("transfer failed public_id=%s reason=%s", public_id, exc.code)
    return Transfer.objects.get(public_id=public_id)
