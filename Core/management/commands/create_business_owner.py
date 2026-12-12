"""
Phase 2, step 8 (D1): create the OWNER account of an existing business.

    python manage.py create_business_owner --business 1 \
        --email willy@pos.com --first-name Willy --last-name Willy

* A new account. It never converts an existing one, and never infers the owner
  from usernames, emails or superuser status (D1).
* No password is accepted. The account is created with an unusable password;
  the owner then sets one in their own terminal:
      python manage.py changepassword willy@pos.com
* The account gets an OWNER membership of the business covering all branches,
  and ``role=ADMIN`` with no branch so today's role checks keep working until
  Release B reads memberships. It is not a superuser and not a platform admin.
* Refuses if the email is already used, or the business already has an active
  OWNER.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from Accounts.models import User
from Core.models import BusinessMembership, CompanyProfile


class Command(BaseCommand):
    help = 'Create the OWNER account of a business (no password; set it with changepassword).'

    def add_arguments(self, parser):
        parser.add_argument('--business', type=int, required=True, help='Business id (CompanyProfile pk).')
        parser.add_argument('--email', required=True)
        parser.add_argument('--first-name', required=True)
        parser.add_argument('--last-name', required=True)
        parser.add_argument('--phone', default='')

    @transaction.atomic
    def handle(self, *args, **options):
        email = options['email'].strip().lower()
        try:
            business = CompanyProfile.objects.select_for_update().get(pk=options['business'])
        except CompanyProfile.DoesNotExist:
            raise CommandError(f"No business with id {options['business']}.")
        if User.objects.filter(email__iexact=email).exists() or User.objects.filter(username__iexact=email).exists():
            raise CommandError(f'{email} is already used by another account. The OWNER must be a new account (D1).')
        if BusinessMembership.objects.filter(business=business, role=BusinessMembership.OWNER, is_active=True).exists():
            raise CommandError('This business already has an active OWNER.')

        user = User(
            username=email, email=email,
            first_name=options['first_name'].strip(), last_name=options['last_name'].strip(),
            phone=options['phone'] or None, role=User.ADMIN, branch=None,
            is_staff=False, is_superuser=False, is_platform_admin=False, is_active=True,
        )
        user.set_unusable_password()
        user._skip_membership_sync = True
        user.save()
        BusinessMembership.objects.create(
            user=user, business=business, role=BusinessMembership.OWNER, all_branches=True,
        )
        self.stdout.write(self.style.SUCCESS(
            f'Created OWNER account {email} (user {user.pk}) for business {business.pk}.'
        ))
        self.stdout.write(
            'No password is set. The owner sets it in their own terminal:\n'
            f'    python manage.py changepassword {email}'
        )
