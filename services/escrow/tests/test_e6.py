"""PostgreSQL-backed tests for E6 (GET /api/v1/settlements)."""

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
    kid = "e6-test-key"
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
def e6_env(tmp_path_factory):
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
        pytest.skip("Escrow E6 tests require a disposable ledger_db")

    directory = tmp_path_factory.mktemp("escrow-e6")
    db_secret = _write_private(directory / "db.secret", token_urlsafe(32))
    django_secret = _write_private(directory / "django.secret", token_urlsafe(48))

    schema = "escrow_e6_" + uuid4().hex
    jwks_doc, sign = _generate_jwks_and_signers()

    with pytest.MonkeyPatch.context() as env:
        env.setenv("ESCROW_DB_HOST", params.get("host", "localhost"))
        env.setenv("ESCROW_DB_PORT", params.get("port", "5432"))
        env.setenv("ESCROW_DB_USER", params.get("user", "postgres"))
        env.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
        env.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
        env.setenv("ESCROW_ALLOWED_HOSTS", "testserver,localhost")
        env.setenv("ESCROW_INSTANCE", "escrow-e6-test")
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


def _seed_settlement(
    *,
    shipper_id=None,
    truck_owner_id=None,
    broker_id=None,
    status="PENDING",
    amount_minor=10_000,
    created_at=None,
):
    from django.utils import timezone
    from freight_escrow.models import Account, Hold, Settlement

    shipper = shipper_id or uuid4()
    owner = truck_owner_id or uuid4()
    load_id = uuid4()
    ts = created_at or timezone.now()
    hold_acct = Account.objects.create(
        kind="HOLD", owner_id=shipper, currency="ETB", balance_minor=amount_minor
    )
    hold = Hold.objects.create(
        load_id=load_id,
        shipper_id=shipper,
        account=hold_acct,
        amount_minor=amount_minor,
        currency="ETB",
        status="HELD",
    )
    commission_bps = 250 if broker_id is not None else 0
    return Settlement.objects.create(
        load_id=load_id,
        hold=hold,
        award_id=uuid4(),
        shipper_id=shipper,
        truck_owner_id=owner,
        broker_id=broker_id,
        amount_minor=amount_minor,
        commission_bps=commission_bps,
        status=status,
        created_at=ts,
    )


def test_e6_authorization_and_party_scoping(e6_env):
    from django.test import Client

    client = Client()
    assert client.get("/api/v1/settlements").status_code == 401
    assert (
        client.get("/api/v1/settlements", HTTP_AUTHORIZATION="Bearer bad-token").status_code == 401
    )

    for role in ("ADMIN", "CUSTOMS_AGENT", "SERVICE"):
        token = e6_env["sign"](str(uuid4()), role)
        assert (
            client.get("/api/v1/settlements", HTTP_AUTHORIZATION=f"Bearer {token}").status_code
            == 403
        )

    shipper = uuid4()
    owner = uuid4()
    broker = uuid4()
    multi_user = uuid4()

    s1 = _seed_settlement(shipper_id=shipper, truck_owner_id=owner, broker_id=broker)
    s2 = _seed_settlement(shipper_id=multi_user, truck_owner_id=uuid4(), broker_id=None)
    s3 = _seed_settlement(shipper_id=uuid4(), truck_owner_id=multi_user, broker_id=None)
    s4 = _seed_settlement(shipper_id=uuid4(), truck_owner_id=uuid4(), broker_id=multi_user)

    finance_token = e6_env["sign"](str(uuid4()), "FINANCE_OFFICER")
    r_fin = client.get("/api/v1/settlements", HTTP_AUTHORIZATION=f"Bearer {finance_token}")
    assert r_fin.status_code == 200
    fin_ids = {item["settlementId"] for item in r_fin.json()["items"]}
    assert {str(s1.id), str(s2.id), str(s3.id), str(s4.id)}.issubset(fin_ids)

    for actor, role in ((shipper, "SHIPPER"), (owner, "TRUCK_OWNER"), (broker, "BROKER")):
        token = e6_env["sign"](str(actor), role)
        resp = client.get("/api/v1/settlements", HTTP_AUTHORIZATION=f"Bearer {token}")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert [item["settlementId"] for item in items] == [str(s1.id)]
        if role == "SHIPPER":
            assert "paidBrokerMinor" in items[0]
            assert "amountMinor" in items[0]
        elif role == "TRUCK_OWNER":
            assert "paidOwnerMinor" in items[0]
            for hidden in ("amountMinor", "commissionBps", "paidBrokerMinor", "remainderMinor"):
                assert hidden not in items[0]
        elif role == "BROKER":
            assert "paidBrokerMinor" in items[0]
            for hidden in ("amountMinor", "commissionBps", "paidOwnerMinor", "remainderMinor"):
                assert hidden not in items[0]

    multi_token = e6_env["sign"](str(multi_user), "SHIPPER")
    r_multi = client.get("/api/v1/settlements", HTTP_AUTHORIZATION=f"Bearer {multi_token}")
    assert r_multi.status_code == 200
    multi_ids = {item["settlementId"] for item in r_multi.json()["items"]}
    assert multi_ids == {str(s2.id), str(s3.id), str(s4.id)}
    assert str(s1.id) not in multi_ids


def test_e6_filters_validation_and_item_schema(e6_env):
    from django.test import Client

    client = Client()
    shipper = uuid4()
    other_shipper = uuid4()

    s_pending = _seed_settlement(shipper_id=shipper, status="PENDING")
    s_disputed = _seed_settlement(shipper_id=shipper, status="DISPUTED")
    s_released = _seed_settlement(shipper_id=shipper, status="RELEASED")
    s_refunded = _seed_settlement(shipper_id=shipper, status="REFUNDED")
    s_other = _seed_settlement(shipper_id=other_shipper, status="PENDING")

    token = e6_env["sign"](str(shipper), "SHIPPER")

    for st, expected_id in (
        ("PENDING", s_pending.id),
        ("DISPUTED", s_disputed.id),
        ("RELEASED", s_released.id),
        ("REFUNDED", s_refunded.id),
    ):
        resp = client.get(
            f"/api/v1/settlements?status={st}", HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        assert [i["settlementId"] for i in resp.json()["items"]] == [str(expected_id)]

    r_load = client.get(
        f"/api/v1/settlements?loadId={s_disputed.load_id}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert r_load.status_code == 200
    assert len(r_load.json()["items"]) == 1
    assert set(r_load.json()["items"][0]) == {
        "settlementId",
        "loadId",
        "holdId",
        "awardId",
        "shipperId",
        "truckOwnerId",
        "brokerId",
        "amountMinor",
        "commissionBps",
        "paidOwnerMinor",
        "paidBrokerMinor",
        "remainderMinor",
        "releaseTrigger",
        "status",
        "releasedAt",
        "createdAt",
    }

    r_combo = client.get(
        f"/api/v1/settlements?status=DISPUTED&loadId={s_disputed.load_id}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert r_combo.status_code == 200
    assert [i["settlementId"] for i in r_combo.json()["items"]] == [str(s_disputed.id)]

    r_cross = client.get(
        f"/api/v1/settlements?loadId={s_other.load_id}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert r_cross.status_code == 200
    assert r_cross.json()["items"] == []

    for bad_query in (
        "status=INVALID",
        "loadId=not-a-uuid",
        f"shipperId={other_shipper}",
        "unknown=1",
    ):
        resp = client.get(
            f"/api/v1/settlements?{bad_query}", HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "VALIDATION_ERROR"


def test_e6_pagination_and_no_side_effects(e6_env):
    from django.db import connection
    from django.test import Client
    from django.utils import timezone
    from freight_escrow.models import Account, Hold, LedgerEntry, Settlement, SettlementCase

    shipper = uuid4()
    base = timezone.now()
    created = [
        _seed_settlement(shipper_id=shipper, created_at=base + timedelta(seconds=i))
        for i in range(3)
    ]

    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        audit_before = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM idempotency_keys")
        idem_before = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM outbox")
        outbox_before = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM processed_events")
        proc_before = cursor.fetchone()[0]

    accts_before = Account.objects.count()
    holds_before = Hold.objects.count()
    settlements_before = Settlement.objects.count()
    ledger_before = LedgerEntry.objects.count()
    cases_before = SettlementCase.objects.count()

    client = Client()
    token = e6_env["sign"](str(shipper), "SHIPPER")

    p1 = client.get("/api/v1/settlements?limit=2", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert p1.status_code == 200
    b1 = p1.json()
    assert len(b1["items"]) == 2
    assert b1["nextCursor"] is not None

    p2 = client.get(
        f"/api/v1/settlements?limit=2&cursor={b1['nextCursor']}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert p2.status_code == 200
    b2 = p2.json()
    assert len(b2["items"]) == 1
    assert b2["nextCursor"] is None

    ordered_ids = [i["settlementId"] for i in b1["items"]] + [
        i["settlementId"] for i in b2["items"]
    ]
    assert ordered_ids == [str(created[2].id), str(created[1].id), str(created[0].id)]

    assert (
        client.get(
            "/api/v1/settlements?cursor=bad-cursor", HTTP_AUTHORIZATION=f"Bearer {token}"
        ).status_code
        == 400
    )
    assert (
        client.get(
            "/api/v1/settlements?limit=101", HTTP_AUTHORIZATION=f"Bearer {token}"
        ).status_code
        == 400
    )

    assert Account.objects.count() == accts_before
    assert Hold.objects.count() == holds_before
    assert Settlement.objects.count() == settlements_before
    assert LedgerEntry.objects.count() == ledger_before
    assert SettlementCase.objects.count() == cases_before
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        assert cursor.fetchone()[0] == audit_before
        cursor.execute("SELECT COUNT(*) FROM idempotency_keys")
        assert cursor.fetchone()[0] == idem_before
        cursor.execute("SELECT COUNT(*) FROM outbox")
        assert cursor.fetchone()[0] == outbox_before
        cursor.execute("SELECT COUNT(*) FROM processed_events")
        assert cursor.fetchone()[0] == proc_before


def test_e6_released_settlement_serialization(e6_env):
    from django.test import Client
    from django.utils import timezone

    shipper = uuid4()
    owner = uuid4()
    broker = uuid4()
    released_ts = timezone.now()

    released = _seed_settlement(
        shipper_id=shipper,
        truck_owner_id=owner,
        broker_id=broker,
        status="RELEASED",
        amount_minor=10_000,
    )
    released.paid_owner_minor = 9_750
    released.paid_broker_minor = 250
    released.remainder_minor = 0
    released.release_trigger = "SHIPPER_CONFIRM"
    released.released_at = released_ts
    released.save(
        update_fields=[
            "paid_owner_minor",
            "paid_broker_minor",
            "remainder_minor",
            "release_trigger",
            "released_at",
        ]
    )

    token = e6_env["sign"](str(shipper), "SHIPPER")
    resp = Client().get(
        f"/api/v1/settlements?loadId={released.load_id}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["settlementId"] == str(released.id)
    assert item["brokerId"] == str(broker)
    assert item["amountMinor"] == 10_000
    assert item["commissionBps"] == 250
    assert item["paidOwnerMinor"] == 9_750
    assert item["paidBrokerMinor"] == 250
    assert item["remainderMinor"] == 0
    assert item["releaseTrigger"] == "SHIPPER_CONFIRM"
    assert item["status"] == "RELEASED"
    assert item["releasedAt"] == released_ts.astimezone(UTC).isoformat().replace("+00:00", "Z")
