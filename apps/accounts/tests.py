import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.accounts.factories import AccountFactory
from apps.accounts.models import Account
from apps.accounts.validators import check_owner_matches_type
from apps.common.exceptions import RuleViolationError
from apps.ledger.factories import LedgerEntryFactory
from apps.ledger.models import LedgerEntry
from apps.ledger.services import post_double_entry


# --- model: structure only (thin, no self-validation) --------------------------

@pytest.mark.django_db
def test_create_user_account_with_owner():
    acct = AccountFactory()
    assert acct.account_type == Account.Type.USER
    assert acct.owner_id is not None
    assert acct.status == Account.Status.ACTIVE


@pytest.mark.django_db
def test_create_system_account_without_owner():
    acct = AccountFactory(system=True, account_id="external_clearing")
    assert acct.account_type == Account.Type.SYSTEM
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
# (uniqueness can't be model-safe under concurrency; currency match is cross-model) - see DESIGN.md §8.


# --- API: balance + ledger -----------------------------------------------------

@pytest.fixture
def api_user():
    return get_user_model().objects.create(username="acctester")


@pytest.fixture
def api_client(api_user):
    client = APIClient()
    client.force_authenticate(user=api_user)
    return client


def _fund(account, amount):
    system = AccountFactory(system=True, account_id=f"clearing_{account.account_id}")
    post_double_entry(reference="tp", kind=LedgerEntry.Kind.TOPUP,
                      debit_account=system, credit_account=account, amount_minor=amount)


@pytest.mark.django_db
def test_api_account_balance(api_client, api_user):
    account = AccountFactory(account_id="alice", owner=api_user)
    _fund(account, 500)
    resp = api_client.get("/api/v1/accounts/alice/balance/")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["account_id"] == "alice"
    assert data["balance_minor"] == 500
    assert data["currency"] == "AED"


@pytest.mark.django_db
def test_api_account_ledger(api_client, api_user):
    account = AccountFactory(account_id="bob", owner=api_user)
    _fund(account, 500)
    resp = api_client.get("/api/v1/accounts/bob/ledger/")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["next_cursor"] is None
    rows = data["items"]
    assert len(rows) == 1
    assert rows[0]["direction"] == "CREDIT"
    assert rows[0]["balance_after"] == 500
    assert rows[0]["reference"] == "tp"


@pytest.mark.django_db
def test_api_account_ledger_paginates(api_client, api_user, monkeypatch):
    from apps.accounts import views
    monkeypatch.setattr(views, "LEDGER_PAGE", 2)
    account = AccountFactory(account_id="dave", owner=api_user)
    for i in range(3):
        LedgerEntryFactory(account=account, reference=f"e{i}", direction=LedgerEntry.Direction.CREDIT,
                           amount_minor=10, balance_after=(i + 1) * 10)
    p1 = api_client.get("/api/v1/accounts/dave/ledger/").json()["data"]
    assert len(p1["items"]) == 2 and p1["next_cursor"] is not None
    p2 = api_client.get(f"/api/v1/accounts/dave/ledger/?cursor={p1['next_cursor']}").json()["data"]
    assert len(p2["items"]) == 1 and p2["next_cursor"] is None


@pytest.mark.django_db
def test_api_cannot_view_others_account(api_client):
    AccountFactory(account_id="carol")  # owned by someone else
    resp = api_client.get("/api/v1/accounts/carol/balance/")
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "forbidden"


@pytest.mark.django_db
def test_api_account_not_found_404(api_client):
    resp = api_client.get("/api/v1/accounts/nope/balance/")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


# --- API: create account -------------------------------------------------------

@pytest.mark.django_db
def test_api_create_account(api_client, api_user):
    resp = api_client.post("/api/v1/accounts/", {"account_id": "wallet-1", "currency": "AED"}, format="json")
    assert resp.status_code == 201
    data = resp.json()["data"]
    assert data["account_id"] == "wallet-1"
    assert data["status"] == "ACTIVE"
    acct = Account.objects.get(account_id="wallet-1")
    assert acct.owner_id == api_user.id
    assert acct.account_type == Account.Type.USER


@pytest.mark.django_db
def test_api_create_account_duplicate_id_409(api_client):
    AccountFactory(account_id="taken")
    resp = api_client.post("/api/v1/accounts/", {"account_id": "taken", "currency": "AED"}, format="json")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "account_exists"


@pytest.mark.django_db
def test_api_create_account_requires_auth():
    resp = APIClient().post("/api/v1/accounts/", {"account_id": "x", "currency": "AED"}, format="json")
    assert resp.status_code == 401


@pytest.mark.django_db
def test_api_create_account_normalizes_and_validates_currency(api_client):
    ok = api_client.post("/api/v1/accounts/", {"account_id": "cu1", "currency": "usd"}, format="json")
    assert ok.status_code == 201
    assert ok.json()["data"]["currency"] == "USD"  # normalized to uppercase
    bad = api_client.post("/api/v1/accounts/", {"account_id": "cu2", "currency": "xyz"}, format="json")
    assert bad.status_code == 422
