"""Reusable DRF permissions."""

from rest_framework.exceptions import ParseError
from rest_framework.permissions import BasePermission


class IsAccountOwner(BasePermission):
    """Object-level: the request user must own the account (403 otherwise)."""

    message = "You do not own this account."

    def has_object_permission(self, request, view, obj):
        return obj.owner_id == request.user.id


class IsTransferParty(BasePermission):
    """Object-level: the request user must be the sender or receiver of the transfer (403 otherwise)."""

    message = "You are not a party to this transfer."

    def has_object_permission(self, request, view, obj):
        return request.user.id in (obj.sender.owner_id, obj.receiver.owner_id)


class HasIdempotencyKey(BasePermission):
    """Require the Idempotency-Key header. Raises 400 (bad_request), not 403: a missing required header
    is a malformed request, not an authorization failure - so we raise instead of returning False."""

    def has_permission(self, request, view):
        if not request.headers.get("Idempotency-Key"):
            raise ParseError("Idempotency-Key header is required.")
        return True
