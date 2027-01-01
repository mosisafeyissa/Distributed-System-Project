import os

from .auth import build_verifiers, principal_from_claims
from .config import (
    allow_synthetic_topup,
    database_port,
    hold_ttl_seconds,
    max_topup_minor,
    required,
    secret,
)

SECRET_KEY = secret("ESCROW_DJANGO_SECRET_FILE")
DEBUG = False
ALLOWED_HOSTS = required("ESCROW_ALLOWED_HOSTS").split(",")
ROOT_URLCONF = "freight_escrow.urls"
INSTALLED_APPS = ["freight_platform.apps.FreightPlatformConfig", "freight_escrow"]
MIDDLEWARE = [
    "freight_platform.correlation.CorrelationMiddleware",
    "freight_escrow.listeners.escrow_listener_middleware",
    "freight_platform.audit.AuditMiddleware",
]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "UTC"
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "ledger_db",
        "HOST": required("ESCROW_DB_HOST"),
        "PORT": database_port(),
        "USER": required("ESCROW_DB_USER"),
        "PASSWORD": secret("ESCROW_DB_PASSWORD_FILE"),
    }
}

FREIGHT_JWKS_URL = os.environ.get(
    "ESCROW_JWKS_URL", "http://auth-service:8000/.well-known/jwks.json"
)
FREIGHT_JWKS_CACHE, FREIGHT_TOKEN_VERIFIER, FREIGHT_INTERNAL_TOKEN_VERIFIER = build_verifiers(
    FREIGHT_JWKS_URL
)
FREIGHT_TOKEN_PRINCIPAL_FACTORY = principal_from_claims

FREIGHT_ENV = os.environ.get("FREIGHT_ENV", "development").strip() or "development"
ALLOW_SYNTHETIC_TOPUP = allow_synthetic_topup()
ESCROW_MAX_TOPUP_MINOR = max_topup_minor(required_when_enabled=ALLOW_SYNTHETIC_TOPUP)
ESCROW_HOLD_TTL_SECONDS = hold_ttl_seconds()

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["freight_platform.authentication.BearerAuthentication"],
    "UNAUTHENTICATED_USER": None,
    "EXCEPTION_HANDLER": "freight_platform.errors.drf_exception_handler",
}
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "json": {
            "()": "freight_platform.logging.JsonFormatter",
            "service": "escrow",
            "instance": required("ESCROW_INSTANCE"),
        }
    },
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "json"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {"django": {"handlers": ["console"], "propagate": False}},
}
