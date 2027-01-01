"""One-shot setup for the isolated ledger_db. Escrow runs as freight_escrow."""

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from psycopg2 import sql

from ...config import secret


class Command(BaseCommand):
    help = "Apply platform and escrow migrations and provision the Escrow runtime role."

    def handle(self, *args, **options):
        if connection.settings_dict["NAME"] != "ledger_db":
            raise CommandError("Expected ledger_db")
        password = secret("ESCROW_RUNTIME_PASSWORD_FILE")
        call_command("platform_migrate", verbosity=options["verbosity"])
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname='freight_escrow'")
            if not cursor.fetchone():
                cursor.execute("CREATE ROLE freight_escrow")
            cursor.execute(
                "ALTER ROLE freight_escrow LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOREPLICATION NOBYPASSRLS PASSWORD %s",
                [password],
            )
            cursor.execute("GRANT CONNECT ON DATABASE ledger_db TO freight_escrow")
            cursor.execute("SELECT current_schema()")
            schema_row = cursor.fetchone()
            schema_name = schema_row[0] if schema_row and schema_row[0] else None
            if not schema_name:
                raise CommandError("Could not determine current PostgreSQL schema")
            cursor.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO freight_escrow").format(
                    sql.Identifier(schema_name)
                )
            )
            cursor.execute(
                "GRANT SELECT, INSERT, UPDATE ON "
                "accounts, holds, settlements, settlement_cases, "
                "reconciliation_runs, reconciliation_mismatches, "
                "idempotency_keys, outbox TO freight_escrow"
            )
            cursor.execute("GRANT SELECT, INSERT ON processed_events, audit_log TO freight_escrow")
            cursor.execute("REVOKE ALL ON ledger_entries FROM freight_escrow")
            cursor.execute("GRANT SELECT, INSERT ON ledger_entries TO freight_escrow")
            cursor.execute(
                "GRANT USAGE ON SEQUENCE "
                "ledger_entries_id_seq, outbox_id_seq, audit_log_id_seq, "
                "reconciliation_runs_id_seq TO freight_escrow"
            )
