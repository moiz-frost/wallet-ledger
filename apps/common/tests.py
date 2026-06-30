import pytest
from django.urls import reverse


@pytest.mark.django_db
def test_healthz_ok(client):
    """The scaffold boots and can reach Postgres."""
    resp = client.get(reverse("common:healthz"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] is True
