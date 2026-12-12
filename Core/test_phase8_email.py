"""Phase 8: owner email verification (approved 2026-12-09).

The owner gets a 6-digit code by email; setup continues at once; the free
trial starts only when the code is entered, once per owner email.
"""
import re
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from Accounts.models import User
from Core.models import CompanyProfile, EmailVerification, TrialClaim
from Core.test_phase3_registration import Base, payload
from Licensing.models import License

SETTINGS = dict(REGISTRATION_ENABLED=True, LICENSE_ENFORCEMENT_ENABLED=False, TRIAL_DAYS=30,
                EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')


def code_in(message):
    return re.search(r'\b(\d{6})\b', message.body).group(1)


@override_settings(**SETTINGS)
class EmailVerificationTests(Base):
    def register(self, body=None):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.complete(self.start(), body or payload())
        self.assertEqual(response.status_code, 201, response.content[:300])
        owner = APIClient()
        owner.credentials(HTTP_AUTHORIZATION=f"Token {response.json()['token']}")
        return response.json(), owner

    def verify(self, owner, code):
        return owner.post('/api/registration/email/verify/', {'code': code}, format='json')

    def resend(self, owner):
        with self.captureOnCommitCallbacks(execute=True):
            return owner.post('/api/registration/email/resend/', format='json')

    def test_code_is_emailed_and_only_its_hash_is_stored(self):
        body, _ = self.register()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['owner@newshop.example'])
        code = code_in(mail.outbox[0])
        row = EmailVerification.objects.get()
        self.assertNotIn(code, row.code_hash)
        self.assertEqual(len(row.code_hash), 64)
        self.assertEqual(body['licence']['status'], 'PENDING_VERIFICATION')
        self.assertIn('6-digit code', body['licence']['reason'])

    def test_setup_continues_before_verifying(self):
        _, owner = self.register()
        self.assertEqual(owner.get('/api/core/company-profile/').status_code, 200)
        self.assertEqual(owner.get('/api/registration/email/').json()['verified'], False)

    def test_right_code_verifies_and_starts_the_trial_now(self):
        _, owner = self.register()
        response = self.verify(owner, code_in(mail.outbox[0]))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['verified'])
        self.assertEqual(response.json()['trial']['status'], 'TRIAL')
        licence = License.unscoped.get()
        self.assertLess(abs((licence.activated_at - timezone.now()).total_seconds()), 60)
        self.assertEqual(TrialClaim.objects.count(), 1)
        # The licence screen sees the same.
        mine = owner.get('/api/licensing/business/').json()
        self.assertEqual((mine['state'], mine['plan']), ('ACTIVE', 'free_trial'))
        self.assertTrue(mine['email_verification']['verified'])
        # Verifying again changes nothing.
        again = self.verify(owner, '000000')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(License.unscoped.count(), 1)

    def test_code_with_spaces_is_accepted(self):
        _, owner = self.register()
        code = code_in(mail.outbox[0])
        self.assertEqual(self.verify(owner, f'{code[:3]} {code[3:]}').status_code, 200)

    def test_wrong_codes_are_limited_to_five(self):
        _, owner = self.register()
        code = code_in(mail.outbox[0])
        wrong = '000000' if code != '000000' else '111111'
        for left in (4, 3, 2, 1, 0):
            response = self.verify(owner, wrong)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()['tries_left'], left)
        blocked = self.verify(owner, code)  # even the right code: a new one must be sent
        self.assertEqual((blocked.status_code, blocked.json()['code']), (429, 'too_many_attempts'))
        self.assertFalse(License.unscoped.exists())

    def test_expired_code_is_refused(self):
        _, owner = self.register()
        EmailVerification.objects.update(code_expires_at=timezone.now() - timedelta(seconds=1))
        response = self.verify(owner, code_in(mail.outbox[0]))
        self.assertEqual((response.status_code, response.json()['code']), (410, 'code_expired'))

    def test_resend_waits_a_minute_and_replaces_the_code(self):
        _, owner = self.register()
        first = code_in(mail.outbox[0])
        too_soon = self.resend(owner)
        self.assertEqual((too_soon.status_code, too_soon.json()['code']), (429, 'too_soon'))
        self.assertIn('Retry-After', too_soon)
        EmailVerification.objects.update(last_sent_at=timezone.now() - timedelta(minutes=2))
        self.assertEqual(self.resend(owner).status_code, 200)
        self.assertEqual(len(mail.outbox), 2)
        second = code_in(mail.outbox[1])
        if first != second:
            self.assertEqual(self.verify(owner, first).status_code, 400)
        self.assertEqual(self.verify(owner, second).status_code, 200)

    def test_resend_is_capped_per_day(self):
        _, owner = self.register()
        for _ in range(4):
            EmailVerification.objects.update(last_sent_at=timezone.now() - timedelta(minutes=2))
            self.assertEqual(self.resend(owner).status_code, 200)
        EmailVerification.objects.update(last_sent_at=timezone.now() - timedelta(minutes=2))
        capped = self.resend(owner)
        self.assertEqual((capped.status_code, capped.json()['code']), (429, 'too_many_codes'))
        # A day later the owner can try again.
        EmailVerification.objects.update(window_started_at=timezone.now() - timedelta(hours=25),
                                          last_sent_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(self.resend(owner).status_code, 200)

    def test_send_failure_does_not_break_registration_or_leak_the_code(self):
        with mock.patch('Core.email_verification.send_mail', side_effect=OSError('smtp down')), \
                self.assertLogs('Core.email_verification', level='WARNING') as logs:
            body, owner = self.register()
        self.assertEqual(body['licence']['status'], 'PENDING_VERIFICATION')
        self.assertNotRegex(' '.join(logs.output), r'\d{6}')
        EmailVerification.objects.update(last_sent_at=timezone.now() - timedelta(minutes=2))
        self.assertEqual(self.resend(owner).status_code, 200)  # "Send again" works once email is back
        self.assertEqual(len(mail.outbox), 1)

    def test_trial_is_once_per_owner_email_even_after_verifying(self):
        _, owner = self.register()
        earlier = CompanyProfile.objects.create(name='Earlier')
        TrialClaim.objects.create(email_hash=TrialClaim.hash_email('owner@newshop.example'), business=earlier)
        response = self.verify(owner, code_in(mail.outbox[0]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['trial']['status'], 'NONE')
        self.assertFalse(License.unscoped.exists())

    def test_users_without_a_verification_row_are_not_asked(self):
        user = User.objects.create_user(username='old@shop.example', email='old@shop.example', password='x-Pass#123')
        client = APIClient()
        client.force_authenticate(user)
        status = client.get('/api/registration/email/').json()
        self.assertEqual((status['required'], status['verified']), (False, True))
        self.assertEqual(client.post('/api/registration/email/resend/').status_code, 409)

    def test_signed_out_callers_are_refused(self):
        anon = APIClient()
        self.assertIn(anon.get('/api/registration/email/').status_code, (401, 403))
        self.assertIn(anon.post('/api/registration/email/verify/', {'code': '123456'}).status_code, (401, 403))

    def test_one_owner_cannot_verify_another(self):
        _, owner_one = self.register()
        code_one = code_in(mail.outbox[0])
        other = payload()
        other['owner']['email'] = 'second@othershop.example'
        other['business']['name'] = 'Other Shop'
        _, owner_two = self.register(other)
        self.assertEqual(self.verify(owner_two, code_one).status_code, 400)
        self.assertFalse(EmailVerification.objects.get(email='owner@newshop.example').is_verified)


class RegistrationNeedsEmailTests(TestCase):
    def deploy_check(self):
        call_command('check', '--deploy', '--fail-level', 'ERROR', stdout=open('/dev/null', 'w'),
                     stderr=open('/dev/null', 'w'))

    def is_open(self):
        return APIClient().get('/api/registration/status/').json()['registration_open']

    @override_settings(REGISTRATION_ENABLED=True, DEBUG=False,
                       EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend')
    def test_console_email_keeps_registration_closed_on_a_live_server(self):
        self.assertFalse(self.is_open())
        self.assertEqual(APIClient().post('/api/registration/sessions/', {'setup_id': 'x'}).status_code, 404)
        with self.assertRaises(SystemCheckError):
            self.deploy_check()

    @override_settings(REGISTRATION_ENABLED=True, DEBUG=False,
                       EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend', EMAIL_HOST='localhost')
    def test_smtp_to_localhost_is_not_real_delivery(self):
        self.assertFalse(self.is_open())

    @override_settings(REGISTRATION_ENABLED=True, DEBUG=True,
                       EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend')
    def test_local_debug_server_may_use_the_console(self):
        self.assertTrue(self.is_open())

    @override_settings(REGISTRATION_ENABLED=True, DEBUG=False,
                       EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend', EMAIL_HOST='smtp.example.com')
    def test_real_smtp_opens_registration(self):
        self.assertTrue(self.is_open())

    @override_settings(REGISTRATION_ENABLED=False, DEBUG=True)
    def test_closed_stays_closed(self):
        self.assertFalse(self.is_open())
