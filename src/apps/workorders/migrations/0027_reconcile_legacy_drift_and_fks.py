from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0002_reconcile_legacy_columns"),
        ("workorders", "0026_workorder_wo_asset_idx_workorder_wo_closed_by_idx"),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
            -- BUG-DB-001: create index on workorders_workorder.number missed by 0018_sync_workorder_number_column
            CREATE INDEX IF NOT EXISTS workorders_workorder_number_idx
                ON workorders_workorder (number);

            -- BUG-DB-009: align workorders_workorder.closed_by_id FK with model on_delete=PROTECT
            DO $$
            DECLARE
                fk_name text;
            BEGIN
                SELECT c.conname INTO fk_name
                FROM pg_constraint c
                JOIN pg_class t ON t.oid = c.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(c.conkey)
                WHERE n.nspname = current_schema()
                  AND t.relname = 'workorders_workorder'
                  AND c.contype = 'f'
                  AND a.attname = 'closed_by_id'
                LIMIT 1;

                IF fk_name IS NOT NULL THEN
                    EXECUTE format('ALTER TABLE workorders_workorder DROP CONSTRAINT %I', fk_name);
                END IF;

                ALTER TABLE workorders_workorder
                    ADD CONSTRAINT workorders_workorder_closed_by_id_fk_accounts_user
                    FOREIGN KEY (closed_by_id) REFERENCES accounts_user(id)
                    ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED;
            END $$;

            -- BUG-DB-011 & BUG-DB-012: enforce NOT NULL on WorkOrderLabor.description and notes
            UPDATE workorders_workorderlabor
            SET description = COALESCE(NULLIF(notes, ''), '')
            WHERE description IS NULL;

            UPDATE workorders_workorderlabor
            SET notes = ''
            WHERE notes IS NULL;

            ALTER TABLE workorders_workorderlabor
                ALTER COLUMN description SET DEFAULT '',
                ALTER COLUMN description SET NOT NULL,
                ALTER COLUMN notes SET DEFAULT '',
                ALTER COLUMN notes SET NOT NULL;

            -- BUG-DB-014: migrate any legacy text then drop obsolete unmapped columns from 0011_sync_schema
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'workorders_workordermaterial'
                      AND column_name = 'description'
                ) THEN
                    UPDATE workorders_workordermaterial
                    SET item_name = description
                    WHERE (item_name IS NULL OR item_name = '')
                      AND description IS NOT NULL
                      AND description <> '';
                END IF;

                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'workorders_workordermaterial'
                      AND column_name = 'part_number'
                ) THEN
                    UPDATE workorders_workordermaterial
                    SET part_reference = part_number
                    WHERE (part_reference IS NULL OR part_reference = '')
                      AND part_number IS NOT NULL
                      AND part_number <> '';
                END IF;
            END $$;

            ALTER TABLE workorders_workorderlabor
                DROP COLUMN IF EXISTS recorded_by_id;

            ALTER TABLE workorders_workordermaterial
                DROP COLUMN IF EXISTS recorded_by_id,
                DROP COLUMN IF EXISTS description,
                DROP COLUMN IF EXISTS part_number;
            """,
            reverse_sql="""
            DROP INDEX IF EXISTS workorders_workorder_number_idx;

            DO $$
            DECLARE
                fk_name text;
            BEGIN
                SELECT c.conname INTO fk_name
                FROM pg_constraint c
                JOIN pg_class t ON t.oid = c.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(c.conkey)
                WHERE n.nspname = current_schema()
                  AND t.relname = 'workorders_workorder'
                  AND c.contype = 'f'
                  AND a.attname = 'closed_by_id'
                LIMIT 1;

                IF fk_name IS NOT NULL THEN
                    EXECUTE format('ALTER TABLE workorders_workorder DROP CONSTRAINT %I', fk_name);
                END IF;

                ALTER TABLE workorders_workorder
                    ADD CONSTRAINT workorders_workorder_closed_by_id_fkey
                    FOREIGN KEY (closed_by_id) REFERENCES accounts_user(id)
                    ON DELETE SET NULL;
            END $$;

            ALTER TABLE workorders_workorderlabor
                ALTER COLUMN description DROP NOT NULL,
                ALTER COLUMN notes DROP NOT NULL;

            ALTER TABLE workorders_workorderlabor
                ADD COLUMN IF NOT EXISTS recorded_by_id UUID REFERENCES accounts_user(id) ON DELETE SET NULL;

            ALTER TABLE workorders_workordermaterial
                ADD COLUMN IF NOT EXISTS part_number VARCHAR(80) DEFAULT '' NULL,
                ADD COLUMN IF NOT EXISTS description VARCHAR(200) DEFAULT '' NULL,
                ADD COLUMN IF NOT EXISTS recorded_by_id UUID REFERENCES accounts_user(id) ON DELETE SET NULL;
            """,
        ),
    ]
