"""PostgreSQL-backed tests for E12 (GET /api/v1/escrow/ledger/summary)."""

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from conftest import ledger_db_settings, require_ledger_db_dsn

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
    kid = "e12-test-key"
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
def e12_env(tmp_path_factory):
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

    directory = tmp_path_factory.mktemp("escrow-e12")
    db_secret = _write_private(directory / "db.secret", token_urlsafe(32))
    django_secret = _write_private(directory / "django.secret", token_urlsafe(48))

    schema = "escrow_e12_" + uuid4().hex
    jwks_doc, sign = _generate_jwks_and_signers()

    with pytest.MonkeyPatch.context() as env:
        env.setenv("ESCROW_DB_HOST", params.get("host", "localhost"))
        env.setenv("ESCROW_DB_PORT", params.get("port", "5432"))
        env.setenv("ESCROW_DB_USER", params.get("user", "postgres"))
        env.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
        env.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
        env.setenv("ESCROW_ALLOWED_HOSTS", "testserver,localhost")
        env.setenv("ESCROW_INSTANCE", "escrow-e12-test")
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

        db = ledger_db_settings(config.DATABASES["default"], params, schema)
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


def test_e12_empty_ledger_returns_zero_counts(e12_env):
    from django.test import Client

    token = e12_env["sign"](str(uuid4()), "FINANCE_OFFICER")
    resp = Client().get("/api/v1/escrow/ledger/summary", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert resp.status_code == 200
    assert resp.json() == {"accountCount": 0, "totalEntriesMinor": 0}


def test_e12_auth_and_role_restrictions(e12_env):
    from django.test import Client

    client = Client()
    assert client.get("/api/v1/escrow/ledger/summary").status_code == 401
    assert (
        client.get(
            "/api/v1/escrow/ledger/summary", HTTP_AUTHORIZATION="Bearer not-a-jwt"
        ).status_code
        == 401
    )

    for role in ("SHIPPER", "TRUCK_OWNER", "BROKER", "ADMIN", "CUSTOMS_AGENT"):
        token = e12_env["sign"](str(uuid4()), role)
        resp = client.get("/api/v1/escrow/ledger/summary", HTTP_AUTHORIZATION=f"Bearer {token}")
        assert resp.status_code == 403
        assert resp.json()["error"] == "PERMISSION_DENIED"

    service_token = e12_env["sign"](str(uuid4()), "SERVICE")
    service_resp = client.get(
        "/api/v1/escrow/ledger/summary", HTTP_AUTHORIZATION=f"Bearer {service_token}"
    )
    assert service_resp.status_code == 403
    assert service_resp.json()["error"] == "FORBIDDEN"


def test_e12_aggregates_accounts_and_ledger_entries_with_no_side_effects(e12_env):
    from django.db import connection, transaction
    from django.test import Client
    from freight_escrow.models import Account, Hold, LedgerEntry, Settlement

    faucet = Account.objects.create(
        kind="FAUCET", owner_id=None, currency="ETB", balance_minor=None
    )
    shipper_id = uuid4()
    wallet = Account.objects.create(
        kind="WALLET", owner_id=shipper_id, currency="ETB", balance_minor=7_500
    )
    hold_acct = Account.objects.create(
        kind="HOLD", owner_id=None, currency="ETB", balance_minor=2_500
    )
    # Extra wallet with non-zero balance proves account balances are not summed.
    Account.objects.create(kind="WALLET", owner_id=uuid4(), currency="ETB", balance_minor=9_999)

    topup_txn = uuid4()
    hold_txn = uuid4()
    with transaction.atomic():
        LedgerEntry.objects.create(
            txn_id=topup_txn,
            account=faucet,
            amount_minor=-10_000,
            entry_type="TOPUP",
            correlation_id="corr-e12-topup",
        )
        LedgerEntry.objects.create(
            txn_id=topup_txn,
            account=wallet,
            amount_minor=10_000,
            entry_type="TOPUP",
            correlation_id="corr-e12-topup",
        )
        LedgerEntry.objects.create(
            txn_id=hold_txn,
            account=wallet,
            amount_minor=-2_500,
            entry_type="HOLD",
            correlation_id="corr-e12-hold",
        )
        LedgerEntry.objects.create(
            txn_id=hold_txn,
            account=hold_acct,
            amount_minor=2_500,
            entry_type="HOLD",
            correlation_id="corr-e12-hold",
        )

    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        audit_before = cursor.fetchone()[0]
    counts_before = (
        Account.objects.count(),
        LedgerEntry.objects.count(),
        Hold.objects.count(),
        Settlement.objects.count(),
    )

    token = e12_env["sign"](str(uuid4()), "FINANCE_OFFICER")
    resp = Client().get("/api/v1/escrow/ledger/summary", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"accountCount": 4, "totalEntriesMinor": 0}
    assert type(body["accountCount"]) is int
    assert type(body["totalEntriesMinor"]) is int

    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        audit_after = cursor.fetchone()[0]
    assert audit_after == audit_before
    assert (
        Account.objects.count(),
        LedgerEntry.objects.count(),
        Hold.objects.count(),
        Settlement.objects.count(),
    ) == counts_before
