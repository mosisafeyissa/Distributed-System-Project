from uuid import UUID, uuid4

from django.db import IntegrityError, transaction
from freight_platform.correlation import get_correlation_id
from freight_platform.errors import PlatformError

from .models import Account, Hold, LedgerEntry


def create_hold(*, shipper_id: UUID, load_id: UUID, amount_minor: int) -> Hold:
    """Atomically reserve funds from a shipper's WALLET into a new HOLD account."""
    if Hold.objects.filter(load_id=load_id).exists():
        raise PlatformError("HOLD_EXISTS", "Hold already exists for this load", 409)

    wallet = (
        Account.objects.select_for_update()
        .filter(kind="WALLET", owner_id=shipper_id)
        .first()
    )
    if wallet is None or wallet.balance_minor is None or wallet.balance_minor < amount_minor:
        raise PlatformError("INSUFFICIENT_FUNDS", "Insufficient wallet balance", 409)

    wallet.balance_minor -= amount_minor
    wallet.version += 1
    wallet.save(update_fields=["balance_minor", "version"])

    hold_account = Account.objects.create(
        kind="HOLD",
        owner_id=shipper_id,
        currency=wallet.currency,
        balance_minor=amount_minor,
    )

    try:
        with transaction.atomic():
            hold = Hold.objects.create(
                load_id=load_id,
                shipper_id=shipper_id,
                account=hold_account,
                amount_minor=amount_minor,
                currency=wallet.currency,
                status="HELD",
            )
    except IntegrityError as exc:
        if Hold.objects.filter(load_id=load_id).exists():
            raise PlatformError("HOLD_EXISTS", "Hold already exists for this load", 409) from exc
        raise

    txn_id = uuid4()
    correlation_id = get_correlation_id() or str(uuid4())
    LedgerEntry.objects.bulk_create(
        [
            LedgerEntry(
                txn_id=txn_id,
                account=wallet,
                hold=hold,
                amount_minor=-amount_minor,
                entry_type="HOLD",
                correlation_id=correlation_id,
            ),
            LedgerEntry(
                txn_id=txn_id,
                account=hold_account,
                hold=hold,
                amount_minor=amount_minor,
                entry_type="HOLD",
                correlation_id=correlation_id,
            ),
        ]
    )
    return hold
