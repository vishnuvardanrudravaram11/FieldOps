from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("contracts", "0005_serviceprovider_address_and_more"),
        ("core", "0002_reconcile_legacy_columns"),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
            UPDATE contracts_serviceprovider
            SET address = ''
            WHERE address IS NULL;

            ALTER TABLE contracts_serviceprovider
                ALTER COLUMN address SET DEFAULT '',
                ALTER COLUMN address SET NOT NULL;
            """,
            reverse_sql="""
            ALTER TABLE contracts_serviceprovider
                ALTER COLUMN address DROP NOT NULL;
            """,
        ),
    ]
