"""
Phase 2, step 5 gate: check every tenant row's business attribution.

    python manage.py tenancy_audit [--json]

For every table in ``Core.tenancy.TENANT_PARENTS`` (plus the ChangeLog) it
reports:

* ``unattributed``: rows with no business;
* ``conflicts``: per parent, rows whose business differs from the parent's;
* ``no_branch``: for branch tables, rows with no branch (information only:
  they do not block step 5, but are listed for your decision).

Only counts and row ids are printed, never row contents. The exit status is 1
when any row is unattributed or conflicting, so the step-5 migration can be
gated on it.
"""
import json

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import connection

from Core.tenancy import TENANT_PARENTS

MAX_IDS = 50


class Command(BaseCommand):
    help = 'Report rows whose business attribution is missing or inconsistent.'

    def add_arguments(self, parser):
        parser.add_argument('--json', action='store_true', help='Machine-readable output.')

    def handle(self, *args, **options):
        report = {'businesses': apps.get_model('Core', 'CompanyProfile').objects.count(), 'tables': {}}
        problems = 0
        labels = list(TENANT_PARENTS) + ['Sync.ChangeLog']
        quote = connection.ops.quote_name
        with connection.cursor() as cursor:
            for label in labels:
                model = apps.get_model(label)
                table = quote(model._meta.db_table)
                entry = {}
                pk = quote(model._meta.pk.column)
                cursor.execute(f'SELECT {pk} FROM {table} WHERE business_id IS NULL ORDER BY {pk}')
                ids = [r[0] for r in cursor.fetchall()]
                entry['unattributed'] = len(ids)
                if ids:
                    entry['unattributed_ids'] = ids[:MAX_IDS]
                    problems += len(ids)
                conflicts = {}
                for attr in TENANT_PARENTS.get(label, ()):
                    field = model._meta.get_field(attr)
                    parent = quote(field.related_model._meta.db_table)
                    cursor.execute(
                        f'SELECT t.id FROM {table} t JOIN {parent} p ON t.{quote(field.column)} = p.id '
                        'WHERE t.business_id IS DISTINCT FROM p.business_id ORDER BY t.id'
                    )
                    bad = [r[0] for r in cursor.fetchall()]
                    if bad:
                        conflicts[attr] = {'count': len(bad), 'ids': bad[:MAX_IDS]}
                        problems += len(bad)
                if conflicts:
                    entry['conflicts'] = conflicts
                if 'branch' in {f.name for f in model._meta.fields} and label != 'Core.Branch':
                    cursor.execute(f'SELECT count(*) FROM {table} WHERE branch_id IS NULL')
                    entry['no_branch'] = cursor.fetchone()[0]
                cursor.execute(f'SELECT count(*) FROM {table}')
                entry['rows'] = cursor.fetchone()[0]
                report['tables'][label] = entry
        report['problems'] = problems

        if options['json']:
            self.stdout.write(json.dumps(report, indent=1, sort_keys=True))
        else:
            self.stdout.write(f"Businesses: {report['businesses']}")
            for label, entry in report['tables'].items():
                line = f"{label:38} rows={entry['rows']:>7} unattributed={entry['unattributed']}"
                if 'no_branch' in entry:
                    line += f" no_branch={entry['no_branch']}"
                if entry.get('conflicts'):
                    line += ' CONFLICTS=' + ','.join(f"{k}:{v['count']}" for k, v in entry['conflicts'].items())
                self.stdout.write(line)
            self.stdout.write(f'Problems: {problems}')
        if problems:
            raise SystemExit(1)
