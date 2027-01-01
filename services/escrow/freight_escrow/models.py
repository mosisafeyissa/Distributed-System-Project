from uuid import uuid4

from django.db import models
from django.db.models import Q
from django.utils import timezone

ACCOUNT_KINDS = ("WALLET", "HOLD", "FAUCET")
HOLD_STATUSES = ("HELD", "RELEASED", "REFUNDED")
REFUND_REASONS = ("LOAD_CANCELLED", "HOLD_EXPIRED", "DELIVERY_FAILED", "MANUAL_REFUND")
SETTLEMENT_STATUSES = ("PENDING", "DISPUTED", "RELEASED", "REFUNDED")
RELEASE_TRIGGERS = ("SHIPPER_CONFIRM", "TIMEOUT", "MANUAL")
LEDGER_ENTRY_TYPES = (
    "TOPUP",
    "HOLD",
    "RELEASE_OWNER",
    "RELEASE_BROKER",
    "RELEASE_REMAINDER",
    "REFUND",
)
PAYOUT_REFUND_ENTRY_TYPES = (
    "RELEASE_OWNER",
    "RELEASE_BROKER",
    "RELEASE_REMAINDER",
    "REFUND",
)
CASE_STATUSES = ("OPEN", "RESOLVED_RELEASE", "RESOLVED_REFUND")
RECONCILIATION_RUN_STATUSES = ("RUNNING", "COMPLETED", "FAILED")
MISMATCH_KINDS = (
    "UNBALANCED_TXN",
    "BALANCE_DRIFT",
    "STATE_WITHOUT_ENTRIES",
    "ENTRIES_WITHOUT_STATE",
    "EVENT_NOT_PUBLISHED",
    "HOLD_MISSING_AT_MATCH",
    "CONFLICTING_DECISION",
)
MISMATCH_STATUSES = ("OPEN", "RESOLVED")


def default_commission_bps(broker_id) -> int:
    """Return the LLD conditional commission policy: 250 bps with broker, else 0."""
    return 250 if broker_id is not None else 0


class CurrencyField(models.CharField):
    """Store ISO-4217 currency codes as fixed CHAR(3) in PostgreSQL."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("max_length", 3)
        super().__init__(*args, **kwargs)

    def db_type(self, connection):
        if connection.vendor == "postgresql":
            return "char(3)"
        return super().db_type(connection)


class Account(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    kind = models.TextField()
    owner_id = models.UUIDField(null=True, db_index=True)
    currency = CurrencyField()
    balance_minor = models.BigIntegerField(null=True)
    version = models.BigIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "accounts"
        constraints = [
            models.CheckConstraint(
                condition=Q(kind__in=ACCOUNT_KINDS),
                name="accounts_kind_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind="WALLET", owner_id__isnull=False)
                    | (~Q(kind="WALLET") & Q(owner_id__isnull=True))
                ),
                name="accounts_owner_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind="FAUCET", balance_minor__isnull=True)
                    | (~Q(kind="FAUCET") & Q(balance_minor__isnull=False, balance_minor__gte=0))
                ),
                name="accounts_balance_valid",
            ),
            models.UniqueConstraint(
                fields=["owner_id"],
                condition=Q(kind="WALLET"),
                name="accounts_one_wallet_per_owner",
            ),
            models.UniqueConstraint(
                fields=["currency"],
                condition=Q(kind="FAUCET"),
                name="accounts_one_faucet_per_currency",
            ),
        ]


class Hold(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    load_id = models.UUIDField(unique=True)
    shipper_id = models.UUIDField(db_index=True)
    account = models.OneToOneField(Account, on_delete=models.PROTECT, db_column="account_id")
    amount_minor = models.BigIntegerField()
    currency = CurrencyField()
    status = models.TextField(default="HELD")
    refund_reason = models.TextField(null=True)
    expires_at = models.DateTimeField(null=True)
    matched_at = models.DateTimeField(null=True)
    closed_at = models.DateTimeField(null=True)
    version = models.BigIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "holds"
        constraints = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0),
                name="holds_amount_positive",
            ),
            models.CheckConstraint(
                condition=Q(status__in=HOLD_STATUSES),
                name="holds_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(refund_reason__isnull=True) | Q(refund_reason__in=REFUND_REASONS),
                name="holds_refund_reason_valid",
            ),
        ]


class Settlement(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    load_id = models.UUIDField(unique=True)
    hold = models.OneToOneField(Hold, on_delete=models.PROTECT, db_column="hold_id")
    award_id = models.UUIDField()
    shipper_id = models.UUIDField(db_index=True)
    truck_owner_id = models.UUIDField(db_index=True)
    broker_id = models.UUIDField(null=True)
    amount_minor = models.BigIntegerField()
    commission_bps = models.IntegerField()
    paid_owner_minor = models.BigIntegerField(null=True)
    paid_broker_minor = models.BigIntegerField(null=True)
    remainder_minor = models.BigIntegerField(null=True)
    release_trigger = models.TextField(null=True)
    status = models.TextField(default="PENDING")
    released_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "settlements"
        constraints = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0),
                name="settlements_amount_positive",
            ),
            models.CheckConstraint(
                condition=Q(commission_bps__gte=0, commission_bps__lte=2000),
                name="settlements_commission_bps_valid",
            ),
            models.CheckConstraint(
                condition=Q(status__in=SETTLEMENT_STATUSES),
                name="settlements_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(release_trigger__isnull=True)
                | Q(release_trigger__in=RELEASE_TRIGGERS),
                name="settlements_release_trigger_valid",
            ),
        ]


class LedgerEntry(models.Model):
    id = models.BigAutoField(primary_key=True)
    txn_id = models.UUIDField(db_index=True)
    account = models.ForeignKey(Account, on_delete=models.PROTECT, db_column="account_id")
    hold = models.ForeignKey(Hold, on_delete=models.PROTECT, null=True, db_column="hold_id")
    settlement = models.ForeignKey(
        Settlement, on_delete=models.PROTECT, null=True, db_column="settlement_id"
    )
    amount_minor = models.BigIntegerField()
    entry_type = models.TextField()
    correlation_id = models.TextField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ledger_entries"
        constraints = [
            models.CheckConstraint(
                condition=~Q(amount_minor=0),
                name="ledger_entries_amount_nonzero",
            ),
            models.CheckConstraint(
                condition=Q(entry_type__in=LEDGER_ENTRY_TYPES),
                name="ledger_entries_entry_type_valid",
            ),
            models.UniqueConstraint(
                fields=["hold", "entry_type"],
                condition=Q(entry_type__in=PAYOUT_REFUND_ENTRY_TYPES),
                name="ledger_unique_payout_per_hold",
            ),
        ]


class SettlementCase(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    settlement = models.ForeignKey(
        Settlement, on_delete=models.PROTECT, db_column="settlement_id"
    )
    opened_by = models.UUIDField()
    reason = models.TextField()
    status = models.TextField(default="OPEN")
    resolution_note = models.TextField(null=True)
    resolved_by = models.UUIDField(null=True)
    resolved_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "settlement_cases"
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=CASE_STATUSES),
                name="settlement_cases_status_valid",
            ),
        ]


class ReconciliationRun(models.Model):
    id = models.BigAutoField(primary_key=True)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True)
    status = models.TextField(default="RUNNING")
    checked_accounts = models.IntegerField(default=0)
    checked_txns = models.IntegerField(default=0)
    mismatches_found = models.IntegerField(default=0)

    class Meta:
        db_table = "reconciliation_runs"
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=RECONCILIATION_RUN_STATUSES),
                name="reconciliation_runs_status_valid",
            ),
        ]


class ReconciliationMismatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    run = models.ForeignKey(
        ReconciliationRun, on_delete=models.PROTECT, null=True, db_column="run_id"
    )
    kind = models.TextField()
    status = models.TextField(default="OPEN")
    load_id = models.UUIDField(null=True)
    settlement = models.ForeignKey(
        Settlement, on_delete=models.PROTECT, null=True, db_column="settlement_id"
    )
    hold = models.ForeignKey(Hold, on_delete=models.PROTECT, null=True, db_column="hold_id")
    account = models.ForeignKey(
        Account, on_delete=models.PROTECT, null=True, db_column="account_id"
    )
    txn_id = models.UUIDField(null=True)
    detail = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "reconciliation_mismatches"
        constraints = [
            models.CheckConstraint(
                condition=Q(kind__in=MISMATCH_KINDS),
                name="reconciliation_mismatches_kind_valid",
            ),
            models.CheckConstraint(
                condition=Q(status__in=MISMATCH_STATUSES),
                name="reconciliation_mismatches_status_valid",
            ),
            models.UniqueConstraint(
                fields=["kind", "settlement"],
                condition=Q(status="OPEN", settlement__isnull=False),
                name="reconcil_open_settlement_uniq",
            ),
            models.UniqueConstraint(
                fields=["kind", "hold"],
                condition=Q(status="OPEN", hold__isnull=False),
                name="reconcil_open_hold_uniq",
            ),
            models.UniqueConstraint(
                fields=["kind", "account"],
                condition=Q(status="OPEN", account__isnull=False),
                name="reconcil_open_account_uniq",
            ),
            models.UniqueConstraint(
                fields=["kind", "txn_id"],
                condition=Q(status="OPEN", txn_id__isnull=False),
                name="reconcil_open_txn_uniq",
            ),
        ]
