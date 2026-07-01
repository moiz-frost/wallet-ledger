"""factory_boy factories for the events app (test-only)."""

import uuid

import factory

from apps.events.models import InboxEvent, OutboxEvent


class OutboxEventFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = OutboxEvent

    event_type = "TransferCompleted"
    aggregate_id = factory.Sequence(lambda n: f"txf_{n}")
    payload = factory.LazyFunction(dict)


class InboxEventFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = InboxEvent

    event_id = factory.LazyFunction(uuid.uuid7)
    consumer = "notifications"
