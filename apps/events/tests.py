import uuid

import pytest
from django.db import IntegrityError, transaction

from apps.events.factories import InboxEventFactory, OutboxEventFactory
from apps.events.models import InboxEvent, OutboxEvent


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
