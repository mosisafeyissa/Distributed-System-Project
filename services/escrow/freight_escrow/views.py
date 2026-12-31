from freight_platform.audit import actor_identity, audit_action, audited, set_audit_resource
from freight_platform.authentication import BearerAuthentication
from freight_platform.idempotency import idempotent
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from .ledger import create_hold
from .serializers import parse_create_hold_payload, serialize_hold


def authorize_hold_create(request) -> bool:
    actor_id, role = actor_identity(request)
    return actor_id is not None and role == "SHIPPER"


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
