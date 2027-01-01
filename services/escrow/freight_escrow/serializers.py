from datetime import UTC
from uuid import UUID

from freight_platform.errors import PlatformError

from .models import Account, Hold, LedgerEntry

MAX_MINOR_AMOUNT = 2**63 - 1


def parse_topup_payload(data, *, max_amount_minor: int) -> int:
    if not isinstance(data, dict):
        raise PlatformError("VALIDATION_ERROR", "Invalid request body", 400)
    if set(data) != {"amountMinor"}:
        raise PlatformError(
            "VALIDATION_ERROR",
            "Request body must contain only amountMinor",
            400,
        )
    amount_minor = data.get("amountMinor")
    if type(amount_minor) is not int or not 1 <= amount_minor <= max_amount_minor:
        raise PlatformError(
            "VALIDATION_ERROR",
            f"amountMinor must be an integer between 1 and {max_amount_minor}",
            400,
        )
    return amount_minor


def serialize_topup(wallet: Account, credit_entry: LedgerEntry) -> dict:
    return {
        "txnId": str(credit_entry.txn_id),
        "accountId": str(wallet.id),
        "ownerId": str(wallet.owner_id),
        "currency": wallet.currency,
        "amountMinor": credit_entry.amount_minor,
        "balanceMinor": wallet.balance_minor,
        "version": wallet.version,
        "createdAt": credit_entry.created_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }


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


def parse_uuid(value, field_name: str) -> UUID:
    if not isinstance(value, str) or not value.strip():
        raise PlatformError("VALIDATION_ERROR", f"{field_name} must be a valid UUID", 400)
    try:
        return UUID(value)
    except ValueError:
        raise PlatformError("VALIDATION_ERROR", f"{field_name} must be a valid UUID", 400) from None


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


def serialize_hold_read(hold: Hold) -> dict:
    return {
        "holdId": str(hold.id),
        "shipperId": str(hold.shipper_id),
        "amountMinor": hold.amount_minor,
        "status": hold.status,
    }


def serialize_wallet(wallet: Account) -> dict:
    return {
        "accountId": str(wallet.id),
        "ownerId": str(wallet.owner_id),
        "currency": wallet.currency,
        "balanceMinor": wallet.balance_minor,
        "version": wallet.version,
        "createdAt": wallet.created_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
