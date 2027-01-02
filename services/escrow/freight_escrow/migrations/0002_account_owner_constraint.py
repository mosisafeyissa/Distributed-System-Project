from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("freight_escrow", "0001_initial")]

    operations = [
        migrations.RunSQL(
            sql=(
                "UPDATE accounts SET owner_id = NULL "
                "WHERE kind = 'HOLD' AND owner_id IS NOT NULL;"
            ),
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.AddConstraint(
            model_name="account",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("kind", "WALLET"), ("owner_id__isnull", False)),
                    models.Q(
                        models.Q(("kind", "WALLET"), _negated=True), ("owner_id__isnull", True)
                    ),
                    _connector="OR",
                ),
                name="accounts_owner_valid",
            ),
        ),
    ]
