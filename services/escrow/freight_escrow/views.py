from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from freight_platform.audit import actor_identity, audit_action, audited, set_audit_resource
from freight_platform.authentication import BearerAuthentication
from freight_platform.errors import PlatformError
from freight_platform.idempotency import idempotent
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from .ledger import create_hold, topup_wallet
from .serializers import (
    parse_create_hold_payload,
    parse_topup_payload,
    serialize_hold,
    serialize_topup,
)

TOPUP_ALLOWED_ROLES = frozenset({"SHIPPER", "TRUCK_OWNER", "BROKER"})


def authorize_hold_create(request) -> bool:
    actor_id, role = actor_identity(request)
    return actor_id is not None and role == "SHIPPER"


def authorize_wallet_topup(request) -> bool:
    if not getattr(settings, "ALLOW_SYNTHETIC_TOPUP", False) or (
        getattr(settings, "FREIGHT_ENV", "development") != "lab"
    ):
        raise PlatformError("SYNTHETIC_TOPUP_DISABLED", "Synthetic top-up is disabled", 403)
    max_amount = getattr(settings, "ESCROW_MAX_TOPUP_MINOR", None)
    if type(max_amount) is not int or max_amount < 1:
        raise ImproperlyConfigured(
            "ESCROW_MAX_TOPUP_MINOR must be a positive integer when synthetic top-up is enabled"
        )
    actor_id, role = actor_identity(request)
    return actor_id is not None and role in TOPUP_ALLOWED_ROLES


@audit_action("HOLD_CREATE", "hold")
class HoldCreateView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    @idempotent(authorize=authorize_hold_create)
    @audited
    def post(self, request):
        shipper_id, _ = actor_identity(request)
        load_id, amount_minor = parse_create_hold_payload(request.data)
        hold = create_hold(shipper_id=shipper_id, load_id=load_id, amount_minor=amount_minor)
        set_audit_resource(request, hold.id)
        return Response(serialize_hold(hold), status=201)


@audit_action("WALLET_TOPUP", "account")
class WalletTopupView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    @idempotent(authorize=authorize_wallet_topup)
    @audited
    def post(self, request):
        owner_id, _ = actor_identity(request)
        max_amount = settings.ESCROW_MAX_TOPUP_MINOR
        amount_minor = parse_topup_payload(request.data, max_amount_minor=max_amount)
        wallet, credit_entry = topup_wallet(owner_id=owner_id, amount_minor=amount_minor)
        set_audit_resource(request, wallet.id)
        return Response(serialize_topup(wallet, credit_entry), status=201)
