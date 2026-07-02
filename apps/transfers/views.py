from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.api_helpers import account_or_404
from apps.common.permissions import HasIdempotencyKey, IsTransferParty
from apps.common.throttling import TransfersRateThrottle
from apps.transfers.models import Transfer
from apps.transfers.serializers import TransferCreateSerializer, TransferSerializer
from apps.transfers.services import initiate_transfer


@extend_schema(
    summary="Initiate a transfer",
    request=TransferCreateSerializer,
    parameters=[
        OpenApiParameter("Idempotency-Key", str, OpenApiParameter.HEADER, required=True,
                         description="Client-generated key; makes retries safe (replays return 200)."),
    ],
    responses={
        202: OpenApiResponse(description="Accepted - new transfer, processed asynchronously."),
        200: OpenApiResponse(description="Replay of a prior request with the same Idempotency-Key."),
        422: OpenApiResponse(description="Validation error or domain rule violation."),
        429: OpenApiResponse(description="Rate limited."),
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasIdempotencyKey])  # HasIdempotencyKey -> 400 if header missing
@throttle_classes([TransfersRateThrottle])
def create_transfer(request):
    idempotency_key = request.headers.get("Idempotency-Key")  # presence guaranteed by HasIdempotencyKey
    serializer = TransferCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)  # → 422 validation_error
    data = serializer.validated_data
    sender = account_or_404(data["sender_account_id"])
    receiver = account_or_404(data["receiver_account_id"])
    transfer, created = initiate_transfer(  # service enforces sender-ownership → 403
        sender=sender, receiver=receiver, amount_minor=data["amount_minor"],
        currency=data["currency"], idempotency_key=idempotency_key, requester_id=request.user.id,
    )
    body = {"transfer_id": str(transfer.public_id), "status": transfer.status}
    return Response(body, status=status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK)


class TransferDetailView(APIView):
    """Get a transfer. The caller must be a party to it (sender or receiver), enforced by IsTransferParty."""

    permission_classes = [IsAuthenticated, IsTransferParty]

    @extend_schema(summary="Get a transfer", responses={200: TransferSerializer})
    def get(self, request, public_id):
        transfer = Transfer.objects.select_related("sender", "receiver").filter(public_id=public_id).first()
        if transfer is None:
            raise NotFound("Transfer not found.")           # 404 before the party check
        self.check_object_permissions(request, transfer)    # 403 via IsTransferParty
        return Response(TransferSerializer(transfer).data)
