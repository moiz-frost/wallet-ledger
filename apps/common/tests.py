import json

import pytest
from django.urls import reverse
from rest_framework import exceptions as drf_exceptions

from apps.common.exceptions import InsufficientFundsError, RuleViolationError, exception_handler
from apps.common.renderers import EnvelopeJSONRenderer


@pytest.mark.django_db
def test_healthz_ok(client):
    """The scaffold boots and can reach Postgres."""
    resp = client.get(reverse("common:healthz"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] is True


# --- exception handler → {"error": {...}} envelope -----------------------------

def test_domain_error_maps_to_envelope():
    resp = exception_handler(InsufficientFundsError(), {})
    assert resp.status_code == 422
    assert resp.data == {"error": {"code": "insufficient_funds", "message": "Insufficient funds."}}


def test_domain_error_custom_message_and_details():
    resp = exception_handler(
        InsufficientFundsError("short by 500", details={"shortfall_minor": 500}), {}
    )
    assert resp.status_code == 422
    assert resp.data["error"] == {
        "code": "insufficient_funds",
        "message": "short by 500",
        "details": {"shortfall_minor": 500},
    }


def test_rule_violation_error_maps_to_422():
    # Validators raise RuleViolationError; it flows through the DomainError branch.
    resp = exception_handler(RuleViolationError("amount_minor must be greater than 0."), {})
    assert resp.status_code == 422
    assert resp.data["error"]["code"] == "rule_violation"
    assert resp.data["error"]["message"] == "amount_minor must be greater than 0."


def test_drf_validation_error_is_422_with_details():
    exc = drf_exceptions.ValidationError({"amount_minor": ["must be > 0"]})
    resp = exception_handler(exc, {})
    assert resp.status_code == 422
    assert resp.data["error"]["code"] == "validation_error"
    assert resp.data["error"]["details"] == {"amount_minor": ["must be > 0"]}


def test_drf_not_authenticated_is_401():
    resp = exception_handler(drf_exceptions.NotAuthenticated(), {})
    assert resp.status_code == 401
    assert resp.data["error"]["code"] == "unauthorized"


def test_drf_permission_denied_is_403():
    resp = exception_handler(drf_exceptions.PermissionDenied(), {})
    assert resp.status_code == 403
    assert resp.data["error"]["code"] == "forbidden"


def test_throttled_preserves_retry_after_header():
    resp = exception_handler(drf_exceptions.Throttled(wait=30), {})
    assert resp.status_code == 429
    assert resp.data["error"]["code"] == "rate_limited"
    assert resp["Retry-After"] == "30"  # header DRF set must survive the envelope


# --- envelope renderer → {"data": ...} on success ------------------------------

def _render(data, status_code):
    class _Resp:
        pass

    resp = _Resp()
    resp.status_code = status_code
    rendered = EnvelopeJSONRenderer().render(data, renderer_context={"response": resp})
    return json.loads(rendered)


def test_renderer_wraps_success_in_data():
    assert _render({"transfer_id": "txf_1"}, 200) == {"data": {"transfer_id": "txf_1"}}


def test_renderer_passes_through_error_envelope():
    err = {"error": {"code": "not_found", "message": "Account not found."}}
    assert _render(err, 404) == err


# --- observability: correlation id ---------------------------------------------

@pytest.mark.django_db
def test_correlation_id_returned_on_response(client):
    resp = client.get(reverse("common:healthz"))
    assert resp["X-Request-ID"]


@pytest.mark.django_db
def test_correlation_id_echoes_client_value(client):
    resp = client.get(reverse("common:healthz"), HTTP_X_REQUEST_ID="cid-from-client")
    assert resp["X-Request-ID"] == "cid-from-client"


def test_correlation_filter_injects_current_id():
    import logging

    from apps.common.observability import CorrelationIdFilter, set_correlation_id

    set_correlation_id("abc123")
    record = logging.LogRecord("x", logging.INFO, "f", 1, "msg", None, None)
    assert CorrelationIdFilter().filter(record) is True
    assert record.correlation_id == "abc123"
