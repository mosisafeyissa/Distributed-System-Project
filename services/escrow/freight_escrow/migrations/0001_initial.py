import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

import freight_escrow.models

ZERO_SUM_TRIGGER_SQL = """
CREATE OR REPLACE FUNCTION check_ledger_txn_balanced()
RETURNS TRIGGER AS $$
DECLARE
    txn_sum BIGINT;
BEGIN
    SELECT COALESCE(SUM(amount_minor), 0)
      INTO txn_sum
      FROM ledger_entries
     WHERE txn_id = NEW.txn_id;
    IF txn_sum <> 0 THEN
        RAISE EXCEPTION 'Unbalanced ledger transaction % (sum=%)', NEW.txn_id, txn_sum
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE CONSTRAINT TRIGGER ledger_entries_zero_sum_trigger
AFTER INSERT ON ledger_entries
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
EXECUTE FUNCTION check_ledger_txn_balanced();
"""

DROP_ZERO_SUM_TRIGGER_SQL = """
DROP TRIGGER IF EXISTS ledger_entries_zero_sum_trigger ON ledger_entries;
DROP FUNCTION IF EXISTS check_ledger_txn_balanced();
"""


class Migration(migrations.Migration):
    initial = True

    dependencies = [("freight_platform", "0002_forward_only")]

    operations = [
        migrations.CreateModel(
            name="Account",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("kind", models.TextField()),
                ("owner_id", models.UUIDField(db_index=True, null=True)),
                ("currency", freight_escrow.models.CurrencyField(max_length=3)),
                ("balance_minor", models.BigIntegerField(null=True)),
                ("version", models.BigIntegerField(default=1)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={"db_table": "accounts"},
        ),
        migrations.CreateModel(
            name="ReconciliationRun",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("started_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("finished_at", models.DateTimeField(null=True)),
                ("status", models.TextField(default="RUNNING")),
                ("checked_accounts", models.IntegerField(default=0)),
                ("checked_txns", models.IntegerField(default=0)),
                ("mismatches_found", models.IntegerField(default=0)),
            ],
            options={"db_table": "reconciliation_runs"},
        ),
        migrations.CreateModel(
            name="Hold",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("load_id", models.UUIDField(unique=True)),
                ("shipper_id", models.UUIDField(db_index=True)),
                ("amount_minor", models.BigIntegerField()),
                ("currency", freight_escrow.models.CurrencyField(max_length=3)),
                ("status", models.TextField(default="HELD")),
                ("refund_reason", models.TextField(null=True)),
                ("expires_at", models.DateTimeField(null=True)),
                ("matched_at", models.DateTimeField(null=True)),
                ("closed_at", models.DateTimeField(null=True)),
                ("version", models.BigIntegerField(default=1)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "account",
                    models.OneToOneField(
                        db_column="account_id",
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.account",
                    ),
                ),
            ],
            options={"db_table": "holds"},
        ),
        migrations.CreateModel(
            name="Settlement",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("load_id", models.UUIDField(unique=True)),
                ("award_id", models.UUIDField()),
                ("shipper_id", models.UUIDField(db_index=True)),
                ("truck_owner_id", models.UUIDField(db_index=True)),
                ("broker_id", models.UUIDField(null=True)),
                ("amount_minor", models.BigIntegerField()),
                ("commission_bps", models.IntegerField()),
                ("paid_owner_minor", models.BigIntegerField(null=True)),
                ("paid_broker_minor", models.BigIntegerField(null=True)),
                ("remainder_minor", models.BigIntegerField(null=True)),
                ("release_trigger", models.TextField(null=True)),
                ("status", models.TextField(default="PENDING")),
                ("released_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "hold",
                    models.OneToOneField(
                        db_column="hold_id",
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.hold",
                    ),
                ),
            ],
            options={"db_table": "settlements"},
        ),
        migrations.CreateModel(
            name="SettlementCase",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("opened_by", models.UUIDField()),
                ("reason", models.TextField()),
                ("status", models.TextField(default="OPEN")),
                ("resolution_note", models.TextField(null=True)),
                ("resolved_by", models.UUIDField(null=True)),
                ("resolved_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "settlement",
                    models.ForeignKey(
                        db_column="settlement_id",
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.settlement",
                    ),
                ),
            ],
            options={"db_table": "settlement_cases"},
        ),
        migrations.CreateModel(
            name="LedgerEntry",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("txn_id", models.UUIDField(db_index=True)),
                ("amount_minor", models.BigIntegerField()),
                ("entry_type", models.TextField()),
                ("correlation_id", models.TextField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "account",
                    models.ForeignKey(
                        db_column="account_id",
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.account",
                    ),
                ),
                (
                    "hold",
                    models.ForeignKey(
                        db_column="hold_id",
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.hold",
                    ),
                ),
                (
                    "settlement",
                    models.ForeignKey(
                        db_column="settlement_id",
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.settlement",
                    ),
                ),
            ],
            options={"db_table": "ledger_entries"},
        ),
        migrations.CreateModel(
            name="ReconciliationMismatch",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("kind", models.TextField()),
                ("status", models.TextField(default="OPEN")),
                ("load_id", models.UUIDField(null=True)),
                ("txn_id", models.UUIDField(null=True)),
                ("detail", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("resolved_at", models.DateTimeField(null=True)),
                (
                    "account",
                    models.ForeignKey(
                        db_column="account_id",
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.account",
                    ),
                ),
                (
                    "hold",
                    models.ForeignKey(
                        db_column="hold_id",
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.hold",
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        db_column="run_id",
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.reconciliationrun",
                    ),
                ),
                (
                    "settlement",
                    models.ForeignKey(
                        db_column="settlement_id",
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_escrow.settlement",
                    ),
                ),
            ],
            options={"db_table": "reconciliation_mismatches"},
        ),
        migrations.AddConstraint(
            model_name="account",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ("WALLET", "HOLD", "FAUCET"))),
                name="accounts_kind_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="account",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("balance_minor__isnull", True), ("kind", "FAUCET")),
                    models.Q(
                        models.Q(("kind", "FAUCET"), _negated=True), ("balance_minor__gte", 0)
                    ),
                    _connector="OR",
                ),
                name="accounts_balance_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="account",
            constraint=models.UniqueConstraint(
                condition=models.Q(("kind", "WALLET")),
                fields=("owner_id",),
                name="accounts_one_wallet_per_owner",
            ),
        ),
        migrations.AddConstraint(
            model_name="account",
            constraint=models.UniqueConstraint(
                condition=models.Q(("kind", "FAUCET")),
                fields=("currency",),
                name="accounts_one_faucet_per_currency",
            ),
        ),
        migrations.AddConstraint(
            model_name="hold",
            constraint=models.CheckConstraint(
                condition=models.Q(("amount_minor__gt", 0)),
                name="holds_amount_positive",
            ),
        ),
        migrations.AddConstraint(
            model_name="hold",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ("HELD", "RELEASED", "REFUNDED"))),
                name="holds_status_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="hold",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("refund_reason__isnull", True),
                    (
                        "refund_reason__in",
                        ("LOAD_CANCELLED", "HOLD_EXPIRED", "DELIVERY_FAILED", "MANUAL_REFUND"),
                    ),
                    _connector="OR",
                ),
                name="holds_refund_reason_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="settlement",
            constraint=models.CheckConstraint(
                condition=models.Q(("amount_minor__gt", 0)),
                name="settlements_amount_positive",
            ),
        ),
        migrations.AddConstraint(
            model_name="settlement",
            constraint=models.CheckConstraint(
                condition=models.Q(("commission_bps__gte", 0), ("commission_bps__lte", 2000)),
                name="settlements_commission_bps_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="settlement",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ("PENDING", "DISPUTED", "RELEASED", "REFUNDED"))),
                name="settlements_status_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="settlement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("release_trigger__isnull", True),
                    ("release_trigger__in", ("SHIPPER_CONFIRM", "TIMEOUT", "MANUAL")),
                    _connector="OR",
                ),
                name="settlements_release_trigger_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="ledgerentry",
            constraint=models.CheckConstraint(
                condition=models.Q(("amount_minor", 0), _negated=True),
                name="ledger_entries_amount_nonzero",
            ),
        ),
        migrations.AddConstraint(
            model_name="ledgerentry",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "entry_type__in",
                        (
                            "TOPUP",
                            "HOLD",
                            "RELEASE_OWNER",
                            "RELEASE_BROKER",
                            "RELEASE_REMAINDER",
                            "REFUND",
                        ),
                    )
                ),
                name="ledger_entries_entry_type_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="ledgerentry",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    (
                        "entry_type__in",
                        ("RELEASE_OWNER", "RELEASE_BROKER", "RELEASE_REMAINDER", "REFUND"),
                    )
                ),
                fields=("hold", "entry_type"),
                name="ledger_unique_payout_per_hold",
            ),
        ),
        migrations.AddConstraint(
            model_name="settlementcase",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ("OPEN", "RESOLVED_RELEASE", "RESOLVED_REFUND"))),
                name="settlement_cases_status_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="reconciliationrun",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ("RUNNING", "COMPLETED", "FAILED"))),
                name="reconciliation_runs_status_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="reconciliationmismatch",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        (
                            "UNBALANCED_TXN",
                            "BALANCE_DRIFT",
                            "STATE_WITHOUT_ENTRIES",
                            "ENTRIES_WITHOUT_STATE",
                            "EVENT_NOT_PUBLISHED",
                            "HOLD_MISSING_AT_MATCH",
                            "CONFLICTING_DECISION",
                        ),
                    )
                ),
                name="reconciliation_mismatches_kind_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="reconciliationmismatch",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ("OPEN", "RESOLVED"))),
                name="reconciliation_mismatches_status_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="reconciliationmismatch",
            constraint=models.UniqueConstraint(
                condition=models.Q(("settlement__isnull", False), ("status", "OPEN")),
                fields=("kind", "settlement"),
                name="reconcil_open_settlement_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="reconciliationmismatch",
            constraint=models.UniqueConstraint(
                condition=models.Q(("hold__isnull", False), ("status", "OPEN")),
                fields=("kind", "hold"),
                name="reconcil_open_hold_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="reconciliationmismatch",
            constraint=models.UniqueConstraint(
                condition=models.Q(("account__isnull", False), ("status", "OPEN")),
                fields=("kind", "account"),
                name="reconcil_open_account_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="reconciliationmismatch",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "OPEN"), ("txn_id__isnull", False)),
                fields=("kind", "txn_id"),
                name="reconcil_open_txn_uniq",
            ),
        ),
        migrations.RunSQL(ZERO_SUM_TRIGGER_SQL, reverse_sql=DROP_ZERO_SUM_TRIGGER_SQL),
    ]
