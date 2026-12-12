"""
D18: list memberships that grant no branch data, for your decision.

    python manage.py membership_report

Prints user ids, roles and flags only (no names or emails).
"""
from django.core.management.base import BaseCommand

from Accounts.models import User
from Core.models import BusinessMembership


class Command(BaseCommand):
    help = 'List users whose membership grants no branch, and users with no membership.'

    def handle(self, *args, **options):
        no_branch = (
            BusinessMembership.objects.filter(all_branches=False, branches__isnull=True)
            .exclude(role__in=BusinessMembership.BUSINESS_WIDE_ROLES)
            .order_by('business_id', 'user_id')
        )
        self.stdout.write('Memberships with no branch (see no branch data until a branch is assigned):')
        for m in no_branch:
            self.stdout.write(f'  business {m.business_id}  user {m.user_id}  role {m.role}  active {m.is_active}')
        if not no_branch:
            self.stdout.write('  none')
        orphans = User.objects.filter(is_platform_admin=False, memberships__isnull=True).order_by('pk')
        self.stdout.write('Users with no membership (not platform administrators):')
        for u in orphans:
            self.stdout.write(f'  user {u.pk}  role {u.role}  active {u.is_active}')
        if not orphans:
            self.stdout.write('  none')
        platform = User.objects.filter(is_platform_admin=True).order_by('pk')
        self.stdout.write('Platform administrators: ' + (', '.join(f'user {u.pk}' for u in platform) or 'none'))
        legacy = User.objects.filter(is_superuser=True, is_platform_admin=False).order_by('pk')
        self.stdout.write(
            'Superusers that are not platform administrators (retire after the new accounts are verified): '
            + (', '.join(f'user {u.pk}' for u in legacy) or 'none')
        )
