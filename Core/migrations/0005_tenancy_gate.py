"""
Phase 2, step 5 gate (approved 9 December 2026): before any ``business``
column is made required, stop if a single row is still unattributed or
attributed differently from its parent. Same checks as ``tenancy_audit``.
"""
from django.db import migrations

from Core.migrations import _tenancy_check


def gate(apps, schema_editor):
    problems = _tenancy_check.find_problems(apps, schema_editor)
    if problems:
        detail = '; '.join(f'{label}: {what}' for label, what in problems[:20])
        raise RuntimeError(
            'Step 5 stopped: rows without a consistent business. Run '
            f'`manage.py tenancy_audit` for ids. {detail}'
        )


class Migration(migrations.Migration):
    dependencies = [
        ('Core', '0004_tenancy_backfill'),
        ('Sync', '0004_changelog_business'),
    ]

    operations = [migrations.RunPython(gate, migrations.RunPython.noop)]
