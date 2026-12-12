"""Re-encrypt stored TOTP secrets under TWO_FACTOR_ENCRYPTION_KEY.

Run once after setting TWO_FACTOR_ENCRYPTION_KEY, while SECRET_KEY is still
the one the secrets were written under. Safe to run more than once.

Recovery-code hashes cannot be re-keyed (the codes themselves are not
stored); they keep working through the legacy key until SECRET_KEY changes,
so before rotating SECRET_KEY ask 2FA users to turn 2FA off and on again.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from Accounts.models import UserSecurity
from Accounts.security import rotate_secret


class Command(BaseCommand):
    help = 'Re-encrypt two-factor secrets under TWO_FACTOR_ENCRYPTION_KEY.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report what would change, change nothing.')

    def handle(self, *args, dry_run=False, **options):
        if not (getattr(settings, 'TWO_FACTOR_ENCRYPTION_KEY', '') or '').strip():
            raise CommandError('TWO_FACTOR_ENCRYPTION_KEY is not set.')

        changed = 0
        with transaction.atomic():
            rows = UserSecurity.objects.select_for_update().exclude(totp_secret='', pending_totp_secret='')
            for security in rows:
                new_active = rotate_secret(security.totp_secret)
                new_pending = rotate_secret(security.pending_totp_secret)
                if (new_active, new_pending) == (security.totp_secret, security.pending_totp_secret):
                    continue
                changed += 1
                if not dry_run:
                    UserSecurity.objects.filter(pk=security.pk).update(
                        totp_secret=new_active, pending_totp_secret=new_pending,
                    )
            if dry_run:
                transaction.set_rollback(True)

        verb = 'Would re-encrypt' if dry_run else 'Re-encrypted'
        self.stdout.write(self.style.SUCCESS(f'{verb} secrets for {changed} user(s).'))
