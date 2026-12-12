"""Give one business an Android licence (D9/D21, Phase 7).

Platform-admin tool. It refuses if the business already has an active licence,
so running it twice does nothing. Use --dry-run to see what would happen.

    python manage.py grant_business_licence --business 1 --plan enterprise --duration lifetime
"""
import secrets
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from Core.models import CompanyProfile
from Licensing.models import License

DURATION_DAYS = {'trial': 30, '3_months': 90, 'yearly': 365}


class Command(BaseCommand):
    help = 'Give a business an Android licence (refuses if it already has an active one).'

    def add_arguments(self, parser):
        parser.add_argument('--business', type=int, required=True, help='Business (CompanyProfile) id')
        parser.add_argument('--plan', required=True, choices=[c for c, _ in License.PLAN_CHOICES])
        parser.add_argument('--duration', required=True, choices=[c for c, _ in License.SUBSCRIPTION_DURATION_CHOICES])
        parser.add_argument('--note', default='', help='Why the licence was given')
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, business, plan, duration, note, dry_run, **options):
        if duration not in License.VALID_DURATIONS.get(plan, set()):
            raise CommandError(f'{duration} is not allowed for the {plan} plan.')
        biz = CompanyProfile.objects.filter(pk=business).first()
        if biz is None:
            raise CommandError(f'No business with id {business}.')
        existing = License.unscoped.filter(business=biz, is_active=True).first()
        if existing is not None:
            raise CommandError(
                f'Business {business} already has an active licence ({existing.plan}, {existing.subscription_duration}). Nothing changed.'
            )

        now = timezone.now()
        expires = None if duration == 'lifetime' else now + timedelta(days=DURATION_DAYS[duration])
        summary = f'business {business} ({biz.name}): {plan}, {duration}, ' + (
            'never expires' if expires is None else f'expires {expires:%Y-%m-%d}'
        )
        if dry_run:
            self.stdout.write(f'Dry run, nothing saved. Would give {summary}.')
            return

        with transaction.atomic():
            License.unscoped.create(
                business=biz,
                license_key=f'WPA-{secrets.token_urlsafe(24)}',
                plan=plan,
                subscription_duration=duration,
                machine_limit=License.PLAN_MACHINE_LIMITS.get(plan),
                activated_at=now,
                expires_at=expires,
                customer_name=biz.name,
                notes=note or 'Given with grant_business_licence (Phase 7).',
            )
        self.stdout.write(self.style.SUCCESS(f'Licence given: {summary}.'))
