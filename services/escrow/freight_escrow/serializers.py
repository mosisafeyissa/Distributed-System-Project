from datetime import UTC
from uuid import UUID

from freight_platform.errors import PlatformError

from .models import Hold

MAX_MINOR_AMOUNT = 2**63 - 1


def parse_create_hold_payload(data) -> tuple[UUID, int]:
    if not isinstance(data, dict):
        raise PlatformError("VALIDATION_ERROR", "Invalid request body", 400)
    if set(data) != {"loadId", "amountMinor"}:
        raise PlatformError(
            "VALIDATION_ERROR",
            "Request body must contain only loadId and amountMinor",
            400,
        )

    raw_load_id = data.get("loadId")
    if not isinstance(raw_load_id, str) or not raw_load_id.strip():
        raise PlatformError("VALIDATION_ERROR", "loadId must be a valid UUID", 400)
    try:
        load_id = UUID(raw_load_id)
    except ValueError:
        raise PlatformError("VALIDATION_ERROR", "loadId must be a valid UUID", 400) from None

    amount_minor = data.get("amountMinor")
    if type(amount_minor) is not int or not 1 <= amount_minor <= MAX_MINOR_AMOUNT:
        raise PlatformError(
            "VALIDATION_ERROR", "amountMinor must be a positive integer", 400
        )

    return load_id, amount_minor


def serialize_hold(hold: Hold) -> dict:
    return {
        "holdId": str(hold.id),
        "loadId": str(hold.load_id),
        "shipperId": str(hold.shipper_id),
        "accountId": str(hold.account_id),
        "amountMinor": hold.amount_minor,
        "currency": hold.currency,
        "status": hold.status,
        "createdAt": hold.created_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
