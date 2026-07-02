"""Account business logic. Thin views call these; the worker never creates accounts."""

import uuid

from django.db import IntegrityError, transaction

from apps.accounts.models import Account
from apps.accounts.validators import check_owner_matches_type
from apps.common.exceptions import ConflictError


def create_account(*, currency, owner_id=None, account_type=Account.Type.USER):
    """Create an account with a server-generated public account_id (never client-supplied)."""
    check_owner_matches_type(account_type=account_type, owner_id=owner_id)
    account_id = f"acc_{uuid.uuid4().hex}"
    try:
        with transaction.atomic():  # savepoint so a (near-impossible) id collision doesn't poison the txn
            return Account.objects.create(
                account_id=account_id, currency=currency,
                account_type=account_type, owner_id=owner_id,
            )
    except IntegrityError:
        raise ConflictError("Account id collision, please retry.", code="account_id_collision")
