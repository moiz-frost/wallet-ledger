"""Account business logic. Thin views call these; the worker never creates accounts."""

from apps.accounts.models import Account
from apps.accounts.validators import check_owner_matches_type


def create_account(*, currency, owner_id=None, account_type=Account.Type.USER):
    """Create an account. The public account_id is server-generated (UUIDv7) by the model default."""
    check_owner_matches_type(account_type=account_type, owner_id=owner_id)
    return Account.objects.create(currency=currency, account_type=account_type, owner_id=owner_id)
