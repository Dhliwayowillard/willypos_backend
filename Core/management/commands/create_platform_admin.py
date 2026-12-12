"""
Phase 2, step 8 (D3): create the WillyPOS platform administrator account.

    python manage.py create_platform_admin --email admin@pos.com --first-name Willy --last-name Willy

* A new account with ``is_platform_admin`` and Django superuser status (needed
  today for the Django admin and platform licensing actions, D11 V4).
* No business membership (D3). Separation from business data is enforced by
  request scoping (Release B); until then superuser status still opens
  business endpoints, exactly as the existing superuser does today.
* No password is accepted; set it with ``python manage.py changepassword``.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from Accounts.models import User


class Command(BaseCommand):
    help = 'Create the platform administrator account (no password; set it with changepassword).'

    def add_arguments(self, parser):
        parser.add_argument('--email', required=True)
        parser.add_argument('--first-name', required=True)
        parser.add_argument('--last-name', required=True)

    @transaction.atomic
    def handle(self, *args, **options):
        email = options['email'].strip().lower()
        if User.objects.filter(email__iexact=email).exists() or User.objects.filter(username__iexact=email).exists():
            raise CommandError(f'{email} is already used by another account.')
        user = User(
            username=email, email=email,
            first_name=options['first_name'].strip(), last_name=options['last_name'].strip(),
            role=User.AUDITOR, branch=None,
            is_staff=True, is_superuser=True, is_platform_admin=True, is_active=True,
        )
        user.set_unusable_password()
        user.save()
        self.stdout.write(self.style.SUCCESS(f'Created platform administrator {email} (user {user.pk}).'))
        self.stdout.write(
            'No password is set. Set it in your own terminal:\n'
            f'    python manage.py changepassword {email}'
        )
