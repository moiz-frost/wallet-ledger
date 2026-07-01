"""factory_boy factories for the accounts app (test-only)."""

import factory
from django.contrib.auth import get_user_model

from apps.accounts.models import Account

User = get_user_model()


class UserFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = User

    username = factory.Sequence(lambda n: f"user{n}")


class AccountFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Account

    account_id = factory.Sequence(lambda n: f"acc_{n}")
    account_type = Account.Type.USER
    owner = factory.SubFactory(UserFactory)
    currency = "AED"

    class Params:
        # AccountFactory(system=True) -> a SYSTEM bookkeeping account with no owner.
        system = factory.Trait(
            account_type=Account.Type.SYSTEM,
            owner=None,
        )
