import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from freight_platform.config import ConfigurationError, load_secret


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"{name} is required")
    return value


def database_port():
    value = required("ESCROW_DB_PORT")
    if (
        not value.isascii()
        or not value.isdecimal()
        or len(value) > 5
        or not 1 <= int(value) <= 65535
    ):
        raise ImproperlyConfigured("ESCROW_DB_PORT must be a port from 1 to 65535")
    return int(value)


def read_secret(path):
    path = Path(path)
    try:
        if not path.is_file() or (os.name == "posix" and path.stat().st_mode & 0o077):
            raise ImproperlyConfigured("Expected a private secret file")
        return load_secret("ESCROW_SECRET", {"ESCROW_SECRET_FILE": str(path)}).reveal()
    except (OSError, ConfigurationError):
        raise ImproperlyConfigured("Cannot read secret file") from None


def secret(name):
    try:
        return read_secret(required(name))
    except ImproperlyConfigured:
        raise ImproperlyConfigured(
            f"{name} must point to a readable, private, nonempty file"
        ) from None


def allow_synthetic_topup() -> bool:
    raw = os.environ.get("ALLOW_SYNTHETIC_TOPUP", "false").strip().lower()
    if raw == "true":
        return True
    if raw in ("", "false"):
        return False
    raise ImproperlyConfigured("ALLOW_SYNTHETIC_TOPUP must be true or false")


def max_topup_minor(*, required_when_enabled: bool) -> int | None:
    raw = os.environ.get("ESCROW_MAX_TOPUP_MINOR", "").strip()
    if not raw:
        if required_when_enabled:
            raise ImproperlyConfigured(
                "ESCROW_MAX_TOPUP_MINOR is required when ALLOW_SYNTHETIC_TOPUP=true"
            )
        return None
    if not raw.isascii() or not raw.isdecimal():
        raise ImproperlyConfigured("ESCROW_MAX_TOPUP_MINOR must be a positive integer")
    value = int(raw)
    if not 1 <= value <= 2**63 - 1:
        raise ImproperlyConfigured(
            "ESCROW_MAX_TOPUP_MINOR must be between 1 and 9223372036854775807"
        )
    return value


DEFAULT_HOLD_TTL_SECONDS = 86400


def hold_ttl_seconds() -> int:
    raw = os.environ.get("ESCROW_HOLD_TTL_SECONDS", "").strip()
    if not raw:
        return DEFAULT_HOLD_TTL_SECONDS
    if not raw.isascii() or not raw.isdecimal():
        raise ImproperlyConfigured("ESCROW_HOLD_TTL_SECONDS must be a positive integer")
    value = int(raw)
    if value < 1:
        raise ImproperlyConfigured("ESCROW_HOLD_TTL_SECONDS must be a positive integer")
    return value
