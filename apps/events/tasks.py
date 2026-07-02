import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.events.models import OutboxEvent

logger = logging.getLogger("wallet.events")
RELAY_BATCH = 100


@shared_task
def relay_outbox():
    """Publish PENDING outbox events: TransferRequested → enqueue the worker; others → mark PUBLISHED.
    A repeatedly failing event backs off, then dead-letters (DEAD) after OUTBOX_MAX_ATTEMPTS."""
    from apps.transfers.tasks import process_transfer_task  # lazy: avoid load-time app coupling

    max_attempts = settings.OUTBOX_MAX_ATTEMPTS
    now = timezone.now()
    published = 0
    # Lock the batch (skip_locked) so overlapping relay runs never publish the same row twice.
    with transaction.atomic():
        events = list(
            OutboxEvent.objects.select_for_update(skip_locked=True)
            .filter(status=OutboxEvent.Status.PENDING, available_at__lte=now)
            .order_by("id")[:RELAY_BATCH]
        )
        for event in events:
            try:
                if event.event_type == "TransferRequested":
                    process_transfer_task.delay(event.aggregate_id)  # aggregate_id = transfer public_id
                event.status = OutboxEvent.Status.PUBLISHED
                event.published_at = timezone.now()
                event.save(update_fields=["status", "published_at"])
                published += 1
            except Exception:
                event.attempts += 1
                if event.attempts >= max_attempts:
                    event.status = OutboxEvent.Status.DEAD  # give up → stop retrying, alert, replay
                    event.save(update_fields=["attempts", "status"])
                    logger.error("outbox event dead-lettered event_id=%s type=%s attempts=%s",
                                 event.event_id, event.event_type, event.attempts)
                else:
                    event.available_at = timezone.now() + timedelta(seconds=min(300, 30 * event.attempts))
                    event.save(update_fields=["attempts", "available_at"])
    return published
