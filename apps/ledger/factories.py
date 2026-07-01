"""factory_boy factory for the ledger app (test-only; factory_boy is a dev dependency).

`LedgerEntryFactory()` builds a valid CREDIT posting and creates its own account via a
SubFactory. `transaction_id` is left to the model default (uuid7). Override any field per
test, e.g. `LedgerEntryFactory(amount_minor=250, direction=LedgerEntry.Direction.DEBIT)`.
"""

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
