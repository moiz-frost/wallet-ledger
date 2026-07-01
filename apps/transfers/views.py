from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.exceptions import NotFound, ParseError, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.accounts.models import Account
from apps.common.throttling import TransfersRateThrottle
from apps.transfers.models import Transfer
from apps.transfers.serializers import TransferCreateSerializer, TransferSerializer
from apps.transfers.services import initiate_transfer


def _account_or_404(account_id):
    account = Account.objects.filter(account_id=account_id).first()
    if account is None:
        raise NotFound(f"Account {account_id} not found.")
    return account


@extend_schema(
    summary="Initiate a transfer",
    request=TransferCreateSerializer,
    parameters=[
        OpenApiParameter("Idempotency-Key", str, OpenApiParameter.HEADER, required=True,
                         description="Client-generated key; makes retries safe (replays return 200)."),
    ],
    responses={
        202: OpenApiResponse(description="Accepted — new transfer, processed asynchronously."),
        200: OpenApiResponse(description="Replay of a prior request with the same Idempotency-Key."),
        422: OpenApiResponse(description="Validation error or domain rule violation."),
        429: OpenApiResponse(description="Rate limited."),
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([TransfersRateThrottle])
def create_transfer(request):
    idempotency_key = request.headers.get("Idempotency-Key")
    if not idempotency_key:
        raise ParseError("Idempotency-Key header is required.")  # → 400 bad_request
    serializer = TransferCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)  # → 422 validation_error
    data = serializer.validated_data
    sender = _account_or_404(data["sender_account_id"])
    if sender.owner_id != request.user.id:
        raise PermissionDenied("You do not own the sender account.")
    receiver = _account_or_404(data["receiver_account_id"])
    transfer, created = initiate_transfer(
        sender=sender, receiver=receiver, amount_minor=data["amount_minor"],
        currency=data["currency"], idempotency_key=idempotency_key,
    )
    body = {"transfer_id": str(transfer.id), "status": transfer.status}
    return Response(body, status=status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK)


@extend_schema(summary="Get a transfer", responses={200: TransferSerializer})
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def transfer_detail(request, id):
    transfer = Transfer.objects.select_related("sender", "receiver").filter(id=id).first()
    if transfer is None:
        raise NotFound("Transfer not found.")
    if request.user.id not in (transfer.sender.owner_id, transfer.receiver.owner_id):
        raise PermissionDenied("You are not a party to this transfer.")
    return Response(TransferSerializer(transfer).data)
