"""Aggregate fingerprint of a WillyPOS database, for before/after comparison.

    source backend/scripts/staging/staging_env.sh
    backend/venv/bin/python backend/scripts/staging/integrity_report.py > before.json
    ...run the migration rehearsal...
    backend/venv/bin/python backend/scripts/staging/integrity_report.py > after.json
    backend/venv/bin/python backend/scripts/staging/integrity_report.py --compare before.json after.json

The output holds only counts and sums: never a name, e-mail or other value
from a row, so it is safe to keep in reports. It covers, for every model:
  * the row count and the highest primary key;
  * the sum of every decimal field (money) and every integer field whose
    name contains "quantity", "qty", "stock" or "seq";
  * the number of rows with an empty branch, where the model has one.
It refuses to run unless WILLYPOS_STAGING=1, so it cannot be pointed at the
development or production database by accident.
"""
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
APPS = {'Core', 'Accounts', 'Inventory', 'Sales', 'Expenses', 'Notifications', 'Licensing', 'Sync'}
QTY_HINTS = ('quantity', 'qty', 'stock', 'seq')


def compare(before_path, after_path):
    before = json.loads(Path(before_path).read_text())
    after = json.loads(Path(after_path).read_text())
    differences = 0
    for model in sorted(set(before) | set(after)):
        b, a = before.get(model, {}), after.get(model, {})
        for key in sorted(set(b) | set(a)):
            if b.get(key) != a.get(key):
                differences += 1
                print(f'{model}.{key}: {b.get(key)!r} -> {a.get(key)!r}')
    print(f'{differences} difference(s).')
    return 1 if differences else 0


def report():
    if os.environ.get('WILLYPOS_STAGING') != '1':
        sys.exit('Refusing: source scripts/staging/staging_env.sh first.')
    sys.path.insert(0, str(BACKEND))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'Core.settings')
    import logging
    import django
    django.setup()
    logging.disable(logging.CRITICAL)
    from django.apps import apps
    from django.db import connection
    from django.db.models import Count, Max, Sum
    from django.db.models import fields as f

    if 'staging' not in connection.settings_dict['NAME']:
        sys.exit('Refusing: the connected database is not a staging database.')

    out = {}
    tables = set(connection.introspection.table_names())
    for model in apps.get_models():
        meta = model._meta
        if meta.app_label not in APPS or meta.db_table not in tables:
            continue  # tables a rolled-back migration has removed are simply absent
        row = {}
        agg = {'_count': Count('pk'), '_max_pk': Max('pk')}
        for field in meta.concrete_fields:
            if isinstance(field, f.DecimalField) or (
                isinstance(field, f.IntegerField) and not field.primary_key
                and not field.is_relation and any(h in field.name for h in QTY_HINTS)
            ):
                agg[f'sum_{field.name}'] = Sum(field.name)
        values = model.objects.aggregate(**agg)
        for key, value in values.items():
            row[key.lstrip('_')] = str(value) if isinstance(value, Decimal) else value
        for field in meta.concrete_fields:
            if field.is_relation and field.name == 'branch' and field.null:
                row['null_branch'] = model.objects.filter(branch__isnull=True).count()
        out[meta.label] = row
    print(json.dumps(out, indent=1, sort_keys=True))


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--compare':
        sys.exit(compare(sys.argv[2], sys.argv[3]))
    report()
