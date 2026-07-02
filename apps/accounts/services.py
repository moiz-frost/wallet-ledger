"""Account business logic. Thin views call these; the worker never creates accounts."""

from django.db import IntegrityError, transaction

from apps.accounts.models import Account
from apps.accounts.validators import check_owner_matches_type
from apps.common.exceptions import ConflictError


def create_account(*, account_id, currency, owner_id=None, account_type=Account.Type.USER):
    """Create an account. Raises ConflictError if the public account_id is taken."""
    check_owner_matches_type(account_type=account_type, owner_id=owner_id)
    try:
        with transaction.atomic():  # savepoint: the unique race raises here without poisoning
            return Account.objects.create(
                account_id=account_id, currency=currency,
                account_type=account_type, owner_id=owner_id,
            )
    except IntegrityError:
        raise ConflictError(f"Account {account_id} already exists.", code="account_exists")
