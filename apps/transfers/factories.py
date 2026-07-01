"""factory_boy factory for the transfers app (test-only)."""

import factory

from apps.accounts.factories import AccountFactory
from apps.transfers.models import Transfer


class TransferFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Transfer

    idempotency_key = factory.Sequence(lambda n: f"idem_{n}")
    sender = factory.SubFactory(AccountFactory)
    receiver = factory.SubFactory(AccountFactory)
    amount_minor = 100
    currency = "AED"
