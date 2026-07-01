import uuid
from unittest.mock import patch

import pytest
from django.db import IntegrityError, transaction

from apps.events.factories import InboxEventFactory, OutboxEventFactory
from apps.events.models import InboxEvent, OutboxEvent
from apps.events.tasks import relay_outbox


@pytest.mark.django_db
def test_create_outbox_event_defaults():
    e = OutboxEventFactory()
    assert e.status == OutboxEvent.Status.PENDING
    assert e.attempts == 0
    assert e.published_at is None
    assert e.event_id.version == 7  # UUIDv7


@pytest.mark.django_db
def test_inbox_dedup_same_event_same_consumer():
    eid = uuid.uuid7()
    InboxEventFactory(event_id=eid, consumer="notifications")
    with pytest.raises(IntegrityError), transaction.atomic():
        InboxEventFactory(event_id=eid, consumer="notifications")


@pytest.mark.django_db
def test_inbox_same_event_different_consumers_ok():
    eid = uuid.uuid7()
    InboxEventFactory(event_id=eid, consumer="notifications")
    InboxEventFactory(event_id=eid, consumer="reporting")
    assert InboxEvent.objects.filter(event_id=eid).count() == 2


@pytest.mark.django_db
def test_inbox_dedup_via_plain_save():
    # A plain .save() (not the factory's create()) must still dedup on the composite PK.
    eid = uuid.uuid7()
    InboxEvent(event_id=eid, consumer="notifications").save()
    with pytest.raises(IntegrityError), transaction.atomic():
        InboxEvent(event_id=eid, consumer="notifications").save()


# --- outbox relay --------------------------------------------------------------

@pytest.mark.django_db
def test_relay_enqueues_transfer_requested_and_marks_published():
    event = OutboxEventFactory(event_type="TransferRequested", payload={"transfer_id": "abc"})
    with patch("apps.transfers.tasks.process_transfer_task.delay") as delay:
        published = relay_outbox()
    delay.assert_called_once_with("abc")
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
