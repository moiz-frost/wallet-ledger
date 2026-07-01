from datetime import timedelta

from celery import shared_task
from django.db.models import Q
from django.utils import timezone

from apps.transfers.models import Transfer
from apps.transfers.services import process_transfer

STUCK_AFTER_SECONDS = 120


@shared_task
def process_transfer_task(transfer_id):
    """Process one transfer. Idempotent — safe to redeliver (acks_late + visibility timeout)."""
    process_transfer(str(transfer_id))


@shared_task
def sweep_stuck_transfers():
    """Backstop: re-enqueue transfers stuck PENDING/PROCESSING with nothing posted (worker crash or
    lost task). process_transfer is idempotent, so re-enqueuing an in-flight transfer is safe."""
    cutoff = timezone.now() - timedelta(seconds=STUCK_AFTER_SECONDS)
    stuck = list(
        Transfer.objects.filter(
            Q(status=Transfer.Status.PENDING) | Q(status=Transfer.Status.PROCESSING),
            ledger_transaction_id__isnull=True,
            updated_at__lt=cutoff,
        ).values_list("id", flat=True)
    )
    for transfer_id in stuck:
        process_transfer_task.delay(str(transfer_id))
    return len(stuck)
