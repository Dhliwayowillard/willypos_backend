"""
Phase 2, step 6 gate: before per-business, normalised uniqueness replaces the
global rules, stop if any business already holds two rows that would collide
(for example "Drinks" and "drinks "). Only ids are reported; you decide which
to merge or rename (plan section 2).
"""
from django.db import migrations

# (model, SQL expression of the normalised key, extra WHERE)
CHECKS = [
    ('Core.Branch', 'lower(name)', ''),
    ('Core.Branch', 'upper(code)', ''),
    ('Core.POSTerminal', 'upper(code)', ''),
    ('Inventory.Category', 'lower(name)', ''),
    ('Inventory.Product', 'sku', ''),
    ('Inventory.Product', 'barcode', "barcode IS NOT NULL AND barcode <> ''"),
    ('Inventory.Product', 'name_key', "is_active AND name_key <> ''"),
    ('Inventory.Purchase', 'reference', "reference <> ''"),
    ('Sales.Customer', 'lower(email)', ''),
    ('Sales.Quotation', 'reference', ''),
    ('Sales.Return', 'return_number', ''),
    ('Expenses.ExpenseCategory', 'lower(name)', ''),
]


def gate(apps, schema_editor):
    found = []
    with schema_editor.connection.cursor() as cursor:
        for label, key, where in CHECKS:
            table = schema_editor.quote_name(apps.get_model(label)._meta.db_table)
            cursor.execute(
                f'SELECT business_id, array_agg(id ORDER BY id) FROM {table} '
                f'{"WHERE " + where if where else ""} '
                f'GROUP BY business_id, {key} HAVING count(*) > 1'
            )
            for business_id, ids in cursor.fetchall():
                found.append(f'{label} [{key}] business {business_id}: ids {ids}')
    if found:
        raise RuntimeError('Step 6 stopped: rows that would collide.\n  ' + '\n  '.join(found))


class Migration(migrations.Migration):
    dependencies = [('Core', '0007_tenancy_memberships')]

    operations = [migrations.RunPython(gate, migrations.RunPython.noop)]
