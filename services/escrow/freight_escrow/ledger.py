from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, connections, transaction
from django.utils import timezone
from freight_platform.correlation import get_correlation_id
from freight_platform.errors import PlatformError

from .models import Account, Hold, LedgerEntry

TOPUP_CURRENCY = "ETB"


def get_or_create_wallet(owner_id: UUID, *, lock: bool = False) -> Account:
    """Race-safely retrieve or create a user's ETB WALLET account."""
    with connections["default"].cursor() as cursor:
        cursor.execute(
            "INSERT INTO accounts "
            "(id, kind, owner_id, currency, balance_minor, version, created_at) "
            "VALUES (%s, 'WALLET', %s, %s, 0, 1, CURRENT_TIMESTAMP) "
            "ON CONFLICT (owner_id) WHERE kind = 'WALLET' DO NOTHING",
            [str(uuid4()), str(owner_id), TOPUP_CURRENCY],
        )
    queryset = Account.objects.select_for_update() if lock else Account.objects
    wallet = queryset.get(kind="WALLET", owner_id=owner_id)
    if wallet.currency != TOPUP_CURRENCY:
        raise PlatformError("CURRENCY_MISMATCH", "Wallet currency must be ETB", 409)
    return wallet


def topup_wallet(*, owner_id: UUID, amount_minor: int) -> tuple[Account, LedgerEntry]:
    """Atomically credit a user's ETB WALLET from the ETB FAUCET without locking FAUCET."""
    wallet = get_or_create_wallet(owner_id, lock=True)

    with connections["default"].cursor() as cursor:
        cursor.execute(
            "INSERT INTO accounts "
            "(id, kind, owner_id, currency, balance_minor, version, created_at) "
            "VALUES (%s, 'FAUCET', NULL, %s, NULL, 1, CURRENT_TIMESTAMP) "
            "ON CONFLICT (currency) WHERE kind = 'FAUCET' DO NOTHING",
            [str(uuid4()), TOPUP_CURRENCY],
        )
    faucet = Account.objects.get(kind="FAUCET", currency=TOPUP_CURRENCY)

    wallet.balance_minor += amount_minor
    wallet.version += 1
    wallet.save(update_fields=["balance_minor", "version"])

    txn_id = uuid4()
    correlation_id = get_correlation_id() or str(uuid4())
    entries = LedgerEntry.objects.bulk_create(
        [
            LedgerEntry(
                txn_id=txn_id,
                account=faucet,
                amount_minor=-amount_minor,
                entry_type="TOPUP",
                correlation_id=correlation_id,
            ),
            LedgerEntry(
                txn_id=txn_id,
                account=wallet,
                amount_minor=amount_minor,
                entry_type="TOPUP",
                correlation_id=correlation_id,
            ),
        ]
    )
    return wallet, entries[1]


def create_hold(*, shipper_id: UUID, load_id: UUID, amount_minor: int) -> Hold:
    """Atomically reserve funds from a shipper's WALLET into a new HOLD account."""
    ttl_seconds = getattr(settings, "ESCROW_HOLD_TTL_SECONDS", 86400)
    if type(ttl_seconds) is not int or ttl_seconds < 1:
        raise ImproperlyConfigured("ESCROW_HOLD_TTL_SECONDS must be a positive integer")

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
        owner_id=None,
        currency=wallet.currency,
        balance_minor=amount_minor,
    )

    created_at = timezone.now()
    expires_at = created_at + timedelta(seconds=ttl_seconds)
    try:
        with transaction.atomic():
            hold = Hold.objects.create(
                load_id=load_id,
                shipper_id=shipper_id,
                account=hold_account,
                amount_minor=amount_minor,
                currency=wallet.currency,
                status="HELD",
                created_at=created_at,
                expires_at=expires_at,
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
