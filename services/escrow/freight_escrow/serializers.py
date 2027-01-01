from datetime import UTC
from uuid import UUID

from freight_platform.errors import PlatformError

from .models import SETTLEMENT_STATUSES, Account, Hold, LedgerEntry, Settlement

MAX_MINOR_AMOUNT = 2**63 - 1


def parse_topup_payload(data, *, max_amount_minor: int) -> int:
    if not isinstance(data, dict):
        raise PlatformError("VALIDATION_ERROR", "Invalid request body", 422)
    if set(data) != {"amountMinor"}:
        raise PlatformError(
            "VALIDATION_ERROR",
            "Request body must contain only amountMinor",
            422,
        )
    amount_minor = data.get("amountMinor")
    if type(amount_minor) is not int or not 1 <= amount_minor <= max_amount_minor:
        raise PlatformError(
            "VALIDATION_ERROR",
            f"amountMinor must be an integer between 1 and {max_amount_minor}",
            422,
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
        raise PlatformError("VALIDATION_ERROR", "Invalid request body", 422)
    if set(data) != {"loadId", "amountMinor"}:
        raise PlatformError(
            "VALIDATION_ERROR",
            "Request body must contain only loadId and amountMinor",
            422,
        )

    raw_load_id = data.get("loadId")
    if not isinstance(raw_load_id, str) or not raw_load_id.strip():
        raise PlatformError("VALIDATION_ERROR", "loadId must be a valid UUID", 422)
    try:
        load_id = UUID(raw_load_id)
    except ValueError:
        raise PlatformError("VALIDATION_ERROR", "loadId must be a valid UUID", 422) from None

    amount_minor = data.get("amountMinor")
    if type(amount_minor) is not int or not 1 <= amount_minor <= MAX_MINOR_AMOUNT:
        raise PlatformError("VALIDATION_ERROR", "amountMinor must be a positive integer", 422)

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
        "createdAt": _iso_utc(hold.created_at),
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


def serialize_ledger_summary(*, account_count: int, total_entries_minor: int) -> dict:
    return {
        "accountCount": int(account_count),
        "totalEntriesMinor": int(total_entries_minor),
    }


def _iso_utc(dt) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_settlement_list_params(
    query_params,
) -> tuple[str | None, UUID | None, str | int, str | None]:
    allowed = {"status", "loadId", "limit", "cursor"}
    unknown = set(query_params) - allowed
    if unknown:
        raise PlatformError("VALIDATION_ERROR", "Unsupported query parameter", 400)

    status_filter = None
    if "status" in query_params:
        raw_status = query_params.get("status")
        if not isinstance(raw_status, str) or raw_status not in SETTLEMENT_STATUSES:
            raise PlatformError("VALIDATION_ERROR", "Invalid settlement status", 400)
        status_filter = raw_status

    load_id_filter = None
    if "loadId" in query_params:
        load_id_filter = parse_uuid(query_params.get("loadId"), "loadId")

    limit = query_params.get("limit", 20)
    cursor = query_params.get("cursor") if "cursor" in query_params else None
    return status_filter, load_id_filter, limit, cursor


def serialize_settlement(settlement: Settlement, *, role: str) -> dict:
    data = {
        "settlementId": str(settlement.id),
        "loadId": str(settlement.load_id),
        "holdId": str(settlement.hold_id),
        "awardId": str(settlement.award_id),
        "shipperId": str(settlement.shipper_id),
        "truckOwnerId": str(settlement.truck_owner_id),
        "brokerId": str(settlement.broker_id) if settlement.broker_id is not None else None,
        "releaseTrigger": settlement.release_trigger,
        "status": settlement.status,
        "releasedAt": _iso_utc(settlement.released_at),
        "createdAt": _iso_utc(settlement.created_at),
    }
    if role in {"FINANCE_OFFICER", "SHIPPER"}:
        data.update(
            {
                "amountMinor": settlement.amount_minor,
                "commissionBps": settlement.commission_bps,
                "paidOwnerMinor": settlement.paid_owner_minor,
                "paidBrokerMinor": settlement.paid_broker_minor,
                "remainderMinor": settlement.remainder_minor,
            }
        )
    elif role == "TRUCK_OWNER":
        data["paidOwnerMinor"] = settlement.paid_owner_minor
    elif role == "BROKER":
        data["paidBrokerMinor"] = settlement.paid_broker_minor
    return data
