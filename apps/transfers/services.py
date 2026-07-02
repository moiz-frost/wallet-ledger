"""Transfer orchestration: initiate_transfer (sync accept) and process_transfer (worker)."""

import logging

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.common.exceptions import ConflictError, DomainError, InsufficientFundsError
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


def _latest_balance(account_id):
    last = LedgerEntry.objects.filter(account_id=account_id).order_by("-id").first()
    return last.balance_after if last else 0


def _replay(existing, *, receiver_id, amount_minor, currency):
    """A reused key must carry the SAME request, else it's a conflict (409), not a replay."""
    if (existing.receiver_id != receiver_id or existing.amount_minor != amount_minor
            or existing.currency != currency):
        raise ConflictError("Idempotency-Key reused with a different request.",
                            code="idempotency_key_conflict")
    return existing, False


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


@transaction.atomic
def initiate_transfer(*, sender, receiver, amount_minor, currency, idempotency_key):
    """Accept a transfer synchronously. Returns (transfer, created)."""
    check_amount_positive(amount_minor)
    check_distinct_accounts(sender.id, receiver.id)
    check_currencies_match(currency, sender.currency, receiver.currency)
    check_accounts_active(sender.status, receiver.status)

    # Replay a prior request for this key without re-checking balance (409 if the body differs).
    existing = Transfer.objects.filter(sender=sender, idempotency_key=idempotency_key).first()
    if existing is not None:
        return _replay(existing, receiver_id=receiver.id, amount_minor=amount_minor, currency=currency)

    # Fast, advisory balance check — fail the API early. The worker re-checks authoritatively.
    balance = _latest_balance(sender.id)
    if balance < amount_minor:
        raise InsufficientFundsError(details={"shortfall_minor": amount_minor - balance})

    try:
        with transaction.atomic():  # savepoint: an idempotency race raises here without poisoning
            transfer = Transfer.objects.create(
                sender=sender, receiver=receiver, amount_minor=amount_minor,
                currency=currency, idempotency_key=idempotency_key,
            )
    except IntegrityError:
        existing = Transfer.objects.get(sender=sender, idempotency_key=idempotency_key)
        return _replay(existing, receiver_id=receiver.id, amount_minor=amount_minor, currency=currency)

    OutboxEvent.objects.create(
        event_type="TransferRequested", aggregate_id=str(transfer.id), payload=_event_payload(transfer),
    )
    logger.info("transfer accepted transfer_id=%s sender=%s receiver=%s amount=%s",
                transfer.id, transfer.sender_id, transfer.receiver_id, amount_minor)
    return transfer, True


def process_transfer(transfer_id):
    """Worker path — idempotent: exactly-once posting via UNIQUE(reference, direction); failures
    deduped by a compare-and-set on status."""
    set_correlation_id(str(transfer_id))  # no HTTP request in the worker — key logs by transfer
    transfer = Transfer.objects.get(id=transfer_id)
    if transfer.status in (Transfer.Status.COMPLETED, Transfer.Status.FAILED):
        return transfer  # already finalised → no-op

    # Best-effort claim for observability + sweeper recovery (only the first delivery flips PENDING).
    Transfer.objects.filter(id=transfer_id, status=Transfer.Status.PENDING).update(
        status=Transfer.Status.PROCESSING, processing_started_at=timezone.now(),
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
        raise  # a different integrity error — let it propagate so the task retries
    except DomainError as exc:
        # No ledger row was written (e.g. insufficient funds) → fail exactly once via compare-and-set.
        if _fail_transfer(transfer_id, exc.code):
            logger.warning("transfer failed transfer_id=%s reason=%s", transfer_id, exc.code)
    return Transfer.objects.get(id=transfer_id)
