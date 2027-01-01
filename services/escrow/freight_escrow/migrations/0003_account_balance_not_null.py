from django.db import migrations, models


def _check_no_null_non_faucet_balances(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM accounts WHERE kind <> 'FAUCET' AND balance_minor IS NULL"
        )
        count = cursor.fetchone()[0]
    if count:
        raise RuntimeError(
            f"Cannot apply accounts_balance_valid: found {count} non-FAUCET account(s) "
            "with NULL balance_minor; resolve them before migrating."
        )


class Migration(migrations.Migration):
    dependencies = [("freight_escrow", "0002_account_owner_constraint")]

    operations = [
        migrations.RunPython(
            _check_no_null_non_faucet_balances,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.RemoveConstraint(
            model_name="account",
            name="accounts_balance_valid",
        ),
        migrations.AddConstraint(
            model_name="account",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("balance_minor__isnull", True), ("kind", "FAUCET")),
                    models.Q(
                        models.Q(("kind", "FAUCET"), _negated=True),
                        ("balance_minor__gte", 0),
                        ("balance_minor__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="accounts_balance_valid",
            ),
        ),
    ]
