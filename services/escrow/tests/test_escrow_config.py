import importlib
import json
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _write_secret(path: Path, value: str) -> Path:
    path.write_text(value, encoding="utf-8")
    path.chmod(0o600)
    return path


def _configure_escrow_env(monkeypatch, tmp_path: Path) -> None:
    db_secret = _write_secret(tmp_path / "db.secret", token_urlsafe(32))
    django_secret = _write_secret(tmp_path / "django.secret", token_urlsafe(48))
    monkeypatch.setenv("ESCROW_DB_HOST", "ledger-db")
    monkeypatch.setenv("ESCROW_DB_PORT", "5432")
    monkeypatch.setenv("ESCROW_DB_USER", "freight_escrow")
    monkeypatch.setenv("ESCROW_DB_PASSWORD_FILE", str(db_secret))
    monkeypatch.setenv("ESCROW_DJANGO_SECRET_FILE", str(django_secret))
    monkeypatch.setenv("ESCROW_ALLOWED_HOSTS", "escrow,localhost,testserver")
    monkeypatch.setenv("ESCROW_INSTANCE", "escrow-test-1")
    monkeypatch.setenv("ESCROW_JWKS_URL", "http://auth-service:8000/.well-known/jwks.json")


def _generate_jwks_and_signers():
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kid = "test-key-1"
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

    def sign(sub: str, role: str, audience: str) -> str:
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


def test_escrow_settings_and_verifiers(monkeypatch, tmp_path):
    _configure_escrow_env(monkeypatch, tmp_path)
    if "freight_escrow.settings" in sys.modules:
        settings_mod = importlib.reload(sys.modules["freight_escrow.settings"])
    else:
        settings_mod = importlib.import_module("freight_escrow.settings")

    assert settings_mod.DATABASES["default"]["ENGINE"] == "django.db.backends.postgresql"
    assert settings_mod.DATABASES["default"]["NAME"] == "ledger_db"
    assert settings_mod.DATABASES["default"]["HOST"] == "ledger-db"
    assert settings_mod.DATABASES["default"]["PORT"] == 5432
    assert settings_mod.DATABASES["default"]["USER"] == "freight_escrow"

    assert "freight_platform.apps.FreightPlatformConfig" in settings_mod.INSTALLED_APPS
    assert "freight_escrow" in settings_mod.INSTALLED_APPS
    assert "freight_platform.correlation.CorrelationMiddleware" in settings_mod.MIDDLEWARE
    assert "freight_escrow.listeners.escrow_listener_middleware" in settings_mod.MIDDLEWARE
    assert "freight_platform.audit.AuditMiddleware" in settings_mod.MIDDLEWARE
    assert settings_mod.REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"] == [
        "freight_platform.authentication.BearerAuthentication"
    ]
    assert (
        settings_mod.REST_FRAMEWORK["EXCEPTION_HANDLER"]
        == "freight_platform.errors.drf_exception_handler"
    )

    assert settings_mod.FREIGHT_TOKEN_VERIFIER.audience == "freight-api"
    assert settings_mod.FREIGHT_INTERNAL_TOKEN_VERIFIER.audience == "freight-internal"
    assert callable(settings_mod.FREIGHT_TOKEN_PRINCIPAL_FACTORY)


def test_cross_audience_tokens_rejected():
    from freight_platform.errors import PlatformError
    from freight_platform.jwt import JwksCache, TokenVerifier
    from freight_platform.listeners import INTERNAL_AUDIENCE, PUBLIC_AUDIENCE

    jwks_doc, sign = _generate_jwks_and_signers()
    cache = JwksCache("https://auth.example.test/.well-known/jwks.json", fetch=lambda _: jwks_doc)
    public_verifier = TokenVerifier(cache, audience=PUBLIC_AUDIENCE)
    internal_verifier = TokenVerifier(cache, audience=INTERNAL_AUDIENCE)

    user_token = sign(str(uuid4()), "SHIPPER", PUBLIC_AUDIENCE)
    service_token = sign("matching-service", "SERVICE", INTERNAL_AUDIENCE)

    assert public_verifier.verify(user_token)["aud"] == PUBLIC_AUDIENCE
    assert internal_verifier.verify(service_token)["aud"] == INTERNAL_AUDIENCE

    with pytest.raises(PlatformError) as pub_exc:
        public_verifier.verify(service_token)
    assert pub_exc.value.status_code == 401

    with pytest.raises(PlatformError) as int_exc:
        internal_verifier.verify(user_token)
    assert int_exc.value.status_code == 401


def test_principal_from_claims_user_service_and_invalid():
    from freight_escrow.auth import principal_from_claims
    from freight_platform.errors import PlatformError

    user_id = str(uuid4())
    user_principal = principal_from_claims({"sub": user_id, "roles": ["SHIPPER"]})
    assert user_principal.pk == UUID(user_id)
    assert user_principal.role == "SHIPPER"
    assert user_principal.is_authenticated is True

    svc_principal = principal_from_claims({"sub": "matching-service", "roles": ["SERVICE"]})
    assert svc_principal.pk == uuid5(NAMESPACE_URL, "freight-auth:service:matching-service")
    assert svc_principal.sub == "matching-service"
    assert svc_principal.role == "SERVICE"
    assert svc_principal.is_authenticated is True

    for bad_claims in (
        {"sub": "", "roles": ["SHIPPER"]},
        {"sub": "not-a-uuid", "roles": ["SHIPPER"]},
        {"sub": user_id, "roles": []},
        {"sub": user_id, "roles": ["SHIPPER", "ADMIN"]},
        {"sub": user_id, "roles": ["UNKNOWN_ROLE"]},
    ):
        with pytest.raises(PlatformError) as exc:
            principal_from_claims(bad_claims)
        assert exc.value.status_code == 401


def test_listener_guards_enforce_route_and_role_separation(monkeypatch, tmp_path):
    _configure_escrow_env(monkeypatch, tmp_path)
    import django
    from django.conf import settings
    from django.test import override_settings
    from freight_escrow.auth import build_verifiers
    from freight_escrow.listeners import build_escrow_guards
    from freight_platform.errors import PlatformError
    from freight_platform.listeners import INTERNAL_AUDIENCE, PUBLIC_AUDIENCE

    if not settings.configured:
        settings_mod = importlib.import_module("freight_escrow.settings")
        settings.configure(
            SECRET_KEY=settings_mod.SECRET_KEY,
            ALLOWED_HOSTS=settings_mod.ALLOWED_HOSTS,
            ROOT_URLCONF=settings_mod.ROOT_URLCONF,
            INSTALLED_APPS=settings_mod.INSTALLED_APPS,
            MIDDLEWARE=settings_mod.MIDDLEWARE,
            DATABASES=settings_mod.DATABASES,
        )
        django.setup()

    jwks_doc, sign = _generate_jwks_and_signers()
    cache, pub_v, int_v = build_verifiers("https://auth.example.test/.well-known/jwks.json")
    monkeypatch.setattr(cache, "fetch", lambda _: jwks_doc)
    monkeypatch.setenv("ESCROW_INTERNAL_ALLOWED_CALLERS", "matching-service,shipment-event-service")

    user_token = sign(str(uuid4()), "SHIPPER", PUBLIC_AUDIENCE)
    service_token = sign("matching-service", "SERVICE", INTERNAL_AUDIENCE)
    other_service_token = sign("other-service", "SERVICE", INTERNAL_AUDIENCE)

    with override_settings(
        FREIGHT_TOKEN_VERIFIER=pub_v,
        FREIGHT_INTERNAL_TOKEN_VERIFIER=int_v,
    ):
        public_guard, internal_guard = build_escrow_guards()

        assert public_guard.spec.port == 8000
        assert public_guard.spec.route_prefix == "/api/v1/"
        assert internal_guard.spec.port == 9000
        assert internal_guard.spec.route_prefix == "/internal/v1/"

        assert public_guard.check_request("/api/v1/escrow/holds", f"Bearer {user_token}")[
            "roles"
        ] == ["SHIPPER"]
        with pytest.raises(PlatformError) as exc:
            public_guard.check_request("/internal/v1/holds", f"Bearer {service_token}")
        assert exc.value.status_code == 404

        assert (
            internal_guard.check_request("/internal/v1/holds", f"Bearer {service_token}")["sub"]
            == "matching-service"
        )
        with pytest.raises(PlatformError) as exc:
            internal_guard.check_request("/api/v1/escrow/holds", f"Bearer {user_token}")
        assert exc.value.status_code == 404

        with pytest.raises(PlatformError) as exc:
            internal_guard.check_request("/internal/v1/holds", f"Bearer {other_service_token}")
        assert exc.value.status_code == 403


def test_escrow_listener_middleware_integration(monkeypatch, tmp_path):
    _configure_escrow_env(monkeypatch, tmp_path)
    import django
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured
    from django.http import JsonResponse
    from django.test import RequestFactory, override_settings
    from freight_escrow.auth import build_verifiers
    from freight_escrow.listeners import escrow_listener_middleware
    from freight_platform.listeners import INTERNAL_AUDIENCE, PUBLIC_AUDIENCE

    if not settings.configured:
        settings_mod = importlib.import_module("freight_escrow.settings")
        settings.configure(
            SECRET_KEY=settings_mod.SECRET_KEY,
            ALLOWED_HOSTS=settings_mod.ALLOWED_HOSTS,
            ROOT_URLCONF=settings_mod.ROOT_URLCONF,
            INSTALLED_APPS=settings_mod.INSTALLED_APPS,
            MIDDLEWARE=settings_mod.MIDDLEWARE,
            DATABASES=settings_mod.DATABASES,
        )
        django.setup()

    jwks_doc, sign = _generate_jwks_and_signers()
    cache, pub_v, int_v = build_verifiers("https://auth.example.test/.well-known/jwks.json")
    monkeypatch.setattr(cache, "fetch", lambda _: jwks_doc)

    rf = RequestFactory()
    called = []

    def view(request):
        called.append(request.path)
        return JsonResponse({"claims": request.token_claims}, status=200)

    user_token = sign(str(uuid4()), "SHIPPER", PUBLIC_AUDIENCE)
    pub_service_token = sign("matching-service", "SERVICE", PUBLIC_AUDIENCE)
    int_service_token = sign("matching-service", "SERVICE", INTERNAL_AUDIENCE)
    int_user_token = sign(str(uuid4()), "SHIPPER", INTERNAL_AUDIENCE)
    unlisted_service_token = sign("other-service", "SERVICE", INTERNAL_AUDIENCE)

    with override_settings(
        FREIGHT_TOKEN_VERIFIER=pub_v,
        FREIGHT_INTERNAL_TOKEN_VERIFIER=int_v,
    ):
        monkeypatch.setenv("ESCROW_LISTENER_ROLE", "public")
        public_mw = escrow_listener_middleware(view)

        resp = public_mw(rf.get("/api/v1/escrow/holds", HTTP_AUTHORIZATION=f"Bearer {user_token}"))
        assert resp.status_code == 200
        assert json.loads(resp.content)["claims"]["roles"] == ["SHIPPER"]
        assert called == ["/api/v1/escrow/holds"]

        called.clear()
        assert (
            public_mw(
                rf.get("/internal/v1/holds", HTTP_AUTHORIZATION=f"Bearer {int_service_token}")
            ).status_code
            == 404
        )
        assert (
            public_mw(
                rf.get("/api/v1/escrow/holds", HTTP_AUTHORIZATION=f"Bearer {pub_service_token}")
            ).status_code
            == 403
        )
        assert (
            public_mw(
                rf.get("/api/v1/escrow/holds", HTTP_AUTHORIZATION=f"Bearer {int_service_token}")
            ).status_code
            == 401
        )
        assert called == []

        monkeypatch.setenv("ESCROW_LISTENER_ROLE", "internal")
        monkeypatch.setenv("ESCROW_INTERNAL_ALLOWED_CALLERS", "matching-service")
        internal_mw = escrow_listener_middleware(view)

        resp = internal_mw(
            rf.get("/internal/v1/holds", HTTP_AUTHORIZATION=f"Bearer {int_service_token}")
        )
        assert resp.status_code == 200
        body = json.loads(resp.content)
        assert body["claims"]["sub"] == "matching-service"
        assert body["claims"]["roles"] == ["SERVICE"]
        assert called == ["/internal/v1/holds"]

        called.clear()
        assert (
            internal_mw(
                rf.get("/api/v1/escrow/holds", HTTP_AUTHORIZATION=f"Bearer {user_token}")
            ).status_code
            == 404
        )
        assert (
            internal_mw(
                rf.get("/internal/v1/holds", HTTP_AUTHORIZATION=f"Bearer {user_token}")
            ).status_code
            == 401
        )
        assert (
            internal_mw(
                rf.get("/internal/v1/holds", HTTP_AUTHORIZATION=f"Bearer {int_user_token}")
            ).status_code
            == 403
        )
        assert (
            internal_mw(
                rf.get("/internal/v1/holds", HTTP_AUTHORIZATION=f"Bearer {unlisted_service_token}")
            ).status_code
            == 403
        )
        assert called == []

        monkeypatch.setenv("ESCROW_LISTENER_ROLE", "invalid")
        with pytest.raises(ImproperlyConfigured, match="ESCROW_LISTENER_ROLE"):
            escrow_listener_middleware(view)


def test_internal_allowed_callers_defaults_to_deny_all(monkeypatch, tmp_path):
    _configure_escrow_env(monkeypatch, tmp_path)
    import django
    from django.conf import settings
    from django.http import JsonResponse
    from django.test import RequestFactory, override_settings
    from freight_escrow.auth import build_verifiers
    from freight_escrow.listeners import _allowed_internal_callers, escrow_listener_middleware
    from freight_platform.listeners import INTERNAL_AUDIENCE, PUBLIC_AUDIENCE

    if not settings.configured:
        settings_mod = importlib.import_module("freight_escrow.settings")
        settings.configure(
            SECRET_KEY=settings_mod.SECRET_KEY,
            ALLOWED_HOSTS=settings_mod.ALLOWED_HOSTS,
            ROOT_URLCONF=settings_mod.ROOT_URLCONF,
            INSTALLED_APPS=settings_mod.INSTALLED_APPS,
            MIDDLEWARE=settings_mod.MIDDLEWARE,
            DATABASES=settings_mod.DATABASES,
        )
        django.setup()

    jwks_doc, sign = _generate_jwks_and_signers()
    cache, pub_v, int_v = build_verifiers("https://auth.example.test/.well-known/jwks.json")
    monkeypatch.setattr(cache, "fetch", lambda _: jwks_doc)

    rf = RequestFactory()
    called = []

    def view(request):
        called.append(request.path)
        return JsonResponse({"ok": True}, status=200)

    matching_token = sign("matching-service", "SERVICE", INTERNAL_AUDIENCE)
    other_token = sign("other-service", "SERVICE", INTERNAL_AUDIENCE)
    public_user_token = sign(str(uuid4()), "SHIPPER", PUBLIC_AUDIENCE)

    with override_settings(
        FREIGHT_TOKEN_VERIFIER=pub_v,
        FREIGHT_INTERNAL_TOKEN_VERIFIER=int_v,
    ):
        monkeypatch.setenv("ESCROW_LISTENER_ROLE", "internal")

        for env_value in (None, "", "   "):
            if env_value is None:
                monkeypatch.delenv("ESCROW_INTERNAL_ALLOWED_CALLERS", raising=False)
            else:
                monkeypatch.setenv("ESCROW_INTERNAL_ALLOWED_CALLERS", env_value)

            assert _allowed_internal_callers() == ()
            internal_mw = escrow_listener_middleware(view)
            resp = internal_mw(
                rf.get("/internal/v1/holds", HTTP_AUTHORIZATION=f"Bearer {matching_token}")
            )
            assert resp.status_code == 403
            assert called == []

        monkeypatch.setenv("ESCROW_INTERNAL_ALLOWED_CALLERS", "matching-service")
        assert _allowed_internal_callers() == ("matching-service",)
        internal_mw = escrow_listener_middleware(view)

        assert (
            internal_mw(
                rf.get("/internal/v1/holds", HTTP_AUTHORIZATION=f"Bearer {matching_token}")
            ).status_code
            == 200
        )
        assert called == ["/internal/v1/holds"]
        assert (
            internal_mw(
                rf.get("/internal/v1/holds", HTTP_AUTHORIZATION=f"Bearer {other_token}")
            ).status_code
            == 403
        )
        assert (
            internal_mw(
                rf.get("/internal/v1/holds", HTTP_AUTHORIZATION=f"Bearer {public_user_token}")
            ).status_code
            == 401
        )


def test_escrow_health_and_ready_endpoints(monkeypatch, tmp_path):
    _configure_escrow_env(monkeypatch, tmp_path)
    import django
    from django.conf import settings
    from django.db import connection
    from django.test import Client, override_settings

    if "freight_escrow.settings" in sys.modules:
        settings_mod = importlib.reload(sys.modules["freight_escrow.settings"])
    else:
        settings_mod = importlib.import_module("freight_escrow.settings")

    if not settings.configured:
        settings.configure(
            SECRET_KEY=settings_mod.SECRET_KEY,
            ALLOWED_HOSTS=settings_mod.ALLOWED_HOSTS,
            ROOT_URLCONF=settings_mod.ROOT_URLCONF,
            INSTALLED_APPS=settings_mod.INSTALLED_APPS,
            MIDDLEWARE=settings_mod.MIDDLEWARE,
            DATABASES=settings_mod.DATABASES,
        )
        django.setup()

    class _FakeCursor:
        def execute(self, sql):
            assert sql == "SELECT 1"

        def fetchone(self):
            return (1,)

    @contextmanager
    def _fake_cursor():
        yield _FakeCursor()

    monkeypatch.setattr(connection, "cursor", _fake_cursor)

    with override_settings(
        INSTALLED_APPS=settings_mod.INSTALLED_APPS,
        MIDDLEWARE=settings_mod.MIDDLEWARE,
        FREIGHT_TOKEN_VERIFIER=settings_mod.FREIGHT_TOKEN_VERIFIER,
        FREIGHT_INTERNAL_TOKEN_VERIFIER=settings_mod.FREIGHT_INTERNAL_TOKEN_VERIFIER,
        ROOT_URLCONF="freight_escrow.urls",
        ALLOWED_HOSTS=["testserver", "localhost"],
    ):
        urls_mod = importlib.import_module("freight_escrow.urls")
        client = Client()

        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json() == {"status": "ok"}

        ready_resp = client.get("/ready")
        assert ready_resp.status_code == 200
        assert ready_resp.json() == {"status": "ready"}

        urls_mod.shutdown.begin_shutdown()
        not_ready_resp = client.get("/ready")
        assert not_ready_resp.status_code == 503
        assert not_ready_resp.json() == {"status": "not_ready"}


def test_escrow_config_rejects_bad_port(monkeypatch):
    from django.core.exceptions import ImproperlyConfigured
    from freight_escrow.config import database_port

    monkeypatch.setenv("ESCROW_DB_PORT", "invalid")
    with pytest.raises(ImproperlyConfigured, match="ESCROW_DB_PORT"):
        database_port()


def test_escrow_server_registration_and_role_validation(monkeypatch):
    from django.core.exceptions import ImproperlyConfigured
    from freight_escrow.server import listener_role_from_env, registration
    from freight_platform.config import PlatformSettings

    monkeypatch.setenv("INFRA_CONSUL_URL", "http://consul:8500")
    monkeypatch.setenv("INFRA_RABBITMQ_HOST", "rabbitmq")
    monkeypatch.setenv("INFRA_REDIS_HOST", "redis")
    platform_settings = PlatformSettings.load()

    monkeypatch.delenv("ESCROW_LISTENER_ROLE", raising=False)
    assert listener_role_from_env() == "public"

    monkeypatch.setenv("ESCROW_LISTENER_ROLE", "internal")
    assert listener_role_from_env() == "internal"

    monkeypatch.setenv("ESCROW_LISTENER_ROLE", "bogus")
    with pytest.raises(ImproperlyConfigured):
        listener_role_from_env()

    pub_record = registration("public", "escrow-1", "10.0.0.10", platform_settings)
    assert pub_record["Name"] == "escrow"
    assert pub_record["ID"] == "escrow-escrow-1"
    assert pub_record["Port"] == 8000
    assert pub_record["Check"]["HTTP"] == "http://10.0.0.10:8000/ready"
    assert "traefik.enable=true" in pub_record["Tags"]
    assert "freight.escrow" in pub_record["Tags"]

    int_record = registration("internal", "escrow-1", "10.0.0.11", platform_settings)
    assert int_record["Name"] == "escrow-internal"
    assert int_record["ID"] == "escrow-internal-escrow-1"
    assert int_record["Port"] == 9000
    assert int_record["Check"]["HTTP"] == "http://10.0.0.11:9000/ready"
    assert int_record["Tags"] == []

    with pytest.raises(ImproperlyConfigured):
        registration("invalid", "escrow-1", "10.0.0.10", platform_settings)


def test_escrow_server_supervise_handles_stop_and_process_exit(tmp_path):
    from threading import Event

    from freight_escrow.server import supervise
    from freight_platform.lifecycle import SharedShutdownState

    class FakeRegistrar:
        def __init__(self):
            self.started = False
            self.stopped = False
            self.deregister_calls = []

        def start(self):
            self.started = True

        def stop(self, *, deregister: bool = True, join_timeout: float = 5.0):
            self.stopped = True
            self.deregister_calls.append(deregister)
            return {}

    class FakeProcess:
        def __init__(self):
            self.returncode = None
            self.terminated = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = 0

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

    registrar = FakeRegistrar()
    flag = tmp_path / "shutdown"
    shutdown = SharedShutdownState(flag)
    process = FakeProcess()
    stop = Event()
    stop.set()

    rc = supervise(registrar, shutdown, process, stop)
    assert rc == 0
    assert registrar.started is True
    assert registrar.stopped is True
    assert registrar.deregister_calls == [True]
    assert shutdown.is_shutting_down is True
    assert process.terminated is True


def test_escrow_server_supervise_handles_unexpected_gunicorn_exit(tmp_path):
    from threading import Event

    from freight_escrow.server import supervise
    from freight_platform.lifecycle import SharedShutdownState

    class FakeRegistrar:
        def __init__(self):
            self.started = False
            self.stopped = False
            self.deregister_calls = []

        def start(self):
            self.started = True

        def stop(self, *, deregister: bool = True, join_timeout: float = 5.0):
            self.stopped = True
            self.deregister_calls.append(deregister)
            return {}

    class FakeProcess:
        def __init__(self):
            self.returncode = 1
            self.terminated = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return self.returncode

    registrar = FakeRegistrar()
    shutdown = SharedShutdownState(tmp_path / "shutdown")
    process = FakeProcess()
    stop = Event()

    rc = supervise(registrar, shutdown, process, stop)
    assert rc == 1
    assert registrar.started is True
    assert registrar.stopped is True
    assert registrar.deregister_calls == [True]
    assert process.terminated is False


def test_escrow_server_supervise_kills_process_on_wait_timeout(tmp_path):
    import subprocess
    from threading import Event

    from freight_escrow.server import supervise
    from freight_platform.lifecycle import SharedShutdownState

    class FakeRegistrar:
        def __init__(self):
            self.started = False
            self.stopped = False
            self.deregister_calls = []

        def start(self):
            self.started = True

        def stop(self, *, deregister: bool = True, join_timeout: float = 5.0):
            self.stopped = True
            self.deregister_calls.append(deregister)
            return {}

    class FakeProcess:
        def __init__(self):
            self.returncode = None
            self.terminated = False
            self.killed = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True
            self.returncode = -9

        def wait(self, timeout=None):
            if not self.killed:
                raise subprocess.TimeoutExpired(cmd="gunicorn", timeout=timeout)
            return self.returncode

    registrar = FakeRegistrar()
    shutdown = SharedShutdownState(tmp_path / "shutdown")
    process = FakeProcess()
    stop = Event()
    stop.set()

    rc = supervise(registrar, shutdown, process, stop)
    assert rc == -9
    assert registrar.started is True
    assert registrar.stopped is True
    assert registrar.deregister_calls == [True]
    assert process.terminated is True
    assert process.killed is True
