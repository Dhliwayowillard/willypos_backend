"""grant_business_licence: give an existing business its Android licence (Phase 7)."""
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from Core.models import CompanyProfile
from Licensing import android
from Licensing.models import License


def run(*args):
    out = StringIO()
    call_command('grant_business_licence', *args, stdout=out)
    return out.getvalue()


class GrantLicenceTests(TestCase):
    def setUp(self):
        self.biz = CompanyProfile.objects.create(name='Shop A')
        self.other = CompanyProfile.objects.create(name='Shop B')

    def test_enterprise_lifetime_is_active_without_limit(self):
        out = run('--business', str(self.biz.pk), '--plan', 'enterprise', '--duration', 'lifetime')
        self.assertIn('never expires', out)
        lic = License.unscoped.get(business=self.biz)
        self.assertIsNone(lic.expires_at)
        self.assertIsNone(lic.machine_limit)
        state = android.licence_state(self.biz.pk)
        self.assertEqual(state.state, 'ACTIVE')
        self.assertIsNone(state.pos_limit)
        self.assertFalse(License.unscoped.filter(business=self.other).exists())

    def test_second_run_changes_nothing(self):
        run('--business', str(self.biz.pk), '--plan', 'enterprise', '--duration', 'lifetime')
        with self.assertRaises(CommandError):
            run('--business', str(self.biz.pk), '--plan', 'starter', '--duration', 'yearly')
        self.assertEqual(License.unscoped.filter(business=self.biz).count(), 1)

    def test_dry_run_saves_nothing(self):
        out = run('--business', str(self.biz.pk), '--plan', 'business', '--duration', 'yearly', '--dry-run')
        self.assertIn('Dry run', out)
        self.assertFalse(License.unscoped.exists())

    def test_bad_input_is_refused(self):
        with self.assertRaises(CommandError):
            run('--business', '999999', '--plan', 'enterprise', '--duration', 'lifetime')
        with self.assertRaises(CommandError):
            run('--business', str(self.biz.pk), '--plan', 'free_trial', '--duration', 'lifetime')
        self.assertFalse(License.unscoped.exists())

    def test_yearly_business_plan_has_limit_and_expiry(self):
        run('--business', str(self.biz.pk), '--plan', 'business', '--duration', 'yearly')
        lic = License.unscoped.get(business=self.biz)
        self.assertEqual(lic.machine_limit, 5)
        self.assertIsNotNone(lic.expires_at)
