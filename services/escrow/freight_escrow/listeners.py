import os
from types import SimpleNamespace

from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured
from freight_platform.config import ConfigurationError, PlatformSettings
from freight_platform.listeners import (
    INTERNAL_LISTENER,
    PUBLIC_LISTENER,
    ListenerGuard,
    build_listener_specs,
    make_listener_middleware,
)


def _listener_specs():
    if all(
        os.environ.get(name, "").strip()
        for name in ("INFRA_CONSUL_URL", "INFRA_RABBITMQ_HOST", "INFRA_REDIS_HOST")
    ):
        try:
            platform_settings = PlatformSettings.load()
            return build_listener_specs(platform_settings)
        except ConfigurationError as exc:
            raise ImproperlyConfigured(str(exc)) from exc
    return build_listener_specs(
        SimpleNamespace(stub_port=8000, stub_internal_port=9000),
        public_port=8000,
        internal_port=9000,
    )


def _allowed_internal_callers():
    raw = os.environ.get("ESCROW_INTERNAL_ALLOWED_CALLERS", "").strip()
    if not raw:
        return None
    callers = tuple(item.strip() for item in raw.split(",") if item.strip())
    if not callers:
        return None
    return callers


def build_escrow_guards():
    public_spec, internal_spec = _listener_specs()
    freight_env = os.environ.get("FREIGHT_ENV", "production").strip() or "production"
    public_guard = ListenerGuard(
        public_spec,
        django_settings.FREIGHT_TOKEN_VERIFIER,
        freight_env=freight_env,
        lab_enabled=False,
    )
    internal_guard = ListenerGuard(
        internal_spec,
        django_settings.FREIGHT_INTERNAL_TOKEN_VERIFIER,
        freight_env=freight_env,
        allowed_callers=_allowed_internal_callers(),
    )
    return public_guard, internal_guard


def escrow_listener_middleware(get_response):
    role = os.environ.get("ESCROW_LISTENER_ROLE", PUBLIC_LISTENER).strip() or PUBLIC_LISTENER
    if role not in {PUBLIC_LISTENER, INTERNAL_LISTENER}:
        raise ImproperlyConfigured("ESCROW_LISTENER_ROLE must be 'public' or 'internal'")
    public_guard, internal_guard = build_escrow_guards()
    guard = public_guard if role == PUBLIC_LISTENER else internal_guard
    return make_listener_middleware(guard)(get_response)
