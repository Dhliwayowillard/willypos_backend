"""
Phase 2, step 7: the ChangeLog records the business of every change, so the
change feed can be filtered to the device's own business.

The trigger function reads ``business_id`` from the changed row itself
(``NEW`` on insert/update, ``OLD`` on delete). Reverse: the Sync 0002 function
is reinstalled unchanged.
"""
from django.db import migrations

FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION sync_changelog_capture() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO {changelog} (entity, entity_id, action, changed_at, txid, business_id)
        VALUES (TG_ARGV[0], OLD.id, 'DELETE', now(), pg_current_xact_id()::text::bigint, OLD.business_id);
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' AND NEW IS NOT DISTINCT FROM OLD THEN
        RETURN NEW;  -- no real change, nothing to download
    END IF;
    INSERT INTO {changelog} (entity, entity_id, action, changed_at, txid, business_id)
    VALUES (TG_ARGV[0], NEW.id, 'UPSERT', now(), pg_current_xact_id()::text::bigint, NEW.business_id);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

# Sync 0002's function, reinstalled on reverse.
PREVIOUS_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION sync_changelog_capture() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO {changelog} (entity, entity_id, action, changed_at, txid)
        VALUES (TG_ARGV[0], OLD.id, 'DELETE', now(), pg_current_xact_id()::text::bigint);
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' AND NEW IS NOT DISTINCT FROM OLD THEN
        RETURN NEW;  -- no real change, nothing to download
    END IF;
    INSERT INTO {changelog} (entity, entity_id, action, changed_at, txid)
    VALUES (TG_ARGV[0], NEW.id, 'UPSERT', now(), pg_current_xact_id()::text::bigint);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


def _install(sql):
    def run(apps, schema_editor):
        changelog = schema_editor.quote_name(apps.get_model('Sync', 'ChangeLog')._meta.db_table)
        schema_editor.execute(sql.format(changelog=changelog))
    return run


class Migration(migrations.Migration):
    dependencies = [
        ('Sync', '0003_tenancy_expand'),
        ('Core', '0004_tenancy_backfill'),
    ]

    operations = [
        migrations.RunPython(_install(FUNCTION_SQL), _install(PREVIOUS_FUNCTION_SQL)),
        migrations.RunSQL(
            'CREATE INDEX IF NOT EXISTS sync_changelog_business_cursor '
            'ON "Sync_changelog" (business_id, txid, seq)',
            'DROP INDEX IF EXISTS sync_changelog_business_cursor',
        ),
    ]
