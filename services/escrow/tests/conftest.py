"""Shared pytest helpers for Escrow PostgreSQL-backed integration tests."""

import os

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
