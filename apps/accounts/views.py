from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound, ParseError, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.accounts.models import Account
from apps.ledger.models import LedgerEntry

LEDGER_PAGE = 50


def _account_or_404(account_id):
    account = Account.objects.filter(account_id=account_id).first()
    if account is None:
        raise NotFound(f"Account {account_id} not found.")
    return account


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def account_balance(request, account_id):
    account = _account_or_404(account_id)
    if account.owner_id != request.user.id:
        raise PermissionDenied("You do not own this account.")
    last = LedgerEntry.objects.filter(account=account).order_by("-id").first()
    return Response({
        "account_id": account.account_id,
        "balance_minor": last.balance_after if last else 0,
        "currency": account.currency,
        "status": account.status,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def account_ledger(request, account_id):
    account = _account_or_404(account_id)
    if account.owner_id != request.user.id:
        raise PermissionDenied("You do not own this account.")
    qs = LedgerEntry.objects.filter(account=account)
    cursor = request.query_params.get("cursor")
    if cursor:
        try:
            qs = qs.filter(id__lt=int(cursor))  # keyset: entries older than the cursor
        except ValueError:
            raise ParseError("Invalid cursor.")
    rows = list(qs.order_by("-id")[:LEDGER_PAGE + 1])  # fetch one extra to detect a next page
    has_more = len(rows) > LEDGER_PAGE
    rows = rows[:LEDGER_PAGE]
    return Response({
        "items": [
            {
                "direction": e.direction,
                "amount_minor": e.amount_minor,
                "currency": e.currency,
                "balance_after": e.balance_after,
                "reference": e.reference,
                "created_at": e.created_at.isoformat(),
            }
            for e in rows
        ],
        "next_cursor": rows[-1].id if has_more else None,
    })
