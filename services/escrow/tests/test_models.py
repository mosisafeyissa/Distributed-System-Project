"""PostgreSQL-backed tests for Escrow domain models, DB invariants, and runtime permissions."""

import sys
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import pytest

from conftest import require_ledger_db_dsn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _write_private(path: Path, value: str) -> Path:
    path.write_text(value, encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture(scope="module")
def ledger_db(tmp_path_factory):
    import django
    import psycopg2
    from django.apps import apps
    from django.conf import settings
    from django.core.management import call_command
    from django.db import connections
    from django.db.migrations.recorder import MigrationRecorder
    from django.db.utils import ConnectionHandler
    from django.test import override_settings

    dsn, params = require_ledger_db_dsn()

    directory = tmp_path_factory.mktemp("escrow")
    db_secret = _write_private(directory / "db.secret", token_urlsafe(32))
    django_secret = _write_private(directory / "django.secret", token_urlsafe(48))
    runtime_secret = _write_private(directory / "runtime.secret", token_urlsafe(32))

    schema = "escrow_test_" + uuid4().hex
    with pytest.MonkeyPatch.context() as env:
        env.setenv("ESCROW_DB_HOST", params.get("host", "localhost"))
        env.setenv("ESCROW_DB_PORT", params.get("port", "5432"))
        env.setenv("ESCROW_DB_USER", params.get("user", "postgres"))
        env.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
        env.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
        env.setenv("ESCROW_RUNTIME_PASSWORD_FILE", str(runtime_secret))
        env.setenv("ESCROW_ALLOWED_HOSTS", "testserver")
        env.setenv("ESCROW_INSTANCE", "escrow-test")
        env.setenv("FREIGHT_ENV", "test")

        from freight_escrow import settings as config

        if not settings.configured:
            settings.configure(SECRET_KEY=token_urlsafe(48), DATABASES={"default": {}})
        if not apps.ready:
            django.setup()
        overrides = {k: v for k, v in vars(config).items() if k.isupper() and k != "DATABASES"}
        db = config.DATABASES["default"].copy()
        db.update(
            PASSWORD=params.get("password", ""),
            OPTIONS={"options": f"-c search_path={schema},public"},
        )
        old = connections["default"]
        admin = psycopg2.connect(dsn)
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
        try:
            connections.databases["default"] = ConnectionHandler({"default": db}).settings[
                "default"
            ]
            del connections["default"]
            with override_settings(**overrides):
                connection = connections["default"]
                with connection.schema_editor() as editor:
                    editor.create_model(MigrationRecorder.Migration)
                call_command("platform_migrate", verbosity=0)
                yield {"dsn": dsn, "schema": schema, "runtime_password": runtime_secret.read_text()}
        finally:
            connections["default"].close()
            connections.databases["default"] = old.settings_dict
            connections["default"] = old
            with admin.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
            admin.close()


def test_account_constraints(ledger_db):
    from django.db import IntegrityError, connection, transaction
    from freight_escrow.models import Account

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT data_type, character_maximum_length FROM information_schema.columns "
            "WHERE table_name = 'accounts' AND column_name = 'currency'"
        )
        assert cursor.fetchone() == ("character", 3)

    faucet = Account.objects.create(
        kind="FAUCET", owner_id=None, currency="USD", balance_minor=None
    )
    assert faucet.balance_minor is None

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="FAUCET", owner_id=None, currency="EUR", balance_minor=0)

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="FAUCET", owner_id=None, currency="USD", balance_minor=None)

    owner = uuid4()
    wallet = Account.objects.create(kind="WALLET", owner_id=owner, currency="USD", balance_minor=0)
    assert wallet.balance_minor == 0

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="WALLET", owner_id=owner, currency="USD", balance_minor=100)

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="WALLET", owner_id=uuid4(), currency="USD", balance_minor=-1)

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="HOLD", owner_id=None, currency="USD", balance_minor=-5)

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="WALLET", owner_id=None, currency="USD", balance_minor=0)

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="HOLD", owner_id=owner, currency="USD", balance_minor=100)

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="FAUCET", owner_id=owner, currency="GBP", balance_minor=None)

    valid_hold = Account.objects.create(
        kind="HOLD", owner_id=None, currency="USD", balance_minor=0
    )
    assert valid_hold.owner_id is None

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="WALLET", owner_id=uuid4(), currency="USD", balance_minor=None)

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="HOLD", owner_id=None, currency="USD", balance_minor=None)

    with pytest.raises(IntegrityError), transaction.atomic():
        Account.objects.create(kind="ESCROW", owner_id=None, currency="USD", balance_minor=0)


def test_hold_and_settlement_constraints(ledger_db):
    from django.db import IntegrityError, transaction
    from freight_escrow.models import Account, Hold, Settlement, default_commission_bps

    assert default_commission_bps(uuid4()) == 250
    assert default_commission_bps(None) == 0

    shipper = uuid4()
    hold_acct = Account.objects.create(
        kind="HOLD", owner_id=None, currency="USD", balance_minor=1000
    )

    for bad_kwargs in (
        {"amount_minor": 0, "status": "HELD"},
        {"amount_minor": 1000, "status": "DISPUTED"},
        {"amount_minor": 1000, "status": "INVALID"},
        {"amount_minor": 1000, "status": "HELD", "refund_reason": "UNKNOWN"},
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            Hold.objects.create(
                load_id=uuid4(),
                shipper_id=shipper,
                account=hold_acct,
                currency="USD",
                **bad_kwargs,
            )

    hold = Hold.objects.create(
        load_id=uuid4(),
        shipper_id=shipper,
        account=hold_acct,
        amount_minor=1000,
        currency="USD",
        status="HELD",
    )

    for bad_kwargs in (
        {"amount_minor": 0, "commission_bps": 250, "status": "PENDING"},
        {"amount_minor": 1000, "commission_bps": -1, "status": "PENDING"},
        {"amount_minor": 1000, "commission_bps": 2001, "status": "PENDING"},
        {"amount_minor": 1000, "commission_bps": 0, "status": "OPEN"},
        {"amount_minor": 1000, "commission_bps": 0, "status": "PENDING", "release_trigger": "AUTO"},
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            Settlement.objects.create(
                load_id=uuid4(),
                hold=hold,
                award_id=uuid4(),
                shipper_id=shipper,
                truck_owner_id=uuid4(),
                **bad_kwargs,
            )


def test_ledger_entry_invariants_and_zero_sum_trigger(ledger_db):
    from django.db import IntegrityError, transaction
    from freight_escrow.models import Account, Hold, LedgerEntry

    shipper = uuid4()
    faucet, _ = Account.objects.get_or_create(
        kind="FAUCET",
        currency="USD",
        defaults={"owner_id": None, "balance_minor": None},
    )
    wallet = Account.objects.create(
        kind="WALLET", owner_id=shipper, currency="USD", balance_minor=1000
    )
    hold_acct = Account.objects.create(
        kind="HOLD", owner_id=None, currency="USD", balance_minor=1000
    )
    hold = Hold.objects.create(
        load_id=uuid4(),
        shipper_id=shipper,
        account=hold_acct,
        amount_minor=1000,
        currency="USD",
    )

    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntry.objects.create(
            txn_id=uuid4(),
            account_id=None,
            amount_minor=100,
            entry_type="TOPUP",
            correlation_id="corr-1",
        )

    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntry.objects.create(
            txn_id=uuid4(),
            account=wallet,
            amount_minor=0,
            entry_type="TOPUP",
            correlation_id="corr-2",
        )

    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntry.objects.create(
            txn_id=uuid4(),
            account=wallet,
            amount_minor=100,
            entry_type="BAD_TYPE",
            correlation_id="corr-3",
        )

    # Unbalanced transaction must fail at COMMIT due to deferred trigger.
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            LedgerEntry.objects.create(
                txn_id=uuid4(),
                account=wallet,
                amount_minor=500,
                entry_type="TOPUP",
                correlation_id="corr-unbalanced",
            )

    # Multi-entry balanced transaction commits cleanly.
    owner_wallet = Account.objects.create(
        kind="WALLET", owner_id=uuid4(), currency="USD", balance_minor=0
    )
    broker_wallet = Account.objects.create(
        kind="WALLET", owner_id=uuid4(), currency="USD", balance_minor=0
    )
    txn_id = uuid4()
    with transaction.atomic():
        LedgerEntry.objects.create(
            txn_id=txn_id,
            account=faucet,
            amount_minor=-1000,
            entry_type="TOPUP",
            correlation_id="corr-ok",
        )
        LedgerEntry.objects.create(
            txn_id=txn_id,
            account=wallet,
            amount_minor=1000,
            entry_type="TOPUP",
            correlation_id="corr-ok",
        )

    release_txn = uuid4()
    with transaction.atomic():
        LedgerEntry.objects.create(
            txn_id=release_txn,
            account=hold_acct,
            hold=hold,
            amount_minor=-1000,
            entry_type="HOLD",
            correlation_id="corr-rel",
        )
        LedgerEntry.objects.create(
            txn_id=release_txn,
            account=owner_wallet,
            hold=hold,
            amount_minor=975,
            entry_type="RELEASE_OWNER",
            correlation_id="corr-rel",
        )
        LedgerEntry.objects.create(
            txn_id=release_txn,
            account=broker_wallet,
            hold=hold,
            amount_minor=25,
            entry_type="RELEASE_BROKER",
            correlation_id="corr-rel",
        )

    # Duplicate RELEASE_OWNER for the same hold must fail.
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            dup_txn = uuid4()
            LedgerEntry.objects.create(
                txn_id=dup_txn,
                account=hold_acct,
                hold=hold,
                amount_minor=-100,
                entry_type="HOLD",
                correlation_id="corr-dup",
            )
            LedgerEntry.objects.create(
                txn_id=dup_txn,
                account=owner_wallet,
                hold=hold,
                amount_minor=100,
                entry_type="RELEASE_OWNER",
                correlation_id="corr-dup",
            )


def test_reconciliation_mismatch_uniqueness(ledger_db):
    from django.db import IntegrityError, transaction
    from django.utils import timezone
    from freight_escrow.models import Account, ReconciliationMismatch

    acct = Account.objects.create(
        kind="WALLET", owner_id=uuid4(), currency="USD", balance_minor=100
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        ReconciliationMismatch.objects.create(kind="INVALID_KIND", account=acct)

    with pytest.raises(IntegrityError), transaction.atomic():
        ReconciliationMismatch.objects.create(kind="BALANCE_DRIFT", status="BAD", account=acct)

    mismatch = ReconciliationMismatch.objects.create(
        kind="BALANCE_DRIFT", status="OPEN", account=acct
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        ReconciliationMismatch.objects.create(kind="BALANCE_DRIFT", status="OPEN", account=acct)

    mismatch.status = "RESOLVED"
    mismatch.resolved_at = timezone.now()
    mismatch.save(update_fields=["status", "resolved_at"])

    second = ReconciliationMismatch.objects.create(
        kind="BALANCE_DRIFT", status="OPEN", account=acct
    )
    assert second.status == "OPEN"


def test_settlement_case_status_constraint(ledger_db):
    from django.db import IntegrityError, transaction
    from freight_escrow.models import Account, Hold, Settlement, SettlementCase

    shipper = uuid4()
    hold_acct = Account.objects.create(
        kind="HOLD", owner_id=None, currency="USD", balance_minor=500
    )
    hold = Hold.objects.create(
        load_id=uuid4(),
        shipper_id=shipper,
        account=hold_acct,
        amount_minor=500,
        currency="USD",
    )
    settlement = Settlement.objects.create(
        load_id=uuid4(),
        hold=hold,
        award_id=uuid4(),
        shipper_id=shipper,
        truck_owner_id=uuid4(),
        amount_minor=500,
        commission_bps=0,
    )

    with pytest.raises(IntegrityError), transaction.atomic():
        SettlementCase.objects.create(
            settlement=settlement,
            opened_by=shipper,
            reason="Damaged cargo",
            status="INVALID_STATUS",
        )

    valid_case = SettlementCase.objects.create(
        settlement=settlement,
        opened_by=shipper,
        reason="Damaged cargo",
        status="OPEN",
    )
    assert valid_case.status == "OPEN"


def test_bootstrap_escrow_runtime_role_cannot_mutate_ledger(ledger_db):
    import psycopg2
    from django.core.management import call_command
    from freight_escrow.models import Account

    call_command("bootstrap_escrow", verbosity=0)

    faucet, _ = Account.objects.get_or_create(
        kind="FAUCET",
        currency="USD",
        defaults={"owner_id": None, "balance_minor": None},
    )
    wallet = Account.objects.create(
        kind="WALLET", owner_id=uuid4(), currency="USD", balance_minor=0
    )

    params = psycopg2.extensions.parse_dsn(ledger_db["dsn"])
    runtime_conn = psycopg2.connect(
        host=params.get("host", "localhost"),
        port=params.get("port", "5432"),
        dbname="ledger_db",
        user="freight_escrow",
        password=ledger_db["runtime_password"],
        options=f"-c search_path={ledger_db['schema']},public",
    )
    try:
        with runtime_conn.cursor() as cursor:
            txn_id = str(uuid4())
            cursor.execute(
                "INSERT INTO ledger_entries "
                "(txn_id, account_id, amount_minor, entry_type, correlation_id, created_at) "
                "VALUES (%s, %s, %s, 'TOPUP', 'corr-role-insert', NOW()), "
                "(%s, %s, %s, 'TOPUP', 'corr-role-insert', NOW()) "
                "RETURNING id",
                [txn_id, str(faucet.id), -100, txn_id, str(wallet.id), 100],
            )
            inserted_ids = [row[0] for row in cursor.fetchall()]
            assert len(inserted_ids) == 2 and all(entry_id > 0 for entry_id in inserted_ids)
            runtime_conn.commit()

            cursor.execute("SELECT COUNT(*) FROM ledger_entries")
            assert cursor.fetchone()[0] >= 2
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute("UPDATE ledger_entries SET amount_minor = 1")
            runtime_conn.rollback()
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute("DELETE FROM ledger_entries")
            runtime_conn.rollback()
    finally:
        runtime_conn.close()


def test_legacy_hold_owner_migration_0001_to_0002(ledger_db):
    import psycopg2
    from django.db import IntegrityError, connections, transaction
    from django.db.migrations.executor import MigrationExecutor
    from django.db.migrations.recorder import MigrationRecorder
    from django.db.utils import ConnectionHandler

    dsn = ledger_db["dsn"]
    legacy_schema = "escrow_legacy_" + uuid4().hex

    old = connections["default"]
    db = old.settings_dict.copy()
    db["OPTIONS"] = {"options": f"-c search_path={legacy_schema},public"}

    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cursor:
        cursor.execute(f'CREATE SCHEMA "{legacy_schema}"')
    try:
        connections.databases["default"] = ConnectionHandler({"default": db}).settings["default"]
        del connections["default"]
        conn = connections["default"]
        with conn.schema_editor() as editor:
            editor.create_model(MigrationRecorder.Migration)

        executor = MigrationExecutor(conn)
        executor.migrate([("freight_escrow", "0001_initial")])

        apps_0001 = executor.loader.project_state([("freight_escrow", "0001_initial")]).apps
        Account0001 = apps_0001.get_model("freight_escrow", "Account")
        Hold0001 = apps_0001.get_model("freight_escrow", "Hold")

        shipper_id = uuid4()
        load_id = uuid4()
        faucet = Account0001.objects.create(
            kind="FAUCET", owner_id=None, currency="USD", balance_minor=None
        )
        wallet = Account0001.objects.create(
            kind="WALLET", owner_id=shipper_id, currency="USD", balance_minor=5_000
        )
        legacy_hold_acct = Account0001.objects.create(
            kind="HOLD", owner_id=shipper_id, currency="USD", balance_minor=1_000
        )
        hold = Hold0001.objects.create(
            load_id=load_id,
            shipper_id=shipper_id,
            account=legacy_hold_acct,
            amount_minor=1_000,
            currency="USD",
            status="HELD",
        )

        executor = MigrationExecutor(conn)
        executor.migrate([("freight_escrow", "0002_account_owner_constraint")])

        apps_0002 = executor.loader.project_state(
            [("freight_escrow", "0002_account_owner_constraint")]
        ).apps
        Account0002 = apps_0002.get_model("freight_escrow", "Account")
        Hold0002 = apps_0002.get_model("freight_escrow", "Hold")

        migrated_hold_acct = Account0002.objects.get(pk=legacy_hold_acct.pk)
        assert migrated_hold_acct.owner_id is None

        migrated_hold = Hold0002.objects.get(pk=hold.pk)
        assert migrated_hold.shipper_id == shipper_id

        migrated_wallet = Account0002.objects.get(pk=wallet.pk)
        assert migrated_wallet.owner_id == shipper_id
        assert migrated_wallet.balance_minor == 5_000

        migrated_faucet = Account0002.objects.get(pk=faucet.pk)
        assert migrated_faucet.owner_id is None
        assert migrated_faucet.balance_minor is None

        with pytest.raises(IntegrityError), transaction.atomic():
            Account0002.objects.create(
                kind="HOLD", owner_id=shipper_id, currency="USD", balance_minor=200
            )
    finally:
        connections["default"].close()
        connections.databases["default"] = old.settings_dict
        connections["default"] = old
        with admin.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA "{legacy_schema}" CASCADE')
        admin.close()
