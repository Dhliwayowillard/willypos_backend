"""
D1 option (a), approved 9 December 2026: make an existing, named account the
OWNER of a business.

    python manage.py assign_business_owner --business 1 --email willy@pos.com \
        [--first-name Willy --last-name Willy]

* The account is named explicitly by email; ownership is never inferred.
* Its membership of the business becomes OWNER with all branches. Its sign-in,
  password, history and default branch are unchanged; ``role`` is ADMIN so
  today's role checks keep working until Release B reads memberships.
* Superuser status is NOT removed here. D3: it is removed only after the
  platform account has been verified (``--remove-superuser``, run separately).
* Refuses a platform administrator, an inactive account, or a business that
  already has a different active OWNER.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from Accounts.models import User
from Core.models import BusinessMembership, CompanyProfile


class Command(BaseCommand):
    help = 'Make an existing account (named by email) the OWNER of a business.'

    def add_arguments(self, parser):
        parser.add_argument('--business', type=int, required=True)
        parser.add_argument('--email', required=True)
        parser.add_argument('--first-name')
        parser.add_argument('--last-name')
        parser.add_argument(
            '--remove-superuser', action='store_true',
            help='Also remove Django superuser/staff status (only after the platform account is verified, D3).',
        )

    @transaction.atomic
    def handle(self, *args, **options):
        email = options['email'].strip().lower()
        try:
            business = CompanyProfile.objects.select_for_update().get(pk=options['business'])
        except CompanyProfile.DoesNotExist:
            raise CommandError(f"No business with id {options['business']}.")
        users = list(User.objects.filter(email__iexact=email))
        if len(users) != 1:
            raise CommandError(f'Expected exactly one account with email {email}; found {len(users)}.')
        user = users[0]
        if user.is_platform_admin:
            raise CommandError('A platform administrator cannot own a business (D3).')
        if not user.is_active:
            raise CommandError('The account is inactive.')
        other_owner = (
            BusinessMembership.objects.filter(business=business, role=BusinessMembership.OWNER, is_active=True)
            .exclude(user=user).exists()
        )
        if other_owner:
            raise CommandError('This business already has a different active OWNER.')
        if options['remove_superuser'] and not User.objects.filter(
            is_platform_admin=True, is_active=True, is_superuser=True
        ).exists():
            raise CommandError('No active platform administrator exists; superuser status is kept (D3).')

        changed = []
        if options['first_name']:
            user.first_name = options['first_name'].strip()
            changed.append('first_name')
        if options['last_name']:
            user.last_name = options['last_name'].strip()
            changed.append('last_name')
        if user.role != User.ADMIN:
            user.role = User.ADMIN
            changed.append('role')
        # The account's branch is left as it is: today's screens use it as the
        # default branch for selling. The OWNER membership covers all branches.
        if options['remove_superuser']:
            user.is_superuser = user.is_staff = False
            changed += ['is_superuser', 'is_staff']
        if changed:
            user._skip_membership_sync = True
            user.save(update_fields=changed)

        membership, _ = BusinessMembership.objects.get_or_create(
            user=user, business=business, defaults={'role': BusinessMembership.OWNER},
        )
        membership.role = BusinessMembership.OWNER
        membership.all_branches = True
        membership.is_active = True
        membership.save()
        membership.branches.clear()

        self.stdout.write(self.style.SUCCESS(
            f'User {user.pk} is now the OWNER of business {business.pk} (all branches).'
        ))
        self.stdout.write(
            'Superuser status removed.' if options['remove_superuser'] else
            'Superuser status kept until the platform account is verified (D3); then run again with --remove-superuser.'
        )
