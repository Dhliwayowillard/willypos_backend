"""Frozen attribution checks used by the step-5 gate migration."""

# label -> parent attributes (frozen copy of Core.tenancy.TENANT_PARENTS at step 5)
PARENTS = {
    'Core.Branch': (), 'Core.POSTerminal': ('branch',), 'Licensing.License': (),
    'Inventory.Category': (), 'Inventory.Product': ('category',), 'Inventory.Supplier': (),
    'Inventory.Location': ('branch',), 'Inventory.Stock': ('location', 'product'),
    'Inventory.StockTransaction': ('branch', 'location', 'product'),
    'Inventory.StockAdjustment': ('branch', 'location', 'product'),
    'Inventory.StockMovement': ('branch', 'location', 'product'),
    'Inventory.Purchase': ('branch', 'supplier'), 'Inventory.PurchaseItem': ('purchase', 'product'),
    'Sales.Customer': (), 'Sales.Quotation': ('branch', 'customer'),
    'Sales.QuotationItem': ('quotation', 'product'), 'Sales.Sale': ('branch', 'customer'),
    'Sales.SaleItem': ('sale', 'product'), 'Sales.Invoice': ('branch', 'customer'),
    'Sales.InvoiceItem': ('invoice', 'product'), 'Sales.Layby': ('branch', 'customer'),
    'Sales.LaybyItem': ('layby', 'product'), 'Sales.LaybyPayment': ('layby', 'branch'),
    'Sales.LaybyRefund': ('layby',),
    'Sales.Return': ('branch', 'sale', 'purchase', 'customer', 'supplier'),
    'Sales.ReturnItem': ('return_record', 'product'), 'Sales.DailyReconciliation': (),
    'Expenses.ExpenseCategory': (), 'Expenses.Expense': ('category',),
    'Notifications.Notification': (), 'Notifications.NotificationPreference': (),
    'Sync.Device': ('branch',), 'Sync.SyncOperation': ('sync_device',),
    'Sync.StockConflict': ('location', 'product', 'operation'), 'Sync.ChangeLog': (),
}


def find_problems(apps, schema_editor):
    problems = []
    quote = schema_editor.quote_name
    with schema_editor.connection.cursor() as cursor:
        for label, parents in PARENTS.items():
            model = apps.get_model(label)
            table = quote(model._meta.db_table)
            cursor.execute(f'SELECT count(*) FROM {table} WHERE business_id IS NULL')
            missing = cursor.fetchone()[0]
            if missing:
                problems.append((label, f'{missing} without business'))
            for attr in parents:
                field = model._meta.get_field(attr)
                parent = quote(field.related_model._meta.db_table)
                cursor.execute(
                    f'SELECT count(*) FROM {table} t JOIN {parent} p ON t.{quote(field.column)} = p.id '
                    'WHERE t.business_id IS DISTINCT FROM p.business_id'
                )
                bad = cursor.fetchone()[0]
                if bad:
                    problems.append((label, f'{bad} differ from {attr}'))
    return problems
