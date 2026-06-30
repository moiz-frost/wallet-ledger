import pytest
from django.contrib.auth import get_user_model

from apps.accounts.models import Account
from apps.accounts.validators import check_owner_matches_type
from apps.common.exceptions import RuleViolationError

User = get_user_model()


# --- model: structure only (thin, no self-validation) --------------------------

@pytest.mark.django_db
def test_create_user_account_with_owner():
    user = User.objects.create_user("alice", password="x")
    acct = Account.objects.create(account_id="acc_alice", owner=user, currency="AED")
    assert acct.account_type == Account.Type.USER
    assert acct.status == Account.Status.ACTIVE


@pytest.mark.django_db
def test_create_system_account_without_owner():
    acct = Account.objects.create(
        account_id="external_clearing", account_type=Account.Type.SYSTEM, currency="AED"
    )
    assert acct.owner_id is None


# --- validators: pure, no DB ---------------------------------------------------

def test_user_account_requires_owner():
    with pytest.raises(RuleViolationError):
        check_owner_matches_type(account_type=Account.Type.USER, owner_id=None)


def test_system_account_rejects_owner():
    with pytest.raises(RuleViolationError):
        check_owner_matches_type(account_type=Account.Type.SYSTEM, owner_id=42)


def test_valid_owner_type_pairings_pass():
    # Neither should raise.
    check_owner_matches_type(account_type=Account.Type.USER, owner_id=1)
    check_owner_matches_type(account_type=Account.Type.SYSTEM, owner_id=None)


# Note: unique account_id and currency match are enforced in the accounts/transfer services
# (uniqueness can't be model-safe under concurrency; currency match is cross-model) — see DESIGN.md §8.
