"""Shared pytest helpers for Escrow PostgreSQL-backed integration tests."""

import os
import re

import pytest


def require_ledger_db_dsn() -> tuple[str, dict]:
    """Return (dsn, parsed_params) for a disposable ledger_db, or skip/fail."""
    from psycopg2.extensions import parse_dsn

    require_integration = os.getenv("FREIGHT_REQUIRE_INTEGRATION") == "1"
    dsn = os.getenv("FREIGHT_TEST_POSTGRES_DSN")
    if not dsn:
        message = "Set FREIGHT_TEST_POSTGRES_DSN to a disposable ledger_db"
        if require_integration:
            pytest.fail(message)
        pytest.skip(message)

    try:
        params = parse_dsn(dsn)
    except Exception as exc:
        pytest.fail(f"Invalid FREIGHT_TEST_POSTGRES_DSN: {type(exc).__name__}")

    if params.get("dbname") != "ledger_db":
        message = "Escrow integration tests require a disposable ledger_db"
        if require_integration:
            pytest.fail(message)
        pytest.skip(message)

    return dsn, params


def ledger_db_settings(base_db: dict, params: dict, schema: str) -> dict:
    """Build Django test DB settings from parsed FREIGHT_TEST_POSTGRES_DSN params."""
    for key in ("dbname", "host", "port", "user"):
        value = params.get(key)
        if not isinstance(value, str) or not value.strip():
            pytest.fail(f"FREIGHT_TEST_POSTGRES_DSN missing required parameter: {key}")

    options = dict(base_db.get("OPTIONS") or {})
    existing_opts = options.get("options", "")
    cleaned_opts = re.sub(r"(?:^|\s)-c\s+search_path=\S+", "", existing_opts).strip()
    search_path_opt = f"-c search_path={schema},public"
    options["options"] = f"{cleaned_opts} {search_path_opt}".strip()

    db = base_db.copy()
    db.update(
        NAME=params["dbname"],
        HOST=params["host"],
        PORT=params["port"],
        USER=params["user"],
        PASSWORD=params.get("password", ""),
        OPTIONS=options,
    )
    return db
