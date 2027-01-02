from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.models import BigIntegerField, Q, Sum
from django.db.models.functions import Coalesce
from freight_platform.audit import actor_identity, audit_action, audited, set_audit_resource
from freight_platform.authentication import BearerAuthentication
from freight_platform.errors import PlatformError
from freight_platform.idempotency import idempotent
from freight_platform.listeners import INTERNAL_AUDIENCE
from freight_platform.pagination import paginate
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from .ledger import create_hold, get_or_create_wallet, topup_wallet
from .listeners import _allowed_internal_callers
from .models import Account, Hold, LedgerEntry, Settlement
from .serializers import (
    parse_create_hold_payload,
    parse_settlement_list_params,
    parse_topup_payload,
    parse_uuid,
    serialize_hold,
    serialize_hold_read,
    serialize_ledger_summary,
    serialize_settlement,
    serialize_topup,
    serialize_wallet,
)

TOPUP_ALLOWED_ROLES = frozenset({"SHIPPER", "TRUCK_OWNER", "BROKER"})
HOLD_READ_ALLOWED_ROLES = frozenset({"SHIPPER", "FINANCE_OFFICER"})
SETTLEMENT_LIST_ALLOWED_ROLES = frozenset({"FINANCE_OFFICER", "SHIPPER", "TRUCK_OWNER", "BROKER"})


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


def _get_authorized_hold(request, **lookup) -> Hold:
    actor_id, role = actor_identity(request)
    if actor_id is None or role not in HOLD_READ_ALLOWED_ROLES:
        raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)
    filters = dict(lookup)
    if role == "SHIPPER":
        filters["shipper_id"] = actor_id
    hold = Hold.objects.filter(**filters).first()
    if hold is None:
        raise PlatformError("HOLD_NOT_FOUND", "Hold not found", 404)
    return hold


@audit_action("HOLD_CREATE", "hold")
class HoldCreateView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    def get(self, request):
        load_id = parse_uuid(request.query_params.get("loadId"), "loadId")
        hold = _get_authorized_hold(request, load_id=load_id)
        return Response(serialize_hold_read(hold), status=200)

    @idempotent(authorize=authorize_hold_create)
    @audited
    def post(self, request):
        shipper_id, _ = actor_identity(request)
        load_id, amount_minor = parse_create_hold_payload(request.data)
        hold = create_hold(shipper_id=shipper_id, load_id=load_id, amount_minor=amount_minor)
        set_audit_resource(request, hold.id)
        return Response(serialize_hold(hold), status=201)


class HoldDetailView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    def get(self, request, hold_id: str):
        parsed_hold_id = parse_uuid(hold_id, "holdId")
        hold = _get_authorized_hold(request, pk=parsed_hold_id)
        return Response(serialize_hold_read(hold), status=200)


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


class WalletDetailView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    def get(self, request):
        actor_id, role = actor_identity(request)
        if actor_id is None or role not in TOPUP_ALLOWED_ROLES:
            raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)
        wallet = get_or_create_wallet(actor_id, lock=False)
        return Response(serialize_wallet(wallet), status=200)


class SettlementListView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    def get(self, request):
        actor_id, role = actor_identity(request)
        if actor_id is None or role not in SETTLEMENT_LIST_ALLOWED_ROLES:
            raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)

        status_filter, load_id_filter, limit, cursor = parse_settlement_list_params(
            request.query_params
        )

        if role == "FINANCE_OFFICER":
            queryset = Settlement.objects.all()
        else:
            queryset = Settlement.objects.filter(
                Q(shipper_id=actor_id) | Q(truck_owner_id=actor_id) | Q(broker_id=actor_id)
            )

        if status_filter is not None:
            queryset = queryset.filter(status=status_filter)
        if load_id_filter is not None:
            queryset = queryset.filter(load_id=load_id_filter)

        page = paginate(
            queryset,
            limit=limit,
            cursor=cursor,
            serialize=lambda item: serialize_settlement(item, role=role),
        )
        return Response(page, status=200)


class SettlementDetailView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    def get(self, request, settlement_id: str):
        actor_id, role = actor_identity(request)
        if actor_id is None or role not in SETTLEMENT_LIST_ALLOWED_ROLES:
            raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)

        parsed_id = parse_uuid(settlement_id, "settlementId")
        filters = {"pk": parsed_id}
        if role == "SHIPPER":
            filters["shipper_id"] = actor_id
        elif role == "TRUCK_OWNER":
            filters["truck_owner_id"] = actor_id
        elif role == "BROKER":
            filters["broker_id"] = actor_id

        settlement = Settlement.objects.filter(**filters).first()
        if settlement is None:
            raise PlatformError("SETTLEMENT_NOT_FOUND", "Settlement not found", 404)
        return Response(serialize_settlement(settlement, role=role), status=200)


class LedgerSummaryView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    def get(self, request):
        actor_id, role = actor_identity(request)
        if actor_id is None or role != "FINANCE_OFFICER":
            raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)
        account_count = Account.objects.count()
        total_entries_minor = LedgerEntry.objects.aggregate(
            total=Coalesce(Sum("amount_minor"), 0, output_field=BigIntegerField())
        )["total"]
        return Response(
            serialize_ledger_summary(
                account_count=account_count,
                total_entries_minor=total_entries_minor,
            ),
            status=200,
        )


class InternalHoldLookupView(APIView):
    authentication_classes = []
    permission_classes = []
    renderer_classes = [JSONRenderer]

    def get(self, request):
        raw_request = getattr(request, "_request", request)
        claims = getattr(raw_request, "token_claims", None)
        if not isinstance(claims, dict) or claims.get("aud") != INTERNAL_AUDIENCE:
            raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
        if (
            claims.get("roles") != ["SERVICE"]
            or claims.get("sub") not in _allowed_internal_callers()
        ):
            raise PlatformError(
                "FORBIDDEN",
                "Caller is not authorized for this internal operation",
                403,
            )
        load_id = parse_uuid(request.query_params.get("loadId"), "loadId")
        hold = Hold.objects.filter(load_id=load_id).first()
        if hold is None:
            raise PlatformError("HOLD_NOT_FOUND", "Hold not found", 404)
        return Response(serialize_hold_read(hold), status=200)
