"""PostgreSQL-backed tests for I1 (GET /internal/v1/holds?loadId=...)."""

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
    kid = "i1-test-key"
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

    def sign(sub: str, role: str, audience: str = "freight-internal") -> str:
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
def i1_env(tmp_path_factory):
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

    directory = tmp_path_factory.mktemp("escrow-i1")
    db_secret = _write_private(directory / "db.secret", token_urlsafe(32))
    django_secret = _write_private(directory / "django.secret", token_urlsafe(48))

    schema = "escrow_i1_" + uuid4().hex
    jwks_doc, sign = _generate_jwks_and_signers()

    with pytest.MonkeyPatch.context() as env:
        env.setenv("ESCROW_DB_HOST", params.get("host", "localhost"))
        env.setenv("ESCROW_DB_PORT", params.get("port", "5432"))
        env.setenv("ESCROW_DB_USER", params.get("user", "postgres"))
        env.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
        env.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
        env.setenv("ESCROW_ALLOWED_HOSTS", "testserver,localhost")
        env.setenv("ESCROW_INSTANCE", "escrow-i1-test")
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


def _create_sample_hold():
    from freight_escrow.models import Account, Hold

    shipper_id = uuid4()
    load_id = uuid4()
    hold_acct = Account.objects.create(
        kind="HOLD", owner_id=None, currency="ETB", balance_minor=42_000
    )
    hold = Hold.objects.create(
        load_id=load_id,
        shipper_id=shipper_id,
        account=hold_acct,
        amount_minor=42_000,
        currency="ETB",
        status="HELD",
    )
    return shipper_id, load_id, hold


def test_i1_matching_service_lookup_and_validation(i1_env, monkeypatch):
    from django.test import Client

    shipper_id, load_id, hold = _create_sample_hold()
    matching_token = i1_env["sign"]("matching-service", "SERVICE", "freight-internal")

    monkeypatch.setenv("ESCROW_LISTENER_ROLE", "internal")
    monkeypatch.setenv("ESCROW_INTERNAL_ALLOWED_CALLERS", "matching-service")
    client = Client()

    resp = client.get(
        f"/internal/v1/holds?loadId={load_id}",
        HTTP_AUTHORIZATION=f"Bearer {matching_token}",
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "holdId": str(hold.id),
        "shipperId": str(shipper_id),
        "amountMinor": 42_000,
        "status": "HELD",
    }

    missing_hold = client.get(
        f"/internal/v1/holds?loadId={uuid4()}",
        HTTP_AUTHORIZATION=f"Bearer {matching_token}",
    )
    assert missing_hold.status_code == 404
    assert missing_hold.json()["error"] == "HOLD_NOT_FOUND"

    missing_param = client.get(
        "/internal/v1/holds",
        HTTP_AUTHORIZATION=f"Bearer {matching_token}",
    )
    assert missing_param.status_code == 400
    assert missing_param.json()["error"] == "VALIDATION_ERROR"

    bad_param = client.get(
        "/internal/v1/holds?loadId=not-a-uuid",
        HTTP_AUTHORIZATION=f"Bearer {matching_token}",
    )
    assert bad_param.status_code == 400
    assert bad_param.json()["error"] == "VALIDATION_ERROR"


def test_i1_listener_and_caller_security(i1_env, monkeypatch):
    from django.test import Client

    _, load_id, _ = _create_sample_hold()
    matching_token = i1_env["sign"]("matching-service", "SERVICE", "freight-internal")
    other_service_token = i1_env["sign"]("shipment-event-service", "SERVICE", "freight-internal")
    user_token = i1_env["sign"](str(uuid4()), "SHIPPER", "freight-api")

    monkeypatch.setenv("ESCROW_LISTENER_ROLE", "public")
    monkeypatch.setenv("ESCROW_INTERNAL_ALLOWED_CALLERS", "matching-service")
    public_client = Client()
    assert (
        public_client.get(
            f"/internal/v1/holds?loadId={load_id}",
            HTTP_AUTHORIZATION=f"Bearer {matching_token}",
        ).status_code
        == 404
    )

    monkeypatch.setenv("ESCROW_LISTENER_ROLE", "internal")
    monkeypatch.setenv("ESCROW_INTERNAL_ALLOWED_CALLERS", "matching-service")
    internal_client = Client()
    assert (
        internal_client.get(
            f"/internal/v1/holds?loadId={load_id}",
            HTTP_AUTHORIZATION=f"Bearer {user_token}",
        ).status_code
        == 401
    )
    assert (
        internal_client.get(
            f"/internal/v1/holds?loadId={load_id}",
            HTTP_AUTHORIZATION=f"Bearer {other_service_token}",
        ).status_code
        == 403
    )

    for env_value in (None, "", "   "):
        if env_value is None:
            monkeypatch.delenv("ESCROW_INTERNAL_ALLOWED_CALLERS", raising=False)
        else:
            monkeypatch.setenv("ESCROW_INTERNAL_ALLOWED_CALLERS", env_value)
        deny_client = Client()
        assert (
            deny_client.get(
                f"/internal/v1/holds?loadId={load_id}",
                HTTP_AUTHORIZATION=f"Bearer {matching_token}",
            ).status_code
            == 403
        )
