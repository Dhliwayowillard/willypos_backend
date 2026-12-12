"""
Phase 2, step 4 (and the SKU part of step 9): attribute every existing row to
its business.

* Precondition (plan section 6.2): an install holds at most one business. With
  two or more, nothing can be attributed by assumption and the migration stops.
* Rows that reach a parent are attributed through that parent; rows with no
  parent path belong to the single business. ``tenancy_audit`` then checks
  every row against its parents.
* D15: the sync ChangeLog triggers are disabled for the duration of the
  backfill (ALTER TABLE ... DISABLE TRIGGER, inside this migration's
  transaction), so phones do not re-download every existing row. The table
  lock taken by ALTER TABLE blocks concurrent writes until commit, so no
  ordinary change can slip through unlogged.
* Reverse: every ``business`` column is set back to NULL, again with the
  triggers disabled.
"""
from django.db import migrations

# Frozen copy of Core.tenancy.TENANT_PARENTS, in parent-before-child order.
ORDER = [
    ('Core', 'Branch', ()),
    ('Core', 'POSTerminal', ('branch',)),
    ('Core', 'AuditLog', ('branch',)),
    ('Licensing', 'License', ()),
    ('Inventory', 'Category', ()),
    ('Inventory', 'Product', ('category',)),
    ('Inventory', 'Supplier', ()),
    ('Sales', 'Customer', ()),
    ('Inventory', 'Location', ('branch',)),
    ('Inventory', 'Stock', ('location', 'product')),
    ('Inventory', 'StockTransaction', ('branch', 'location', 'product')),
    ('Inventory', 'StockAdjustment', ('branch', 'location', 'product')),
    ('Inventory', 'StockMovement', ('branch', 'location', 'product')),
    ('Inventory', 'Purchase', ('branch', 'supplier')),
    ('Inventory', 'PurchaseItem', ('purchase', 'product')),
    ('Sales', 'Quotation', ('branch', 'customer')),
    ('Sales', 'QuotationItem', ('quotation', 'product')),
    ('Sales', 'Sale', ('branch', 'customer')),
    ('Sales', 'SaleItem', ('sale', 'product')),
    ('Sales', 'Invoice', ('branch', 'customer')),
    ('Sales', 'InvoiceItem', ('invoice', 'product')),
    ('Sales', 'Layby', ('branch', 'customer')),
    ('Sales', 'LaybyItem', ('layby', 'product')),
    ('Sales', 'LaybyPayment', ('layby', 'branch')),
    ('Sales', 'LaybyRefund', ('layby',)),
    ('Sales', 'Return', ('branch', 'sale', 'purchase', 'customer', 'supplier')),
    ('Sales', 'ReturnItem', ('return_record', 'product')),
    ('Sales', 'DailyReconciliation', ()),
    ('Expenses', 'ExpenseCategory', ()),
    ('Expenses', 'Expense', ('category',)),
    ('Notifications', 'Notification', ()),
    ('Notifications', 'NotificationPreference', ()),
    ('Sync', 'Device', ('branch',)),
    ('Sync', 'SyncOperation', ('sync_device',)),
    ('Sync', 'StockConflict', ('location', 'product', 'operation')),
    ('Sync', 'ChangeLog', ()),
]

# Tables carrying a sync ChangeLog trigger (Sync 0002).
TRACKED = [
    ('Inventory', 'Category'), ('Inventory', 'Product'), ('Inventory', 'Location'),
    ('Inventory', 'Stock'), ('Inventory', 'Supplier'), ('Sales', 'Customer'),
    ('Sales', 'Sale'), ('Sales', 'SaleItem'), ('Sales', 'Layby'), ('Sales', 'LaybyItem'),
    ('Sales', 'LaybyPayment'), ('Sales', 'Return'), ('Sales', 'ReturnItem'),
]


def _set_triggers(apps, schema_editor, enabled):
    quote = schema_editor.quote_name
    verb = 'ENABLE' if enabled else 'DISABLE'
    # The business FKs are DEFERRABLE INITIALLY DEFERRED, so the UPDATEs queue
    # FK checks; PostgreSQL refuses ALTER TABLE while they are pending. Run the
    # checks now (they must pass anyway), then return to the default.
    schema_editor.execute('SET CONSTRAINTS ALL IMMEDIATE')
    schema_editor.execute('SET CONSTRAINTS ALL DEFERRED')
    for app_label, model_name in TRACKED:
        table = quote(apps.get_model(app_label, model_name)._meta.db_table)
        schema_editor.execute(
            f'ALTER TABLE {table} {verb} TRIGGER sync_changelog_{model_name.lower()}'
        )


def _has_business_data(apps):
    for app_label, model_name, _ in ORDER:
        if apps.get_model(app_label, model_name).objects.exists():
            return True
    return apps.get_model('Accounts', 'User').objects.exists()


def backfill(apps, schema_editor):
    CompanyProfile = apps.get_model('Core', 'CompanyProfile')
    ids = list(CompanyProfile.objects.order_by('pk').values_list('pk', flat=True))
    if len(ids) > 1:
        raise RuntimeError(
            f'Tenancy backfill stopped: {len(ids)} businesses exist. Rows cannot be '
            'attributed by assumption; see docs/PHASE2_MIGRATION_PLAN.md section 6.2.'
        )
    if not ids:
        if not _has_business_data(apps):
            return  # a fresh install: nothing to attribute
        # Same row CompanyProfile.load() would create on first use.
        CompanyProfile.objects.bulk_create([CompanyProfile(pk=1)])
        ids = [1]
    business_id = ids[0]

    quote = schema_editor.quote_name
    _set_triggers(apps, schema_editor, enabled=False)
    for app_label, model_name, parents in ORDER:
        model = apps.get_model(app_label, model_name)
        table = quote(model._meta.db_table)
        for attr in parents:
            field = model._meta.get_field(attr)
            parent_table = quote(field.related_model._meta.db_table)
            schema_editor.execute(
                f'UPDATE {table} AS t SET business_id = p.business_id FROM {parent_table} AS p '
                f'WHERE t.business_id IS NULL AND t.{quote(field.column)} = p.id '
                'AND p.business_id IS NOT NULL'
            )
        schema_editor.execute(
            f'UPDATE {table} SET business_id = %s WHERE business_id IS NULL', [business_id]
        )
    _set_triggers(apps, schema_editor, enabled=True)

    # bulk_create sends no save signals, so the migration writes no audit rows.
    BusinessSettings = apps.get_model('Core', 'BusinessSettings')
    BusinessSettings.objects.bulk_create(
        [BusinessSettings(business_id=business_id)], ignore_conflicts=True
    )

    # Step 9 (SKU counter): continue after the highest existing sequence.
    Product = apps.get_model('Inventory', 'Product')
    from django.db.models import Max
    highest = Product.objects.aggregate(m=Max('sku_sequence'))['m']
    BusinessSequence = apps.get_model('Core', 'BusinessSequence')
    BusinessSequence.objects.bulk_create(
        [BusinessSequence(business_id=business_id, name='sku',
                          next_value=0 if highest is None else highest + 1)],
        ignore_conflicts=True,
    )


def unbackfill(apps, schema_editor):
    quote = schema_editor.quote_name
    _set_triggers(apps, schema_editor, enabled=False)
    for app_label, model_name, _ in reversed(ORDER):
        table = quote(apps.get_model(app_label, model_name)._meta.db_table)
        schema_editor.execute(f'UPDATE {table} SET business_id = NULL')
    _set_triggers(apps, schema_editor, enabled=True)
    # Plain SQL: queryset.delete() would send delete signals and write audit rows.
    for name in ('BusinessSequence', 'BusinessSettings'):
        schema_editor.execute(f'DELETE FROM {quote(apps.get_model("Core", name)._meta.db_table)}')


class Migration(migrations.Migration):
    dependencies = [
        ('Core', '0003_tenancy_expand'),
        ('Accounts', '0003_tenancy_expand'),
        ('Expenses', '0002_tenancy_expand'),
        ('Inventory', '0002_tenancy_expand'),
        ('Licensing', '0002_tenancy_expand'),
        ('Notifications', '0002_tenancy_expand'),
        ('Sales', '0002_tenancy_expand'),
        ('Sync', '0003_tenancy_expand'),
    ]

    operations = [migrations.RunPython(backfill, unbackfill)]
