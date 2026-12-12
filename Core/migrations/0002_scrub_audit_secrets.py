"""Redact password hashes and 2FA secrets already stored in the audit log.

Phase 0 hotfix. Data only, no schema change. Idempotent and safe to re-run.
Not reversible: the removed values are not kept anywhere (reversing is a
no-op so the migration can still be unapplied).

The logic is copied here, not imported from Core.audit, so later changes to
that module cannot change what this migration does.
"""

import json

from django.db import migrations

SENSITIVE_FIELDS = {
    'password',
    'totp_secret',
    'pending_totp_secret',
    'recovery_code_hashes',
    'last_totp_step',
}
REDACTED = '[redacted]'


def _marker(value):
    if value in (None, '', [], {}, 0):
        return value
    return REDACTED


def scrub(apps, schema_editor):
    AuditLog = apps.get_model('Core', 'AuditLog')
    rows = AuditLog.objects.filter(
        model_label__in=['Accounts.User', 'Accounts.UserSecurity'],
    ).only('pk', 'changes')
    for log in rows.iterator():
        changes = log.changes
        if not isinstance(changes, dict) or not SENSITIVE_FIELDS.intersection(changes):
            continue
        scrubbed = json.loads(json.dumps(changes))
        for field in SENSITIVE_FIELDS.intersection(scrubbed):
            change = scrubbed[field]
            if isinstance(change, dict):
                scrubbed[field] = {'from': _marker(change.get('from')), 'to': _marker(change.get('to'))}
            else:
                scrubbed[field] = REDACTED
        if scrubbed != changes:
            AuditLog.objects.filter(pk=log.pk).update(changes=scrubbed)


class Migration(migrations.Migration):
    dependencies = [
        ('Core', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(scrub, migrations.RunPython.noop),
    ]
