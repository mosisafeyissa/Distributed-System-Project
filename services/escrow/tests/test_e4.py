"""PostgreSQL-backed tests for E4 (GET /api/v1/escrow/wallets/me)."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from threading import Barrier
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
    kid = "e4-test-key"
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
def e4_env(tmp_path_factory):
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
        pytest.skip("Escrow E4 tests require a disposable ledger_db")

    directory = tmp_path_factory.mktemp("escrow-e4")
    db_secret = _write_private(directory / "db.secret", token_urlsafe(32))
    django_secret = _write_private(directory / "django.secret", token_urlsafe(48))

    schema = "escrow_e4_" + uuid4().hex
    jwks_doc, sign = _generate_jwks_and_signers()

    with pytest.MonkeyPatch.context() as env:
        env.setenv("ESCROW_DB_HOST", params.get("host", "localhost"))
        env.setenv("ESCROW_DB_PORT", params.get("port", "5432"))
        env.setenv("ESCROW_DB_USER", params.get("user", "postgres"))
        env.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
        env.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
        env.setenv("ESCROW_ALLOWED_HOSTS", "testserver,localhost")
        env.setenv("ESCROW_INSTANCE", "escrow-e4-test")
        env.setenv("FREIGHT_ENV", "lab")
        env.setenv("ALLOW_SYNTHETIC_TOPUP", "true")
        env.setenv("ESCROW_MAX_TOPUP_MINOR", "100000")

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
            connections["default"] = old
            with admin.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
            admin.close()


def test_e4_first_use_creation_repeated_get_and_no_side_effects(e4_env):
    from django.db import connection
    from django.test import Client
    from freight_escrow.models import Account, Hold, LedgerEntry, Settlement, SettlementCase

    client = Client()

    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        audit_before = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM idempotency_keys")
        idem_before = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM outbox")
        outbox_before = cursor.fetchone()[0]
    ledger_before = LedgerEntry.objects.count()
    holds_before = Hold.objects.count()
    settlements_before = Settlement.objects.count()
    cases_before = SettlementCase.objects.count()

    for role in ("SHIPPER", "TRUCK_OWNER", "BROKER"):
        actor = uuid4()
        token = e4_env["sign"](str(actor), role)
        r1 = client.get("/api/v1/escrow/wallets/me", HTTP_AUTHORIZATION=f"Bearer {token}")
        assert r1.status_code == 200
        b1 = r1.json()
        assert set(b1) == {
            "accountId",
            "ownerId",
            "currency",
            "balanceMinor",
            "version",
            "createdAt",
        }
        assert b1["ownerId"] == str(actor)
        assert b1["currency"] == "ETB"
        assert b1["balanceMinor"] == 0
        assert b1["version"] == 1

        r2 = client.get("/api/v1/escrow/wallets/me", HTTP_AUTHORIZATION=f"Bearer {token}")
        assert r2.status_code == 200
        assert r2.json() == b1
        assert Account.objects.filter(kind="WALLET", owner_id=actor).count() == 1

    assert LedgerEntry.objects.count() == ledger_before
    assert Hold.objects.count() == holds_before
    assert Settlement.objects.count() == settlements_before
    assert SettlementCase.objects.count() == cases_before
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        assert cursor.fetchone()[0] == audit_before
        cursor.execute("SELECT COUNT(*) FROM idempotency_keys")
        assert cursor.fetchone()[0] == idem_before
        cursor.execute("SELECT COUNT(*) FROM outbox")
        assert cursor.fetchone()[0] == outbox_before


def test_e4_interacts_cleanly_with_e5_topup(e4_env):
    from django.test import Client

    client = Client()
    actor = uuid4()
    token = e4_env["sign"](str(actor), "SHIPPER")

    r_init = client.get("/api/v1/escrow/wallets/me", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert r_init.status_code == 200
    assert r_init.json()["balanceMinor"] == 0

    r_topup = client.post(
        "/api/v1/escrow/wallets/me/topups",
        data=json.dumps({"amountMinor": 12_500}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
        HTTP_IDEMPOTENCY_KEY="idem-e4-e5-1",
    )
    assert r_topup.status_code == 201

    r_after = client.get("/api/v1/escrow/wallets/me", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert r_after.status_code == 200
    assert r_after.json()["accountId"] == r_init.json()["accountId"]
    assert r_after.json()["balanceMinor"] == 12_500
    assert r_after.json()["version"] == 2


def test_e4_forbidden_roles_and_missing_invalid_auth(e4_env):
    from django.test import Client
    from freight_escrow.models import Account

    client = Client()
    assert client.get("/api/v1/escrow/wallets/me").status_code == 401
    assert (
        client.get(
            "/api/v1/escrow/wallets/me", HTTP_AUTHORIZATION="Bearer not-a-jwt"
        ).status_code
        == 401
    )

    for role in ("ADMIN", "CUSTOMS_AGENT", "FINANCE_OFFICER", "SERVICE"):
        actor = uuid4()
        token = e4_env["sign"](str(actor), role)
        resp = client.get("/api/v1/escrow/wallets/me", HTTP_AUTHORIZATION=f"Bearer {token}")
        assert resp.status_code == 403
        assert not Account.objects.filter(owner_id=actor).exists()


def test_e4_concurrent_first_use_creates_single_wallet(e4_env):
    from django.db import connections
    from django.test import Client
    from freight_escrow.models import Account

    actor = uuid4()
    token = e4_env["sign"](str(actor), "TRUCK_OWNER")
    barrier = Barrier(4)

    def attempt(_idx: int) -> tuple[int, str]:
        barrier.wait()
        try:
            resp = Client().get(
                "/api/v1/escrow/wallets/me", HTTP_AUTHORIZATION=f"Bearer {token}"
            )
            return resp.status_code, resp.json()["accountId"]
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(4)))

    assert all(status == 200 for status, _ in results)
    account_ids = {acct_id for _, acct_id in results}
    assert len(account_ids) == 1
    assert Account.objects.filter(kind="WALLET", owner_id=actor).count() == 1
