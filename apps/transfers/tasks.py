from datetime import timedelta

from celery import shared_task
from django.db.models import Q
from django.utils import timezone

from apps.transfers.models import Transfer
from apps.transfers.services import dead_letter_transfer, process_transfer

# Recover a transfer only once it's been idle well past the worst-case processing time (which is
# sub-second here). Kept below the Celery visibility_timeout so a genuinely in-flight task isn't
# re-driven; re-driving is safe anyway (process_transfer is idempotent), this just avoids churn.
STUCK_AFTER_SECONDS = 300


@shared_task(bind=True, max_retries=5)
def process_transfer_task(self, transfer_id):
    """Process one transfer. Domain outcomes are terminal inside process_transfer; an unexpected
    (infra) error is retried with backoff, then dead-lettered to FAILED so it can't loop forever."""
    try:
        process_transfer(str(transfer_id))
    except Exception as exc:
        if self.request.retries >= self.max_retries:
            dead_letter_transfer(str(transfer_id))  # give up → terminal, alert
            return
        raise self.retry(exc=exc, countdown=min(60, 2 ** self.request.retries))


@shared_task
def sweep_stuck_transfers():
    """Backstop: re-enqueue transfers stuck PENDING/PROCESSING with nothing posted."""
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
