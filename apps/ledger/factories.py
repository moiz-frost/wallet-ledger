"""factory_boy factory for the ledger app (test-only)."""

import factory

from apps.accounts.factories import AccountFactory
from apps.ledger.models import LedgerEntry


class LedgerEntryFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = LedgerEntry

    reference = factory.Sequence(lambda n: f"txf_{n}")
    kind = LedgerEntry.Kind.TRANSFER
    account = factory.SubFactory(AccountFactory)
    direction = LedgerEntry.Direction.CREDIT
    amount_minor = 100
    balance_after = 100
    currency = "AED"
