"""factory_boy factories for the events app (test-only)."""

import factory

from apps.events.models import OutboxEvent


class OutboxEventFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = OutboxEvent

    event_type = "TransferCompleted"
    aggregate_id = factory.Sequence(lambda n: f"txf_{n}")
    payload = factory.LazyFunction(dict)
