from unittest.mock import patch

import pytest

from apps.accounts.models import Account
from apps.transfers.services import initiate_transfer, process_transfer


@pytest.mark.django_db
def test_dev_endpoints_404_when_not_debug(client, settings):
    settings.DEBUG = False
    assert client.get("/playground/").status_code == 404
    assert client.post("/playground/api/bootstrap").status_code == 404
    assert client.post("/playground/api/reconcile").status_code == 404
    # DEBUG gate is outermost → any method 404s (no 405 that would disclose the endpoint exists).
    assert client.get("/playground/api/bootstrap").status_code == 404


@pytest.mark.django_db
def test_bootstrap_provisions_funded_accounts(client, settings):
    settings.DEBUG = True
    data = client.post("/playground/api/bootstrap?fund=500").json()
    assert data["token"]
    assert data["sender"]["balance_minor"] == 500
    assert data["receiver"]["balance_minor"] == 0


@pytest.mark.django_db
def test_transfer_detail_returns_full_picture(client, settings):
    settings.DEBUG = True
    b = client.post("/playground/api/bootstrap?fund=1000").json()
    sender = Account.objects.get(account_id=b["sender"]["account_id"])
    receiver = Account.objects.get(account_id=b["receiver"]["account_id"])
    t, _ = initiate_transfer(sender=sender, receiver=receiver, amount_minor=400,
                             currency="AED", idempotency_key="pg-k1", requester_id=sender.owner_id)
    process_transfer(str(t.public_id))
    detail = client.get(f"/playground/api/transfer/{t.public_id}").json()
    assert detail["transfer"]["status"] == "COMPLETED"
    assert len(detail["ledger"]) == 2
    assert {e["direction"] for e in detail["ledger"]} == {"DEBIT", "CREDIT"}
    assert "TransferCompleted" in [e["event_type"] for e in detail["events"]]


@pytest.mark.django_db
def test_dead_letter_then_replay_recovers(client, settings):
    settings.DEBUG = True
    # Dead-letter: the TransferRequested event fails to publish until the relay gives up (-> DEAD).
    d = client.post("/playground/api/dead-letter").json()
    assert d["event"]["status"] == "DEAD"
    assert d["event"]["attempts"] == d["max_attempts"]
    detail = client.get(f"/playground/api/transfer/{d['transfer_id']}").json()
    assert detail["transfer"]["status"] == "PENDING"  # stuck: worker never enqueued
    assert detail["ledger"] == []                      # nothing posted
    # Replay: DEAD -> PENDING, then a normal relay re-publishes it (delay patched -> no real broker/worker).
    with patch("apps.transfers.tasks.process_transfer_task.delay") as delay:
        rp = client.post("/playground/api/replay-dead").json()
    assert rp["reset"] >= 1 and rp["published"] >= 1
    delay.assert_called()  # the recovered TransferRequested was re-enqueued to the worker


@pytest.mark.django_db
def test_reconcile_endpoint_reports_ok(client, settings):
    settings.DEBUG = True
    assert client.post("/playground/api/reconcile").json()["ok"] is True
