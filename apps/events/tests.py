from unittest.mock import patch

import pytest

from apps.events.factories import OutboxEventFactory
from apps.events.models import OutboxEvent
from apps.events.tasks import relay_outbox


@pytest.mark.django_db
def test_create_outbox_event_defaults():
    e = OutboxEventFactory()
    assert e.status == OutboxEvent.Status.PENDING
    assert e.attempts == 0
    assert e.published_at is None
    assert e.event_id.version == 7  # UUIDv7


# --- outbox relay --------------------------------------------------------------

@pytest.mark.django_db
def test_relay_enqueues_transfer_requested_and_marks_published():
    event = OutboxEventFactory(event_type="TransferRequested", aggregate_id="abc")
    with patch("apps.transfers.tasks.process_transfer_task.delay") as delay:
        published = relay_outbox()
    delay.assert_called_once_with("abc")  # relay enqueues by aggregate_id (transfer public_id)
    event.refresh_from_db()
    assert event.status == OutboxEvent.Status.PUBLISHED and event.published_at is not None
    assert published == 1


@pytest.mark.django_db
def test_relay_marks_audit_only_events_published_without_enqueue():
    event = OutboxEventFactory(event_type="TransferCompleted", payload={"transfer_id": "abc"})
    with patch("apps.transfers.tasks.process_transfer_task.delay") as delay:
        relay_outbox()
    delay.assert_not_called()
    event.refresh_from_db()
    assert event.status == OutboxEvent.Status.PUBLISHED


@pytest.mark.django_db
def test_relay_skips_already_published():
    OutboxEventFactory(event_type="TransferRequested", payload={"transfer_id": "abc"},
                       status=OutboxEvent.Status.PUBLISHED)
    with patch("apps.transfers.tasks.process_transfer_task.delay") as delay:
        published = relay_outbox()
    delay.assert_not_called()
    assert published == 0


# --- outbox dead-letter --------------------------------------------------------

@pytest.mark.django_db
def test_relay_dead_letters_after_max_attempts(settings):
    settings.OUTBOX_MAX_ATTEMPTS = 3
    event = OutboxEventFactory(event_type="TransferRequested", payload={"transfer_id": "abc"}, attempts=2)
    with patch("apps.transfers.tasks.process_transfer_task.delay", side_effect=RuntimeError("boom")):
        relay_outbox()
    event.refresh_from_db()
    assert event.status == OutboxEvent.Status.DEAD
    assert event.attempts == 3


@pytest.mark.django_db
def test_relay_backs_off_below_cap(settings):
    settings.OUTBOX_MAX_ATTEMPTS = 5
    event = OutboxEventFactory(event_type="TransferRequested", payload={"transfer_id": "abc"}, attempts=0)
    with patch("apps.transfers.tasks.process_transfer_task.delay", side_effect=RuntimeError("boom")):
        relay_outbox()
    event.refresh_from_db()
    assert event.status == OutboxEvent.Status.PENDING
    assert event.attempts == 1


@pytest.mark.django_db
def test_replay_dead_events_resets_to_pending():
    from django.core.management import call_command

    event = OutboxEventFactory(event_type="TransferRequested", status=OutboxEvent.Status.DEAD, attempts=10)
    call_command("replay_dead_events")
    event.refresh_from_db()
    assert event.status == OutboxEvent.Status.PENDING
    assert event.attempts == 0
