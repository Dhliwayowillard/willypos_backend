from django.db import migrations

# (app_label, model_name) of every table whose changes devices must download.
# Extending this list later is a new small migration.
TRACKED = [
    ("Inventory", "Category"),
    ("Inventory", "Product"),
    ("Inventory", "Location"),
    ("Inventory", "Stock"),
    ("Inventory", "Supplier"),
    ("Sales", "Customer"),
    ("Sales", "Sale"),
    ("Sales", "SaleItem"),
    ("Sales", "Layby"),
    ("Sales", "LaybyItem"),
    ("Sales", "LaybyPayment"),
    ("Sales", "Return"),
    ("Sales", "ReturnItem"),
]

FUNCTION_SQL = """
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


def create_triggers(apps, schema_editor):
    quote = schema_editor.quote_name
    changelog = quote(apps.get_model("Sync", "ChangeLog")._meta.db_table)
    schema_editor.execute(FUNCTION_SQL.format(changelog=changelog))
    for app_label, model_name in TRACKED:
        model = apps.get_model(app_label, model_name)
        name = f"sync_changelog_{model_name.lower()}"
        table = quote(model._meta.db_table)
        schema_editor.execute(f"DROP TRIGGER IF EXISTS {name} ON {table}")
        schema_editor.execute(
            f"CREATE TRIGGER {name} AFTER INSERT OR UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION sync_changelog_capture('{model_name.lower()}')"
        )


def drop_triggers(apps, schema_editor):
    quote = schema_editor.quote_name
    for app_label, model_name in TRACKED:
        model = apps.get_model(app_label, model_name)
        schema_editor.execute(
            f"DROP TRIGGER IF EXISTS sync_changelog_{model_name.lower()} ON {quote(model._meta.db_table)}"
        )
    schema_editor.execute("DROP FUNCTION IF EXISTS sync_changelog_capture()")


class Migration(migrations.Migration):
    dependencies = [
        ("Sync", "0001_initial"),
        ("Inventory", "0001_initial"),
        ("Sales", "0001_initial"),
    ]

    operations = [migrations.RunPython(create_triggers, drop_triggers)]
