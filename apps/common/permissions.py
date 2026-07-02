"""Reusable DRF object-level permissions."""

from rest_framework.permissions import BasePermission


class IsAccountOwner(BasePermission):
    """Object-level: the request user must own the account (403 otherwise)."""

    message = "You do not own this account."

    def has_object_permission(self, request, view, obj):
        return obj.owner_id == request.user.id
