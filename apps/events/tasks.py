from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from apps.events.models import OutboxEvent

RELAY_BATCH = 100


@shared_task
def relay_outbox():
    """Publish PENDING outbox events. TransferRequested → enqueue the worker; other event types have
    no active consumer yet, so they are marked PUBLISHED as audit records. A failed publish backs off
    via available_at and is retried next tick (at-least-once)."""
    from apps.transfers.tasks import process_transfer_task  # lazy: avoid load-time app coupling

    now = timezone.now()
    events = list(
        OutboxEvent.objects.filter(status=OutboxEvent.Status.PENDING, available_at__lte=now)
        .order_by("id")[:RELAY_BATCH]
    )
    published = 0
    for event in events:
        try:
            if event.event_type == "TransferRequested":
                process_transfer_task.delay(event.payload["transfer_id"])
            event.status = OutboxEvent.Status.PUBLISHED
            event.published_at = timezone.now()
            event.save(update_fields=["status", "published_at"])
            published += 1
        except Exception:
            event.attempts += 1
            event.available_at = timezone.now() + timedelta(seconds=min(300, 30 * event.attempts))
            event.save(update_fields=["attempts", "available_at"])
    return published
