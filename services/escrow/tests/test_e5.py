"""PostgreSQL-backed tests for E5 (POST /api/v1/escrow/wallets/me/topups)."""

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
    kid = "e5-test-key"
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
def e5_env(tmp_path_factory):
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

    directory = tmp_path_factory.mktemp("escrow-e5")
    db_secret = _write_private(directory / "db.secret", token_urlsafe(32))
    django_secret = _write_private(directory / "django.secret", token_urlsafe(48))

    schema = "escrow_e5_" + uuid4().hex
    jwks_doc, sign = _generate_jwks_and_signers()

    with pytest.MonkeyPatch.context() as env:
        env.setenv("ESCROW_DB_HOST", params.get("host", "localhost"))
        env.setenv("ESCROW_DB_PORT", params.get("port", "5432"))
        env.setenv("ESCROW_DB_USER", params.get("user", "postgres"))
        env.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
        env.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
        env.setenv("ESCROW_ALLOWED_HOSTS", "testserver,localhost")
        env.setenv("ESCROW_INSTANCE", "escrow-e5-test")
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
        overrides["FREIGHT_ENV"] = "lab"
        overrides["ALLOW_SYNTHETIC_TOPUP"] = True
        overrides["ESCROW_MAX_TOPUP_MINOR"] = 100_000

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


def _post_topup(client, token: str, payload: dict, idempotency_key: str | None = None):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    if idempotency_key is not None:
        headers["HTTP_IDEMPOTENCY_KEY"] = idempotency_key
    return client.post(
        "/api/v1/escrow/wallets/me/topups",
        data=json.dumps(payload),
        content_type="application/json",
        **headers,
    )


def test_e5_config_validation(monkeypatch):
    from django.core.exceptions import ImproperlyConfigured
    from freight_escrow.config import allow_synthetic_topup, max_topup_minor

    monkeypatch.delenv("ALLOW_SYNTHETIC_TOPUP", raising=False)
    assert allow_synthetic_topup() is False

    monkeypatch.setenv("ALLOW_SYNTHETIC_TOPUP", "maybe")
    with pytest.raises(ImproperlyConfigured, match="ALLOW_SYNTHETIC_TOPUP"):
        allow_synthetic_topup()

    monkeypatch.delenv("ESCROW_MAX_TOPUP_MINOR", raising=False)
    assert max_topup_minor(required_when_enabled=False) is None
    with pytest.raises(ImproperlyConfigured, match="ESCROW_MAX_TOPUP_MINOR"):
        max_topup_minor(required_when_enabled=True)

    for bad_max in ("0", "-10", "abc", "12.5"):
        monkeypatch.setenv("ESCROW_MAX_TOPUP_MINOR", bad_max)
        with pytest.raises(ImproperlyConfigured, match="ESCROW_MAX_TOPUP_MINOR"):
            max_topup_minor(required_when_enabled=True)

    monkeypatch.setenv("ESCROW_MAX_TOPUP_MINOR", "100")
    assert max_topup_minor(required_when_enabled=True) == 100


def test_e5_topup_success_subsequent_and_audit(e5_env):
    from django.db import connection
    from django.test import Client
    from freight_escrow.models import Account, LedgerEntry

    actor_id = uuid4()
    token = e5_env["sign"](str(actor_id), "SHIPPER")
    client = Client()

    r1 = _post_topup(client, token, {"amountMinor": 25_000}, idempotency_key="idem-e5-ok-1")
    assert r1.status_code == 201
    b1 = r1.json()
    assert b1["ownerId"] == str(actor_id)
    assert b1["currency"] == "ETB"
    assert b1["amountMinor"] == 25_000
    assert b1["balanceMinor"] == 25_000
    assert b1["version"] == 2

    wallet = Account.objects.get(kind="WALLET", owner_id=actor_id)
    assert wallet.currency == "ETB"
    assert wallet.balance_minor == 25_000

    faucet = Account.objects.get(kind="FAUCET", currency="ETB")
    assert faucet.balance_minor is None

    entries = list(LedgerEntry.objects.filter(txn_id=UUID(b1["txnId"])).order_by("amount_minor"))
    assert len(entries) == 2
    assert entries[0].account_id == faucet.id
    assert entries[0].amount_minor == -25_000
    assert entries[0].entry_type == "TOPUP"
    assert entries[1].account_id == wallet.id
    assert entries[1].amount_minor == 25_000
    assert entries[1].entry_type == "TOPUP"

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT action, resource_type, resource_id, outcome, http_status "
            "FROM audit_log WHERE resource_id = %s ORDER BY id DESC LIMIT 1",
            [str(wallet.id)],
        )
        assert cursor.fetchone() == ("WALLET_TOPUP", "account", str(wallet.id), "SUCCESS", 201)

    r2 = _post_topup(client, token, {"amountMinor": 10_000}, idempotency_key="idem-e5-ok-2")
    assert r2.status_code == 201
    assert r2.json()["balanceMinor"] == 35_000
    assert r2.json()["version"] == 3
    faucet.refresh_from_db()
    assert faucet.balance_minor is None


def test_e5_allowed_and_rejected_roles(e5_env):
    from django.db import connection
    from django.test import Client

    client = Client()
    for role in ("SHIPPER", "TRUCK_OWNER", "BROKER"):
        actor = uuid4()
        token = e5_env["sign"](str(actor), role)
        resp = _post_topup(
            client, token, {"amountMinor": 1_000}, idempotency_key=f"idem-allow-{role}"
        )
        assert resp.status_code == 201

    for role in ("ADMIN", "CUSTOMS_AGENT", "FINANCE_OFFICER"):
        actor = uuid4()
        token = e5_env["sign"](str(actor), role)
        resp = _post_topup(
            client, token, {"amountMinor": 1_000}, idempotency_key=f"idem-deny-{role}"
        )
        assert resp.status_code == 403
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT outcome, http_status FROM audit_log "
                "WHERE actor_id = %s AND action = 'WALLET_TOPUP'",
                [str(actor)],
            )
            assert cursor.fetchone() == ("DENIED", 403)

    svc_token = e5_env["sign"]("matching-service", "SERVICE")
    assert (
        _post_topup(
            client, svc_token, {"amountMinor": 1_000}, idempotency_key="idem-svc-deny"
        ).status_code
        == 403
    )


def test_e5_disabled_and_non_lab_env_rejected(e5_env):
    from django.test import Client, override_settings

    actor = uuid4()
    token = e5_env["sign"](str(actor), "SHIPPER")
    client = Client()

    with override_settings(ALLOW_SYNTHETIC_TOPUP=False):
        resp = _post_topup(client, token, {"amountMinor": 500}, idempotency_key="idem-disabled-1")
        assert resp.status_code == 403
        assert resp.json()["error"] == "SYNTHETIC_TOPUP_DISABLED"

    with override_settings(FREIGHT_ENV="production"):
        resp = _post_topup(client, token, {"amountMinor": 500}, idempotency_key="idem-prod-1")
        assert resp.status_code == 403
        assert resp.json()["error"] == "SYNTHETIC_TOPUP_DISABLED"


def test_e5_validation_idempotency_and_currency_enforcement(e5_env):
    from django.db import connection
    from django.test import Client
    from freight_escrow.models import Account, LedgerEntry

    actor = uuid4()
    token = e5_env["sign"](str(actor), "SHIPPER")
    client = Client()

    malformed = client.post(
        "/api/v1/escrow/wallets/me/topups",
        data="{bad-json",
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
        HTTP_IDEMPOTENCY_KEY="idem-e5-malformed-1",
    )
    assert malformed.status_code == 400

    for idx, bad_body in enumerate(
        [
            {},
            {"amountMinor": 0},
            {"amountMinor": -100},
            {"amountMinor": True},
            {"amountMinor": False},
            {"amountMinor": 100_001},
            {"amountMinor": 500, "currency": "USD"},
            {"amountMinor": 500, "ownerId": str(uuid4())},
            {"amountMinor": 500, "accountId": str(uuid4())},
        ]
    ):
        resp = _post_topup(client, token, bad_body, idempotency_key=f"idem-e5-bad-{idx}")
        assert resp.status_code == 422
        assert resp.json()["error"] == "VALIDATION_ERROR"

    assert _post_topup(client, token, {"amountMinor": 500}).status_code == 400
    assert (
        _post_topup(client, token, {"amountMinor": 500}, idempotency_key="short").status_code
        == 400
    )

    r1 = _post_topup(client, token, {"amountMinor": 2_000}, idempotency_key="idem-e5-replay-1")
    r2 = _post_topup(client, token, {"amountMinor": 2_000}, idempotency_key="idem-e5-replay-1")
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json() == r2.json()
    wallet = Account.objects.get(kind="WALLET", owner_id=actor)
    assert wallet.balance_minor == 2_000
    assert (
        LedgerEntry.objects.filter(account=wallet, entry_type="TOPUP")
        .values("txn_id")
        .distinct()
        .count()
        == 1
    )
    assert LedgerEntry.objects.filter(txn_id=UUID(r1.json()["txnId"])).count() == 2
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM audit_log "
            "WHERE actor_id = %s AND action = 'WALLET_TOPUP' AND resource_type = 'account' "
            "AND resource_id = %s AND outcome = 'SUCCESS' AND http_status = 201",
            [str(actor), str(wallet.id)],
        )
        assert cursor.fetchone()[0] == 1

    mismatch = _post_topup(
        client, token, {"amountMinor": 3_000}, idempotency_key="idem-e5-replay-1"
    )
    assert mismatch.status_code == 422

    usd_actor = uuid4()
    Account.objects.create(kind="WALLET", owner_id=usd_actor, currency="USD", balance_minor=0)
    usd_token = e5_env["sign"](str(usd_actor), "SHIPPER")
    cur_resp = _post_topup(
        client, usd_token, {"amountMinor": 500}, idempotency_key="idem-usd-reject"
    )
    assert cur_resp.status_code == 409
    assert cur_resp.json()["error"] == "CURRENCY_MISMATCH"


def test_e5_concurrent_topups_on_new_wallet(e5_env):
    from django.db import connections
    from django.test import Client
    from freight_escrow.models import Account, LedgerEntry

    actor = uuid4()
    token = e5_env["sign"](str(actor), "BROKER")
    barrier = Barrier(4)

    def attempt(idx: int) -> int:
        barrier.wait()
        try:
            resp = _post_topup(
                Client(),
                token,
                {"amountMinor": 1_500},
                idempotency_key=f"idem-e5-conc-{idx}",
            )
            return resp.status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(attempt, range(4)))

    assert statuses == [201, 201, 201, 201]
    wallet = Account.objects.get(kind="WALLET", owner_id=actor)
    assert wallet.currency == "ETB"
    assert wallet.balance_minor == 6_000
    assert wallet.version == 5
    txn_ids = list(
        LedgerEntry.objects.filter(account=wallet, entry_type="TOPUP")
        .values_list("txn_id", flat=True)
        .distinct()
    )
    assert len(txn_ids) == 4
    assert LedgerEntry.objects.filter(txn_id__in=txn_ids, entry_type="TOPUP").count() == 8
    for tid in txn_ids:
        assert (
            sum(LedgerEntry.objects.filter(txn_id=tid).values_list("amount_minor", flat=True)) == 0
        )
    faucet = Account.objects.get(kind="FAUCET", currency="ETB")
    assert faucet.balance_minor is None


def test_e5_enabled_without_valid_maximum_fails_safely(e5_env):
    from django.core.exceptions import ImproperlyConfigured
    from django.test import Client, override_settings
    from freight_escrow.models import Account

    actor = uuid4()
    token = e5_env["sign"](str(actor), "SHIPPER")
    client = Client()

    for idx, bad_max in enumerate((None, 0, -5, True, "abc")):
        with (
            override_settings(
                ALLOW_SYNTHETIC_TOPUP=True,
                FREIGHT_ENV="lab",
                ESCROW_MAX_TOPUP_MINOR=bad_max,
            ),
            pytest.raises(ImproperlyConfigured, match="ESCROW_MAX_TOPUP_MINOR"),
        ):
            _post_topup(client, token, {"amountMinor": 500}, idempotency_key=f"idem-bad-max-{idx}")

    assert not Account.objects.filter(owner_id=actor).exists()
