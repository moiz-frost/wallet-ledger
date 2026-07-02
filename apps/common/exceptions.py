"""Domain exceptions + the central DRF exception handler → {"error": {...}} envelope."""

import logging

from rest_framework import exceptions as drf_exceptions
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

logger = logging.getLogger(__name__)


class DomainError(Exception):
    """Base for business-rule violations. Subclasses set ``code`` + ``status_code``."""

    code = "internal_error"
    status_code = 500
    message = "An unexpected error occurred."

    def __init__(self, message=None, *, details=None, code=None):
        self.message = message or self.message
        self.details = details
        if code:
            self.code = code
        super().__init__(self.message)


class InsufficientFundsError(DomainError):
    code = "insufficient_funds"
    status_code = 422
    message = "Insufficient funds."


class ConflictError(DomainError):
    """409 - a uniqueness/idempotency conflict (pass a specific ``code`` per call site)."""

    code = "conflict"
    status_code = 409
    message = "Conflict."


class AuthorizationError(DomainError):
    """403 - the caller is authenticated but not permitted (e.g. not the sender's owner)."""

    code = "forbidden"
    status_code = 403
    message = "You are not permitted to perform this action."


class RuleViolationError(DomainError):
    """Shared 422 for business-rule violations (amount, owner↔type, currency, …)."""

    code = "rule_violation"
    status_code = 422
    message = "Business rule violated."


# Add DomainError subclasses as features land; auth/not-found reuse DRF built-ins (mapped below).


# DRF exception class -> (code, http status). ValidationError is handled separately.
_DRF_MAP = {
    drf_exceptions.NotAuthenticated: ("unauthorized", 401),
    drf_exceptions.AuthenticationFailed: ("unauthorized", 401),
    drf_exceptions.PermissionDenied: ("forbidden", 403),
    drf_exceptions.NotFound: ("not_found", 404),
    drf_exceptions.MethodNotAllowed: ("method_not_allowed", 405),
    drf_exceptions.NotAcceptable: ("not_acceptable", 406),
    drf_exceptions.UnsupportedMediaType: ("unsupported_media_type", 415),
    drf_exceptions.Throttled: ("rate_limited", 429),
    drf_exceptions.ParseError: ("bad_request", 400),
}


def _envelope(code, message, status_code, details=None):
    error = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return Response({"error": error}, status=status_code)


def exception_handler(exc, context):
    """Map every exception to the standard ``{"error": {...}}`` envelope."""
    if isinstance(exc, DomainError):
        return _envelope(exc.code, exc.message, exc.status_code, exc.details)

    if isinstance(exc, drf_exceptions.ValidationError):
        # Request-shape errors (serializers): 422 with the structured detail (per §15).
        return _envelope("validation_error", "Validation failed.", 422, details=exc.detail)

    response = drf_exception_handler(exc, context)
    if response is None:
        # Truly unexpected (a bug): log it and still return a clean 500 envelope.
        logger.exception("Unhandled exception in API request", exc_info=exc)
        return _envelope("internal_error", "Internal server error.", 500)

    code, status_code = _DRF_MAP.get(type(exc), ("error", response.status_code))
    detail = response.data
    message = detail.get("detail") if isinstance(detail, dict) and "detail" in detail else None
    env = _envelope(code, str(message) if message else "Request failed.", status_code)
    # Preserve the protocol headers DRF set: WWW-Authenticate (401), Retry-After (429).
    for header in ("WWW-Authenticate", "Retry-After"):
        if header in response:
            env[header] = response[header]
    return env
