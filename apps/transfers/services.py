"""Transfer orchestration.

- initiate_transfer: synchronous accept path — domain pre-checks + a fast (advisory) balance check,
  then Transfer(PENDING) + TransferRequested outbox event in ONE transaction. Duplicate
  idempotency_key replays the existing transfer.
- process_transfer: worker path — claim PENDING→PROCESSING, then post the ledger and finalise
  COMPLETED/FAILED with a matching outbox event. Idempotent under redelivery via the transfer row
  lock + the `ledger_transaction_id` marker.
"""

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.common.exceptions import DomainError, InsufficientFundsError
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


def _latest_balance(account_id):
    last = LedgerEntry.objects.filter(account_id=account_id).order_by("-id").first()
    return last.balance_after if last else 0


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


@transaction.atomic
def initiate_transfer(*, sender, receiver, amount_minor, currency, idempotency_key):
    """Accept a transfer synchronously. Returns (transfer, created)."""
    check_amount_positive(amount_minor)
    check_distinct_accounts(sender.id, receiver.id)
    check_currencies_match(currency, sender.currency, receiver.currency)
    check_accounts_active(sender.status, receiver.status)

    # Replay a prior request for this key without re-checking balance.
    existing = Transfer.objects.filter(sender=sender, idempotency_key=idempotency_key).first()
    if existing is not None:
        return existing, False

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
        return Transfer.objects.get(sender=sender, idempotency_key=idempotency_key), False

    OutboxEvent.objects.create(
        event_type="TransferRequested", aggregate_id=str(transfer.id), payload=_event_payload(transfer),
    )
    return transfer, True


def process_transfer(transfer_id):
    """Worker path (idempotent). Claim → post → finalise."""
    # txn1 — claim PENDING→PROCESSING (observable; a stuck PROCESSING is recoverable by the sweeper).
    with transaction.atomic():
        transfer = Transfer.objects.select_for_update().get(id=transfer_id)
        if transfer.ledger_transaction_id is not None or transfer.status == Transfer.Status.FAILED:
            return transfer  # already finalised → no-op
        if transfer.status == Transfer.Status.PENDING:
            transfer.status = Transfer.Status.PROCESSING
            transfer.processing_started_at = timezone.now()
            transfer.attempts += 1
            transfer.save(update_fields=["status", "processing_started_at", "attempts", "updated_at"])

    # txn2 — post to the ledger and finalise.
    with transaction.atomic():
        transfer = Transfer.objects.select_for_update().get(id=transfer_id)
        if transfer.ledger_transaction_id is not None:
            return transfer  # a concurrent delivery already posted → no double-post
        try:
            debit, _ = post_double_entry(
                reference=str(transfer.id), kind=LedgerEntry.Kind.TRANSFER,
                debit_account=transfer.sender, credit_account=transfer.receiver,
                amount_minor=transfer.amount_minor, require_active=True,
            )
        except DomainError as exc:
            transfer.status = Transfer.Status.FAILED
            transfer.failure_reason = exc.code
            transfer.completed_at = timezone.now()
            transfer.save(update_fields=["status", "failure_reason", "completed_at", "updated_at"])
            OutboxEvent.objects.create(
                event_type="TransferFailed", aggregate_id=str(transfer.id),
                payload=_event_payload(transfer),
            )
            return transfer

        transfer.status = Transfer.Status.COMPLETED
        transfer.ledger_transaction_id = debit.transaction_id
        transfer.completed_at = timezone.now()
        transfer.save(update_fields=["status", "ledger_transaction_id", "completed_at", "updated_at"])
        OutboxEvent.objects.create(
            event_type="TransferCompleted", aggregate_id=str(transfer.id),
            payload=_event_payload(transfer),
        )
        return transfer
