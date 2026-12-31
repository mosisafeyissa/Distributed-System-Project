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
