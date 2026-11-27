from django.db import migrations

FORWARD = """
CREATE OR REPLACE FUNCTION audit_auditlog_block_mutation() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE'
       AND OLD.organization_id IS NOT NULL
       AND NEW.organization_id IS NULL
       AND NOT EXISTS (SELECT 1 FROM tenancy_organization WHERE id = OLD.organization_id)
       AND NEW.id IS NOT DISTINCT FROM OLD.id
       AND NEW.actor_id IS NOT DISTINCT FROM OLD.actor_id
       AND NEW.actor_email IS NOT DISTINCT FROM OLD.actor_email
       AND NEW.action IS NOT DISTINCT FROM OLD.action
       AND NEW.target_type IS NOT DISTINCT FROM OLD.target_type
       AND NEW.target_id IS NOT DISTINCT FROM OLD.target_id
       AND NEW.target_repr IS NOT DISTINCT FROM OLD.target_repr
       AND NEW.before IS NOT DISTINCT FROM OLD.before
       AND NEW.after IS NOT DISTINCT FROM OLD.after
       AND NEW.metadata IS NOT DISTINCT FROM OLD.metadata
       AND NEW.ip_address IS NOT DISTINCT FROM OLD.ip_address
       AND NEW.request_id IS NOT DISTINCT FROM OLD.request_id
       AND NEW.site_id IS NOT DISTINCT FROM OLD.site_id
       AND NEW.occurred_at IS NOT DISTINCT FROM OLD.occurred_at
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'audit_auditlog is append-only (% blocked)', TG_OP USING ERRCODE = 'integrity_constraint_violation';
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
    fk_name text;
BEGIN
    SELECT tc.constraint_name INTO fk_name
    FROM information_schema.table_constraints tc
    JOIN information_schema.key_column_usage kcu
      ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
    JOIN information_schema.constraint_column_usage ccu
      ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema
    WHERE tc.table_schema = current_schema()
      AND tc.table_name = 'audit_auditlog'
      AND tc.constraint_type = 'FOREIGN KEY'
      AND kcu.column_name = 'organization_id'
      AND ccu.table_name = 'tenancy_organization'
    LIMIT 1;

    IF fk_name IS NOT NULL THEN
        EXECUTE format('ALTER TABLE audit_auditlog ALTER CONSTRAINT %I DEFERRABLE INITIALLY IMMEDIATE', fk_name);
    END IF;
END
$$;
"""

REVERSE = """
CREATE OR REPLACE FUNCTION audit_auditlog_block_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_auditlog is append-only (% blocked)', TG_OP USING ERRCODE = 'integrity_constraint_violation';
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [("audit", "0003_auditlog_site_id_and_more")]
    operations = [migrations.RunSQL(FORWARD, REVERSE)]
