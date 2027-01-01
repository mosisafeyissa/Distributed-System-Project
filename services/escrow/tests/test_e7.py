"""PostgreSQL-backed tests for E7 (GET /api/v1/settlements/{settlementId})."""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

COMMON_KEYS = {
    "settlementId",
    "loadId",
    "holdId",
    "awardId",
    "shipperId",
    "truckOwnerId",
    "brokerId",
    "releaseTrigger",
    "status",
    "releasedAt",
    "createdAt",
}
FULL_KEYS = COMMON_KEYS | {
    "amountMinor",
    "commissionBps",
    "paidOwnerMinor",
    "paidBrokerMinor",
    "remainderMinor",
}


def _write_private(path: Path, value: str) -> Path:
    path.write_text(value, encoding="utf-8")
    path.chmod(0o600)
    return path


def _generate_jwks_and_signers():
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kid = "e7-test-key"
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwks_doc = {
        "keys": [
            {
                "kid": kid,
                "kty": "RSA",
                "alg": "RS256",
                "use": "sig",
                "n": jwk["n"],
                "e": jwk["e"],
            }
        ]
    }

    def sign(sub: str, role: str, audience: str = "freight-api") -> str:
        now = datetime.now(UTC)
        return jwt.encode(
            {
                "iss": "freight-auth",
                "aud": audience,
                "sub": sub,
                "roles": [role],
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=5)).timestamp()),
                "jti": str(uuid4()),
            },
            private_key,
            algorithm="RS256",
            headers={"kid": kid},
        )

    return jwks_doc, sign


@pytest.fixture(scope="module")
def e7_env(tmp_path_factory):
    dsn = os.getenv("FREIGHT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set FREIGHT_TEST_POSTGRES_DSN to a disposable ledger_db")
    import django
    import psycopg2
    from django.apps import apps
    from django.conf import settings
    from django.core.management import call_command
    from django.db import connections
    from django.db.migrations.recorder import MigrationRecorder
    from django.db.utils import ConnectionHandler
    from django.test import override_settings
    from psycopg2.extensions import parse_dsn

    params = parse_dsn(dsn)
    if params.get("dbname") != "ledger_db":
        pytest.skip("Escrow E7 tests require a disposable ledger_db")

    directory = tmp_path_factory.mktemp("escrow-e7")
    db_secret = _write_private(directory / "db.secret", token_urlsafe(32))
    django_secret = _write_private(directory / "django.secret", token_urlsafe(48))

    schema = "escrow_e7_" + uuid4().hex
    jwks_doc, sign = _generate_jwks_and_signers()

    with pytest.MonkeyPatch.context() as env:
        env.setenv("ESCROW_DB_HOST", params.get("host", "localhost"))
        env.setenv("ESCROW_DB_PORT", params.get("port", "5432"))
        env.setenv("ESCROW_DB_USER", params.get("user", "postgres"))
        env.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
        env.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
        env.setenv("ESCROW_ALLOWED_HOSTS", "testserver,localhost")
        env.setenv("ESCROW_INSTANCE", "escrow-e7-test")
        env.setenv("FREIGHT_ENV", "test")

        from freight_escrow import settings as config
        from freight_escrow.auth import build_verifiers

        if not settings.configured:
            settings.configure(SECRET_KEY=token_urlsafe(48), DATABASES={"default": {}})
        if not apps.ready:
            django.setup()

        cache, pub_v, int_v = build_verifiers("https://auth.example.test/.well-known/jwks.json")
        cache.fetch = lambda _: jwks_doc

        overrides = {k: v for k, v in vars(config).items() if k.isupper() and k != "DATABASES"}
        overrides["FREIGHT_TOKEN_VERIFIER"] = pub_v
        overrides["FREIGHT_INTERNAL_TOKEN_VERIFIER"] = int_v
        overrides["ALLOWED_HOSTS"] = ["testserver", "localhost"]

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
                yield {"sign": sign}
        finally:
            connections["default"].close()
            connections.databases["default"] = old.settings_dict
            connections.default = old
            with admin.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
            admin.close()


def _create_settlement(*, status="PENDING", released=False):
    from django.utils import timezone
    from freight_escrow.models import Account, Hold, Settlement

    shipper = uuid4()
    owner = uuid4()
    broker = uuid4()
    load_id = uuid4()
    hold_acct = Account.objects.create(
        kind="HOLD", owner_id=shipper, currency="ETB", balance_minor=12_000
    )
    hold = Hold.objects.create(
        load_id=load_id,
        shipper_id=shipper,
        account=hold_acct,
        amount_minor=12_000,
        currency="ETB",
        status="RELEASED" if released else "HELD",
    )
    kwargs = {
        "load_id": load_id,
        "hold": hold,
        "award_id": uuid4(),
        "shipper_id": shipper,
        "truck_owner_id": owner,
        "broker_id": broker,
        "amount_minor": 10_000,
        "commission_bps": 250,
        "status": status,
    }
    if released:
        kwargs.update(
            {
                "paid_owner_minor": 9_750,
                "paid_broker_minor": 250,
                "remainder_minor": 2_000,
                "release_trigger": "SHIPPER_CONFIRM",
                "released_at": timezone.now(),
            }
        )
    return Settlement.objects.create(**kwargs)


def test_e7_role_projections_for_released_and_pending_settlements(e7_env):
    from django.db import connection
    from django.test import Client
    from freight_escrow.models import Account, Hold, LedgerEntry, Settlement, SettlementCase

    released = _create_settlement(status="RELEASED", released=True)
    disputed = _create_settlement(status="DISPUTED", released=False)

    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        audit_before = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM idempotency_keys")
        idem_before = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM outbox")
        outbox_before = cursor.fetchone()[0]
    counts_before = (
        Account.objects.count(),
        Hold.objects.count(),
        Settlement.objects.count(),
        LedgerEntry.objects.count(),
        SettlementCase.objects.count(),
    )

    client = Client()
    fin_token = e7_env["sign"](str(uuid4()), "FINANCE_OFFICER")
    shipper_token = e7_env["sign"](str(released.shipper_id), "SHIPPER")
    owner_token = e7_env["sign"](str(released.truck_owner_id), "TRUCK_OWNER")
    broker_token = e7_env["sign"](str(released.broker_id), "BROKER")

    for tok in (fin_token, shipper_token):
        resp = client.get(
            f"/api/v1/settlements/{released.id}", HTTP_AUTHORIZATION=f"Bearer {tok}"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == FULL_KEYS
        assert body["amountMinor"] == 10_000
        assert body["commissionBps"] == 250
        assert body["paidOwnerMinor"] == 9_750
        assert body["paidBrokerMinor"] == 250
        assert body["remainderMinor"] == 2_000
        assert body["releaseTrigger"] == "SHIPPER_CONFIRM"

    r_owner = client.get(
        f"/api/v1/settlements/{released.id}", HTTP_AUTHORIZATION=f"Bearer {owner_token}"
    )
    assert r_owner.status_code == 200
    b_owner = r_owner.json()
    assert set(b_owner) == COMMON_KEYS | {"paidOwnerMinor"}
    assert b_owner["paidOwnerMinor"] == 9_750
    for hidden in ("amountMinor", "commissionBps", "paidBrokerMinor", "remainderMinor"):
        assert hidden not in b_owner

    r_broker = client.get(
        f"/api/v1/settlements/{released.id}", HTTP_AUTHORIZATION=f"Bearer {broker_token}"
    )
    assert r_broker.status_code == 200
    b_broker = r_broker.json()
    assert set(b_broker) == COMMON_KEYS | {"paidBrokerMinor"}
    assert b_broker["paidBrokerMinor"] == 250
    for hidden in ("amountMinor", "commissionBps", "paidOwnerMinor", "remainderMinor"):
        assert hidden not in b_broker

    disp_owner = client.get(
        f"/api/v1/settlements/{disputed.id}",
        HTTP_AUTHORIZATION=f"Bearer {e7_env['sign'](str(disputed.truck_owner_id), 'TRUCK_OWNER')}",
    )
    assert disp_owner.status_code == 200
    assert disp_owner.json()["paidOwnerMinor"] is None

    disp_broker = client.get(
        f"/api/v1/settlements/{disputed.id}",
        HTTP_AUTHORIZATION=f"Bearer {e7_env['sign'](str(disputed.broker_id), 'BROKER')}",
    )
    assert disp_broker.status_code == 200
    assert disp_broker.json()["paidBrokerMinor"] is None

    assert (
        Account.objects.count(),
        Hold.objects.count(),
        Settlement.objects.count(),
        LedgerEntry.objects.count(),
        SettlementCase.objects.count(),
    ) == counts_before
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        assert cursor.fetchone()[0] == audit_before
        cursor.execute("SELECT COUNT(*) FROM idempotency_keys")
        assert cursor.fetchone()[0] == idem_before
        cursor.execute("SELECT COUNT(*) FROM outbox")
        assert cursor.fetchone()[0] == outbox_before


def test_e7_auth_errors_non_participant_and_invalid_uuid(e7_env):
    from django.test import Client

    s = _create_settlement(status="PENDING", released=False)
    client = Client()

    assert client.get(f"/api/v1/settlements/{s.id}").status_code == 401
    assert (
        client.get(
            f"/api/v1/settlements/{s.id}", HTTP_AUTHORIZATION="Bearer bad-token"
        ).status_code
        == 401
    )

    for role in ("ADMIN", "CUSTOMS_AGENT", "SERVICE"):
        tok = e7_env["sign"](str(uuid4()), role)
        assert (
            client.get(
                f"/api/v1/settlements/{s.id}", HTTP_AUTHORIZATION=f"Bearer {tok}"
            ).status_code
            == 403
        )

    for role in ("SHIPPER", "TRUCK_OWNER", "BROKER"):
        other_tok = e7_env["sign"](str(uuid4()), role)
        assert (
            client.get(
                f"/api/v1/settlements/{s.id}", HTTP_AUTHORIZATION=f"Bearer {other_tok}"
            ).status_code
            == 404
        )

    fin_tok = e7_env["sign"](str(uuid4()), "FINANCE_OFFICER")
    assert (
        client.get(
            f"/api/v1/settlements/{uuid4()}", HTTP_AUTHORIZATION=f"Bearer {fin_tok}"
        ).status_code
        == 404
    )
    bad_uuid = client.get(
        "/api/v1/settlements/not-a-uuid", HTTP_AUTHORIZATION=f"Bearer {fin_tok}"
    )
    assert bad_uuid.status_code == 400
    assert bad_uuid.json()["error"] == "VALIDATION_ERROR"
