"""Transfer orchestration: initiate_transfer (sync accept) and process_transfer (worker)."""

import logging

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.common.exceptions import AuthorizationError, DomainError, InsufficientFundsError
from apps.common.observability import set_correlation_id
from apps.events.models import OutboxEvent
from apps.ledger.models import LedgerEntry
from apps.ledger.services import post_double_entry
from apps.ledger.validators import check_amount_positive
from apps.transfers import idempotency
from apps.transfers.models import Transfer
from apps.transfers.validators import (
    check_accounts_active,
    check_currencies_match,
    check_distinct_accounts,
)

logger = logging.getLogger("wallet.transfers")


def _event_payload(transfer):
    return {
        "transfer_id": str(transfer.id),
        "sender_account_id": str(transfer.sender_id),
        "receiver_account_id": str(transfer.receiver_id),
        "amount_minor": transfer.amount_minor,
        "currency": transfer.currency,
        "status": transfer.status,
        "failure_reason": transfer.failure_reason,
    }


def _fail_transfer(transfer_id, reason):
    """Idempotently mark a transfer FAILED (compare-and-set) + emit TransferFailed. True if it changed."""
    with transaction.atomic():
        changed = (
            Transfer.objects.filter(id=transfer_id)
            .exclude(status__in=[Transfer.Status.COMPLETED, Transfer.Status.FAILED])
            .update(status=Transfer.Status.FAILED, failure_reason=reason,
                    completed_at=timezone.now(), updated_at=timezone.now())
        )
        if changed:
            OutboxEvent.objects.create(
                event_type="TransferFailed", aggregate_id=str(transfer_id),
                payload=_event_payload(Transfer.objects.get(id=transfer_id)),
            )
    return bool(changed)


def dead_letter_transfer(transfer_id, reason="processing_error"):
    """Terminal give-up for a poison message (worker retries exhausted): fail it once and alert."""
    if _fail_transfer(transfer_id, reason):
        logger.error("transfer dead-lettered transfer_id=%s reason=%s", transfer_id, reason)


def initiate_transfer(*, sender, receiver, amount_minor, currency, idempotency_key, requester_id):
    """Accept a transfer synchronously. Returns (transfer, created). Idempotency is Redis-backed."""
    check_amount_positive(amount_minor)
    check_distinct_accounts(sender.id, receiver.id)
    check_currencies_match(currency, sender.currency, receiver.currency)
    check_accounts_active(sender.status, receiver.status)
    if sender.owner_id != requester_id:  # authorization is a business rule → lives in the service
        raise AuthorizationError("You do not own the sender account.")

    fp = idempotency.fingerprint(receiver.id, amount_minor, currency)
    if not idempotency.claim(sender.id, idempotency_key):
        # Seen before: replay the original (200), or 409 (different body / still in progress).
        return idempotency.resolve_existing(sender.id, idempotency_key, fp, Transfer)

    try:
        # Fast, advisory balance check - fail the API early. The worker re-checks authoritatively.
        balance = LedgerEntry.balance_for(sender.id)
        if balance < amount_minor:
            raise InsufficientFundsError(details={"shortfall_minor": amount_minor - balance})
        with transaction.atomic():
            transfer = Transfer.objects.create(
                sender=sender, receiver=receiver, amount_minor=amount_minor, currency=currency,
            )
            OutboxEvent.objects.create(
                event_type="TransferRequested", aggregate_id=str(transfer.id),
                payload=_event_payload(transfer),
            )
    except Exception:
        idempotency.release(sender.id, idempotency_key)  # free the key so a corrected retry works
        raise
    idempotency.record(sender.id, idempotency_key, str(transfer.id), fp)
    logger.info("transfer accepted transfer_id=%s sender=%s receiver=%s amount=%s",
                transfer.id, transfer.sender_id, transfer.receiver_id, amount_minor)
    return transfer, True


def process_transfer(transfer_id):
    """Worker path - idempotent: exactly-once posting via UNIQUE(reference, direction); failures
    deduped by a compare-and-set on status."""
    set_correlation_id(str(transfer_id))  # no HTTP request in the worker - key logs by transfer
    transfer = Transfer.objects.get(id=transfer_id)
    if transfer.status in (Transfer.Status.COMPLETED, Transfer.Status.FAILED):
        return transfer  # already finalised → no-op

    # Best-effort claim for observability + sweeper recovery (only the first delivery flips PENDING).
    Transfer.objects.filter(id=transfer_id, status=Transfer.Status.PENDING).update(
        status=Transfer.Status.PROCESSING,
        attempts=F("attempts") + 1, updated_at=timezone.now(),
    )

    try:
        with transaction.atomic():
            debit, _ = post_double_entry(
                reference=str(transfer_id), kind=LedgerEntry.Kind.TRANSFER,
                debit_account=transfer.sender, credit_account=transfer.receiver,
                amount_minor=transfer.amount_minor, require_active=True,
            )
            # We won the insert → finalise atomically with the posting.
            transfer.status = Transfer.Status.COMPLETED
            transfer.ledger_transaction_id = debit.transaction_id
            transfer.completed_at = timezone.now()
            transfer.save(update_fields=["status", "ledger_transaction_id", "completed_at", "updated_at"])
            OutboxEvent.objects.create(
                event_type="TransferCompleted", aggregate_id=str(transfer_id),
                payload=_event_payload(transfer),
            )
        logger.info("transfer completed transfer_id=%s", transfer_id)
    except IntegrityError:
        # A duplicate delivery already posted this transfer (UNIQUE(reference, direction)) → no-op.
        if LedgerEntry.objects.filter(reference=str(transfer_id)).exists():
            logger.info("transfer already posted, ignoring duplicate delivery transfer_id=%s", transfer_id)
            return Transfer.objects.get(id=transfer_id)
        raise  # a different integrity error - let it propagate so the task retries
    except DomainError as exc:
        # No ledger row was written (e.g. insufficient funds) → fail exactly once via compare-and-set.
        if _fail_transfer(transfer_id, exc.code):
            logger.warning("transfer failed transfer_id=%s reason=%s", transfer_id, exc.code)
    return Transfer.objects.get(id=transfer_id)
