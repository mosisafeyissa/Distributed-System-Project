"""PostgreSQL-backed tests for E1 (POST /api/v1/escrow/holds)."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from threading import Barrier
from uuid import UUID, uuid4

import pytest

from conftest import require_ledger_db_dsn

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
    kid = "e1-test-key"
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
def e1_env(tmp_path_factory):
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

    directory = tmp_path_factory.mktemp("escrow-e1")
    db_secret = _write_private(directory / "db.secret", token_urlsafe(32))
    django_secret = _write_private(directory / "django.secret", token_urlsafe(48))

    schema = "escrow_e1_" + uuid4().hex
    jwks_doc, sign = _generate_jwks_and_signers()

    with pytest.MonkeyPatch.context() as env:
        env.setenv("ESCROW_DB_HOST", params.get("host", "localhost"))
        env.setenv("ESCROW_DB_PORT", params.get("port", "5432"))
        env.setenv("ESCROW_DB_USER", params.get("user", "postgres"))
        env.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
        env.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
        env.setenv("ESCROW_ALLOWED_HOSTS", "testserver,localhost")
        env.setenv("ESCROW_INSTANCE", "escrow-e1-test")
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
        overrides["FREIGHT_ENV"] = "test"
        overrides["ALLOW_SYNTHETIC_TOPUP"] = False
        overrides["ESCROW_MAX_TOPUP_MINOR"] = None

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


def _post_hold(client, token: str, payload: dict, idempotency_key: str | None = None):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    if idempotency_key is not None:
        headers["HTTP_IDEMPOTENCY_KEY"] = idempotency_key
    return client.post(
        "/api/v1/escrow/holds",
        data=json.dumps(payload),
        content_type="application/json",
        **headers,
    )


def test_e1_create_hold_success_and_audit(e1_env):
    from django.db import connection
    from django.test import Client
    from freight_escrow.models import Account, Hold, LedgerEntry

    shipper_id = uuid4()
    wallet = Account.objects.create(
        kind="WALLET", owner_id=shipper_id, currency="USD", balance_minor=10_000
    )
    load_id = uuid4()
    token = e1_env["sign"](str(shipper_id), "SHIPPER")

    resp = _post_hold(
        Client(),
        token,
        {"loadId": str(load_id), "amountMinor": 3_500},
        idempotency_key="idem-e1-success-1",
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["loadId"] == str(load_id)
    assert body["shipperId"] == str(shipper_id)
    assert body["amountMinor"] == 3_500
    assert body["currency"] == "USD"
    assert body["status"] == "HELD"

    wallet.refresh_from_db()
    assert wallet.balance_minor == 6_500
    assert wallet.version == 2

    hold = Hold.objects.get(pk=UUID(body["holdId"]))
    assert hold.shipper_id == shipper_id
    assert hold.status == "HELD"
    assert hold.expires_at == hold.created_at + timedelta(seconds=86400)
    assert "expiresAt" not in body
    assert hold.account.kind == "HOLD"
    assert hold.account.owner_id is None
    assert hold.account.balance_minor == 3_500
    assert hold.account.currency == "USD"

    entries = list(LedgerEntry.objects.filter(hold=hold).order_by("amount_minor"))
    assert len(entries) == 2
    assert entries[0].txn_id == entries[1].txn_id
    assert entries[0].amount_minor == -3_500
    assert entries[0].account_id == wallet.id
    assert entries[1].amount_minor == 3_500
    assert entries[1].account_id == hold.account_id
    assert entries[0].entry_type == "HOLD" and entries[1].entry_type == "HOLD"

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT action, resource_type, resource_id, outcome, http_status "
            "FROM audit_log WHERE resource_id = %s",
            [str(hold.id)],
        )
        assert cursor.fetchone() == ("HOLD_CREATE", "hold", str(hold.id), "SUCCESS", 201)


def test_e1_insufficient_funds_and_duplicate_load(e1_env):
    from django.db import connection
    from django.test import Client
    from freight_escrow.models import Account, Hold, LedgerEntry

    shipper_id = uuid4()
    wallet = Account.objects.create(
        kind="WALLET", owner_id=shipper_id, currency="USD", balance_minor=1_000
    )
    token = e1_env["sign"](str(shipper_id), "SHIPPER")
    client = Client()

    bad_load = uuid4()
    resp_insuff = _post_hold(
        client,
        token,
        {"loadId": str(bad_load), "amountMinor": 2_000},
        idempotency_key="idem-e1-insuff-1",
    )
    assert resp_insuff.status_code == 409
    assert resp_insuff.json()["error"] == "INSUFFICIENT_FUNDS"
    wallet.refresh_from_db()
    assert wallet.balance_minor == 1_000
    assert not Hold.objects.filter(load_id=bad_load).exists()
    assert not LedgerEntry.objects.filter(account=wallet).exists()

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT outcome, http_status FROM audit_log "
            "WHERE actor_id = %s AND action = 'HOLD_CREATE' ORDER BY id DESC LIMIT 1",
            [str(shipper_id)],
        )
        assert cursor.fetchone() == ("FAILED", 409)

    dup_load = uuid4()
    first = _post_hold(
        client, token, {"loadId": str(dup_load), "amountMinor": 400}, idempotency_key="idem-dup-1"
    )
    assert first.status_code == 201
    second = _post_hold(
        client, token, {"loadId": str(dup_load), "amountMinor": 400}, idempotency_key="idem-dup-2"
    )
    assert second.status_code == 409
    assert second.json()["error"] == "HOLD_EXISTS"
    wallet.refresh_from_db()
    assert wallet.balance_minor == 600


def test_e1_idempotency_replay_mismatch_and_validation(e1_env):
    from django.test import Client
    from freight_escrow.models import Account, Hold, LedgerEntry

    shipper_id = uuid4()
    wallet = Account.objects.create(
        kind="WALLET", owner_id=shipper_id, currency="USD", balance_minor=5_000
    )
    token = e1_env["sign"](str(shipper_id), "SHIPPER")
    client = Client()
    load_id = uuid4()

    r1 = _post_hold(
        client,
        token,
        {"loadId": str(load_id), "amountMinor": 1_200},
        idempotency_key="idem-replay-1",
    )
    r2 = _post_hold(
        client,
        token,
        {"loadId": str(load_id), "amountMinor": 1_200},
        idempotency_key="idem-replay-1",
    )
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json() == r2.json()
    wallet.refresh_from_db()
    assert wallet.balance_minor == 3_800
    assert Hold.objects.filter(load_id=load_id).count() == 1
    assert LedgerEntry.objects.filter(account=wallet).count() == 1

    mismatch = _post_hold(
        client,
        token,
        {"loadId": str(load_id), "amountMinor": 1_300},
        idempotency_key="idem-replay-1",
    )
    assert mismatch.status_code == 422

    assert (
        _post_hold(client, token, {"loadId": str(uuid4()), "amountMinor": 100}).status_code
        == 400
    )
    assert (
        _post_hold(
            client, token, {"loadId": str(uuid4()), "amountMinor": 100}, idempotency_key="short"
        ).status_code
        == 400
    )


def test_e1_rejects_non_shipper_including_admin(e1_env):
    from django.db import connection
    from django.test import Client

    client = Client()
    for role in ("ADMIN", "TRUCK_OWNER", "BROKER", "CUSTOMS_AGENT", "FINANCE_OFFICER"):
        actor = uuid4()
        token = e1_env["sign"](str(actor), role)
        resp = _post_hold(
            client,
            token,
            {"loadId": str(uuid4()), "amountMinor": 100},
            idempotency_key=f"idem-role-{role}",
        )
        assert resp.status_code == 403

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT outcome, http_status FROM audit_log "
                "WHERE actor_id = %s AND action = 'HOLD_CREATE'",
                [str(actor)],
            )
            assert cursor.fetchone() == ("DENIED", 403)


def test_e1_concurrent_requests_cannot_overspend(e1_env):
    from django.db import connections
    from django.test import Client
    from freight_escrow.models import Account, Hold

    shipper_id = uuid4()
    wallet = Account.objects.create(
        kind="WALLET", owner_id=shipper_id, currency="USD", balance_minor=1_000
    )
    token = e1_env["sign"](str(shipper_id), "SHIPPER")
    barrier = Barrier(4)

    def attempt(idx: int) -> int:
        barrier.wait()
        try:
            resp = _post_hold(
                Client(),
                token,
                {"loadId": str(uuid4()), "amountMinor": 600},
                idempotency_key=f"idem-concurrent-{idx}",
            )
            return resp.status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(attempt, range(4)))

    assert statuses.count(201) == 1
    assert statuses.count(409) == 3
    wallet.refresh_from_db()
    assert wallet.balance_minor == 400
    assert Hold.objects.filter(shipper_id=shipper_id).count() == 1


def test_e1_strict_payload_validation_and_missing_wallet(e1_env):
    from django.conf import settings
    from django.test import Client
    from freight_escrow.models import Account, Hold, LedgerEntry

    assert settings.ALLOW_SYNTHETIC_TOPUP is False

    shipper_id = uuid4()
    wallet = Account.objects.create(
        kind="WALLET", owner_id=shipper_id, currency="USD", balance_minor=5_000
    )
    token = e1_env["sign"](str(shipper_id), "SHIPPER")
    client = Client()

    malformed = client.post(
        "/api/v1/escrow/holds",
        data="{bad-json",
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
        HTTP_IDEMPOTENCY_KEY="idem-e1-malformed-1",
    )
    assert malformed.status_code == 400

    invalid_payloads = [
        {},
        {"loadId": "not-a-uuid", "amountMinor": 100},
        {"loadId": str(uuid4()), "amountMinor": 100, "shipperId": str(uuid4())},
        {"loadId": str(uuid4()), "amountMinor": 100, "currency": "USD"},
        {"loadId": str(uuid4()), "amountMinor": 100, "expiresAt": "2026-12-31T23:59:59Z"},
        {"loadId": str(uuid4()), "amountMinor": True},
        {"loadId": str(uuid4()), "amountMinor": False},
        {"loadId": str(uuid4()), "amountMinor": 0},
        {"loadId": str(uuid4()), "amountMinor": -100},
    ]
    for idx, payload in enumerate(invalid_payloads):
        resp = _post_hold(client, token, payload, idempotency_key=f"idem-invalid-{idx}")
        assert resp.status_code == 422
        assert resp.json()["error"] == "VALIDATION_ERROR"

    wallet.refresh_from_db()
    assert wallet.balance_minor == 5_000
    assert not Hold.objects.filter(shipper_id=shipper_id).exists()
    assert not LedgerEntry.objects.filter(account=wallet).exists()

    no_wallet_shipper = uuid4()
    no_wallet_token = e1_env["sign"](str(no_wallet_shipper), "SHIPPER")
    missing_load = uuid4()
    resp = _post_hold(
        client,
        no_wallet_token,
        {"loadId": str(missing_load), "amountMinor": 500},
        idempotency_key="idem-no-wallet-1",
    )
    assert resp.status_code == 409
    assert resp.json()["error"] == "INSUFFICIENT_FUNDS"
    assert not Account.objects.filter(owner_id=no_wallet_shipper).exists()
    assert not Hold.objects.filter(load_id=missing_load).exists()
    assert not LedgerEntry.objects.filter(hold__load_id=missing_load).exists()


def test_e1_hold_ttl_override_and_invalid_config(e1_env, monkeypatch):
    from django.core.exceptions import ImproperlyConfigured
    from django.test import Client, override_settings
    from freight_escrow.config import hold_ttl_seconds
    from freight_escrow.models import Account, Hold

    monkeypatch.delenv("ESCROW_HOLD_TTL_SECONDS", raising=False)
    assert hold_ttl_seconds() == 86400

    monkeypatch.setenv("ESCROW_HOLD_TTL_SECONDS", "3600")
    assert hold_ttl_seconds() == 3600

    for bad_ttl in ("0", "-10", "abc", "12.5"):
        monkeypatch.setenv("ESCROW_HOLD_TTL_SECONDS", bad_ttl)
        with pytest.raises(ImproperlyConfigured, match="ESCROW_HOLD_TTL_SECONDS"):
            hold_ttl_seconds()

    shipper_id = uuid4()
    Account.objects.create(kind="WALLET", owner_id=shipper_id, currency="ETB", balance_minor=5_000)
    token = e1_env["sign"](str(shipper_id), "SHIPPER")
    load_id = uuid4()

    with override_settings(ESCROW_HOLD_TTL_SECONDS=3600):
        resp = _post_hold(
            Client(),
            token,
            {"loadId": str(load_id), "amountMinor": 1_000},
            idempotency_key="idem-ttl-override-1",
        )
        assert resp.status_code == 201
        hold = Hold.objects.get(load_id=load_id)
        assert hold.expires_at == hold.created_at + timedelta(seconds=3600)

    bad_load = uuid4()
    with (
        override_settings(ESCROW_HOLD_TTL_SECONDS=0),
        pytest.raises(ImproperlyConfigured, match="ESCROW_HOLD_TTL_SECONDS"),
    ):
        _post_hold(
            Client(),
            token,
            {"loadId": str(bad_load), "amountMinor": 500},
            idempotency_key="idem-ttl-bad-1",
        )
    assert not Hold.objects.filter(load_id=bad_load).exists()
