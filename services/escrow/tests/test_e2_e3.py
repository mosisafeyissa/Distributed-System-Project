"""PostgreSQL-backed tests for E2 (GET /api/v1/escrow/holds?loadId=...) and E3."""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _write_private(path: Path, value: str) -> Path:
    path.write_text(value, encoding="utf-8")
    path.chmod(0o600)
    return path


def _generate_jwks_and_signers():
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kid = "e2-e3-test-key"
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
def e2_e3_env(tmp_path_factory):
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
        pytest.skip("Escrow E2/E3 tests require a disposable ledger_db")

    directory = tmp_path_factory.mktemp("escrow-e2-e3")
    db_secret = _write_private(directory / "db.secret", token_urlsafe(32))
    django_secret = _write_private(directory / "django.secret", token_urlsafe(48))

    schema = "escrow_e2_e3_" + uuid4().hex
    jwks_doc, sign = _generate_jwks_and_signers()

    with pytest.MonkeyPatch.context() as env:
        env.setenv("ESCROW_DB_HOST", params.get("host", "localhost"))
        env.setenv("ESCROW_DB_PORT", params.get("port", "5432"))
        env.setenv("ESCROW_DB_USER", params.get("user", "postgres"))
        env.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
        env.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
        env.setenv("ESCROW_ALLOWED_HOSTS", "testserver,localhost")
        env.setenv("ESCROW_INSTANCE", "escrow-e2-e3-test")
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


def _create_sample_hold():
    from freight_escrow.models import Account, Hold

    shipper_id = uuid4()
    load_id = uuid4()
    hold_acct = Account.objects.create(
        kind="HOLD", owner_id=shipper_id, currency="ETB", balance_minor=25_000
    )
    hold = Hold.objects.create(
        load_id=load_id,
        shipper_id=shipper_id,
        account=hold_acct,
        amount_minor=25_000,
        currency="ETB",
        status="HELD",
    )
    return shipper_id, load_id, hold


def test_e2_shipper_and_finance_officer_access_and_no_side_effects(e2_e3_env):
    from django.db import connection
    from django.test import Client
    from freight_escrow.models import LedgerEntry

    shipper_id, load_id, hold = _create_sample_hold()
    client = Client()

    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        audit_before = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM outbox")
        outbox_before = cursor.fetchone()[0]
    ledger_before = LedgerEntry.objects.count()

    expected = {
        "holdId": str(hold.id),
        "shipperId": str(shipper_id),
        "amountMinor": 25_000,
        "status": "HELD",
    }

    shipper_token = e2_e3_env["sign"](str(shipper_id), "SHIPPER")
    r_shipper = client.get(
        f"/api/v1/escrow/holds?loadId={load_id}",
        HTTP_AUTHORIZATION=f"Bearer {shipper_token}",
    )
    assert r_shipper.status_code == 200
    assert r_shipper.json() == expected
    assert set(r_shipper.json()) == {"holdId", "shipperId", "amountMinor", "status"}

    finance_token = e2_e3_env["sign"](str(uuid4()), "FINANCE_OFFICER")
    r_finance = client.get(
        f"/api/v1/escrow/holds?loadId={load_id}",
        HTTP_AUTHORIZATION=f"Bearer {finance_token}",
    )
    assert r_finance.status_code == 200
    assert r_finance.json() == expected

    hold.account.refresh_from_db()
    assert hold.account.balance_minor == 25_000
    assert LedgerEntry.objects.count() == ledger_before
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        assert cursor.fetchone()[0] == audit_before
        cursor.execute("SELECT COUNT(*) FROM outbox")
        assert cursor.fetchone()[0] == outbox_before


def test_e2_validation_not_found_ownership_and_roles(e2_e3_env):
    from django.test import Client

    shipper_id, load_id, _ = _create_sample_hold()
    client = Client()
    shipper_token = e2_e3_env["sign"](str(shipper_id), "SHIPPER")
    other_shipper_token = e2_e3_env["sign"](str(uuid4()), "SHIPPER")

    assert (
        client.get("/api/v1/escrow/holds", HTTP_AUTHORIZATION=f"Bearer {shipper_token}").status_code
        == 400
    )
    assert (
        client.get(
            "/api/v1/escrow/holds?loadId=not-a-uuid",
            HTTP_AUTHORIZATION=f"Bearer {shipper_token}",
        ).status_code
        == 400
    )
    assert (
        client.get(
            f"/api/v1/escrow/holds?loadId={uuid4()}",
            HTTP_AUTHORIZATION=f"Bearer {shipper_token}",
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/escrow/holds?loadId={load_id}",
            HTTP_AUTHORIZATION=f"Bearer {other_shipper_token}",
        ).status_code
        == 404
    )

    for role in ("ADMIN", "TRUCK_OWNER", "BROKER", "CUSTOMS_AGENT", "SERVICE"):
        token = e2_e3_env["sign"](str(uuid4()), role)
        resp = client.get(
            f"/api/v1/escrow/holds?loadId={load_id}",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert resp.status_code == 403


def test_e3_shipper_finance_officer_and_error_cases(e2_e3_env):
    from django.test import Client

    shipper_id, _, hold = _create_sample_hold()
    client = Client()
    expected = {
        "holdId": str(hold.id),
        "shipperId": str(shipper_id),
        "amountMinor": 25_000,
        "status": "HELD",
    }

    shipper_token = e2_e3_env["sign"](str(shipper_id), "SHIPPER")
    r_shipper = client.get(
        f"/api/v1/escrow/holds/{hold.id}",
        HTTP_AUTHORIZATION=f"Bearer {shipper_token}",
    )
    assert r_shipper.status_code == 200
    assert r_shipper.json() == expected

    finance_token = e2_e3_env["sign"](str(uuid4()), "FINANCE_OFFICER")
    r_finance = client.get(
        f"/api/v1/escrow/holds/{hold.id}",
        HTTP_AUTHORIZATION=f"Bearer {finance_token}",
    )
    assert r_finance.status_code == 200
    assert r_finance.json() == expected

    assert (
        client.get(
            "/api/v1/escrow/holds/not-a-uuid",
            HTTP_AUTHORIZATION=f"Bearer {shipper_token}",
        ).status_code
        == 400
    )
    assert (
        client.get(
            f"/api/v1/escrow/holds/{uuid4()}",
            HTTP_AUTHORIZATION=f"Bearer {shipper_token}",
        ).status_code
        == 404
    )
    other_shipper_token = e2_e3_env["sign"](str(uuid4()), "SHIPPER")
    assert (
        client.get(
            f"/api/v1/escrow/holds/{hold.id}",
            HTTP_AUTHORIZATION=f"Bearer {other_shipper_token}",
        ).status_code
        == 404
    )

    for role in ("ADMIN", "TRUCK_OWNER", "BROKER", "CUSTOMS_AGENT", "SERVICE"):
        token = e2_e3_env["sign"](str(uuid4()), role)
        resp = client.get(
            f"/api/v1/escrow/holds/{hold.id}",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert resp.status_code == 403
