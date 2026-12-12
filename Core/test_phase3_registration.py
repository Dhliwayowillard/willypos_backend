"""Phase 3: business registration, business settings (D8) and payment methods.

Exit criterion: one atomic call creates a business and owner; retries are safe.

ClosedRegistrationTests   registration is off by default (no onboarding before Release D)
RegistrationFlowTests     session, progress, completion, everything created, token works
IdempotencyTests          retry returns the same business; different payload refused
RegistrationGuardTests    email in use, weak password, bad codes, expiry, secrets in progress
TrialTests                30-day trial once per owner email (D21)
NewBusinessIsolationTests a registered business sees none of the existing business's data
SettingsAndPaymentTests   business settings and payment methods per business
"""
import uuid
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from Accounts.models import User
from Core.models import (
    Branch, BusinessMembership, BusinessSettings, CompanyProfile, PaymentMethod, SetupSession, TrialClaim,
)
from Inventory.models import Category, Location, Product
from Licensing.models import License

PASSWORD = 'Str0ng-Passphrase!42'


def payload(email='owner@newshop.example', name='New Shop', **overrides):
    body = {
        'business': {'name': name, 'country': 'ZW', 'timezone': 'Africa/Harare', 'currency_code': 'usd',
                     'phone': '0771000000', 'city': 'Harare'},
        'branch': {'name': 'Town', 'code': 'twn'},
        'owner': {'first_name': 'Ann', 'last_name': 'Owner', 'email': email, 'password': PASSWORD},
    }
    body.update(overrides)
    return body


class Base(TestCase):
    def setUp(self):
        cache.clear()  # registration throttle counters live in the cache
        self.client = APIClient()

    def start(self):
        setup_id = str(uuid.uuid4())
        response = self.client.post('/api/registration/sessions/', {'setup_id': setup_id}, format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        return setup_id

    def complete(self, setup_id, body=None):
        return self.client.post(f'/api/registration/sessions/{setup_id}/complete/', body or payload(), format='json')


@override_settings(REGISTRATION_ENABLED=False)  # the code default; independent of a local .env
class ClosedRegistrationTests(Base):
    def test_closed_by_default(self):
        self.assertFalse(self.client.get('/api/registration/status/').json()['registration_open'])
        setup_id = str(uuid.uuid4())
        self.assertEqual(self.client.post('/api/registration/sessions/', {'setup_id': setup_id},
                                          format='json').status_code, 404)
        self.assertEqual(self.complete(setup_id).status_code, 404)
        self.assertEqual(CompanyProfile.objects.count(), 0)


@override_settings(REGISTRATION_ENABLED=True, LICENSE_ENFORCEMENT_ENABLED=False)
class RegistrationFlowTests(Base):
    def test_full_flow_creates_everything_in_one_call(self):
        self.assertTrue(self.client.get('/api/registration/status/').json()['registration_open'])
        setup_id = self.start()
        progress = self.client.patch(f'/api/registration/sessions/{setup_id}/',
                                     {'step': 'business', 'data': {'business': {'name': 'New Shop'}}},
                                     format='json')
        self.assertEqual(progress.status_code, 200)
        resumed = self.client.get(f'/api/registration/sessions/{setup_id}/').json()
        self.assertEqual((resumed['step'], resumed['data']['business']['name']), ('business', 'New Shop'))

        response = self.complete(setup_id)
        self.assertEqual(response.status_code, 201, response.content[:500])
        body = response.json()
        business = CompanyProfile.objects.get(public_id=body['business']['public_id'])
        owner = User.objects.get(email='owner@newshop.example')

        self.assertEqual(business.name, 'New Shop')
        self.assertIsNotNone(business.setup_completed_at)
        self.assertEqual(BusinessSettings.objects.get(business=business).currency_code, 'USD')
        membership = BusinessMembership.objects.get(user=owner)
        self.assertEqual((membership.business_id, membership.role, membership.all_branches),
                         (business.pk, 'OWNER', True))
        self.assertFalse(owner.is_superuser or owner.is_platform_admin)
        self.assertTrue(owner.check_password(PASSWORD))
        branch = Branch.unscoped.get(business=business)
        self.assertEqual((branch.name, branch.code, owner.branch_id), ('Town', 'TWN', branch.pk))
        self.assertTrue(Location.unscoped.filter(business=business, branch=branch).exists())
        self.assertEqual(
            list(PaymentMethod.unscoped.filter(business=business).values_list('name', flat=True)),
            ['Cash', 'Card', 'Mobile money'],
        )
        self.assertEqual(SetupSession.objects.get(setup_id=setup_id).status, 'COMPLETED')
        # Phase 8: the trial starts when the owner confirms their email.
        self.assertEqual(body['licence']['status'], 'PENDING_VERIFICATION')
        self.assertEqual(body['email_verification']['required'], True)
        self.assertEqual(body['email_verification']['verified'], False)

        # The returned token signs the owner straight in to their own business.
        owner_client = APIClient()
        owner_client.credentials(HTTP_AUTHORIZATION=f"Token {body['token']}")
        profile = owner_client.get('/api/core/company-profile/')
        self.assertEqual(profile.status_code, 200)
        self.assertEqual(profile.json()['name'], 'New Shop')

    def test_custom_payment_methods(self):
        setup_id = self.start()
        response = self.complete(setup_id, payload(payment_methods=['Cash', 'EcoCash', 'cash']))
        self.assertEqual(response.status_code, 201, response.content[:300])
        business = CompanyProfile.objects.get(public_id=response.json()['business']['public_id'])
        self.assertEqual(
            list(PaymentMethod.unscoped.filter(business=business).values_list('name', 'kind')),
            [('Cash', 'CASH'), ('EcoCash', 'OTHER')],
        )

    def test_complete_without_prior_session_call(self):
        response = self.complete(str(uuid.uuid4()))
        self.assertEqual(response.status_code, 201, response.content[:300])


@override_settings(REGISTRATION_ENABLED=True, LICENSE_ENFORCEMENT_ENABLED=False)
class IdempotencyTests(Base):
    def test_retry_returns_the_same_business(self):
        setup_id = self.start()
        first = self.complete(setup_id)
        second = self.complete(setup_id)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()['business']['public_id'], second.json()['business']['public_id'])
        self.assertEqual(first.json()['token'], second.json()['token'])
        self.assertFalse(second.json()['created'])
        self.assertEqual(CompanyProfile.objects.count(), 1)
        self.assertEqual(User.objects.filter(email='owner@newshop.example').count(), 1)
        self.assertEqual(License.unscoped.count(), 0)  # Phase 8: no trial before the email is confirmed
        from Core.models import EmailVerification
        self.assertEqual(EmailVerification.objects.count(), 1)

    def test_different_details_after_completion_are_refused(self):
        setup_id = self.start()
        self.complete(setup_id)
        response = self.complete(setup_id, payload(name='Another Name'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'setup_already_completed')
        self.assertEqual(CompanyProfile.objects.count(), 1)

    def test_retry_without_the_password_gets_no_token(self):
        setup_id = self.start()
        self.complete(setup_id)
        replay = payload()
        replay['owner']['password'] = 'Another-Str0ng-Pass!9'
        response = self.complete(setup_id, replay)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('token', response.json())

    def test_failure_leaves_nothing_behind(self):
        setup_id = self.start()
        from unittest import mock
        with mock.patch('Core.email_verification.start_for_new_owner', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                self.complete(setup_id)
        self.assertEqual(CompanyProfile.objects.count(), 0)
        self.assertFalse(User.objects.filter(email='owner@newshop.example').exists())
        self.assertEqual(SetupSession.objects.get(setup_id=setup_id).status, 'PENDING')
        # ...and the same setup can then be completed.
        self.assertEqual(self.complete(setup_id).status_code, 201)


@override_settings(REGISTRATION_ENABLED=True, LICENSE_ENFORCEMENT_ENABLED=False)
class RegistrationGuardTests(Base):
    def test_email_in_use_is_refused_without_side_effects(self):
        User.objects.create_user(username='taken', email='owner@newshop.example', password='x')
        response = self.complete(self.start())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'email_in_use')
        self.assertEqual(CompanyProfile.objects.count(), 0)

    def test_weak_password_and_bad_codes(self):
        setup_id = self.start()
        weak = payload()
        weak['owner']['password'] = '1234'
        self.assertEqual(self.complete(setup_id, weak).status_code, 400)
        for field, value in (('currency_code', 'DOLLARS'), ('timezone', 'Mars/Base'), ('country', 'ZWE')):
            body = payload()
            body['business'][field] = value
            with self.subTest(field=field):
                self.assertEqual(self.complete(setup_id, body).status_code, 400)
        self.assertEqual(CompanyProfile.objects.count(), 0)

    def test_expired_session(self):
        setup_id = self.start()
        SetupSession.objects.filter(setup_id=setup_id).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.complete(setup_id).status_code, 410)
        self.assertEqual(self.client.get(f'/api/registration/sessions/{setup_id}/').json()['status'], 'EXPIRED')

    def test_password_never_saved_with_progress(self):
        setup_id = self.start()
        response = self.client.patch(f'/api/registration/sessions/{setup_id}/',
                                     {'step': 'owner', 'data': {'owner': {'password': PASSWORD}}}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(SetupSession.objects.get(setup_id=setup_id).data, {})

    def test_bad_setup_id(self):
        self.assertEqual(self.client.post('/api/registration/sessions/', {'setup_id': 'abc'},
                                          format='json').status_code, 400)


@override_settings(REGISTRATION_ENABLED=True, LICENSE_ENFORCEMENT_ENABLED=False, TRIAL_DAYS=30)
class TrialTests(Base):
    def test_trial_is_thirty_days(self):
        import re
        from django.core import mail
        with self.captureOnCommitCallbacks(execute=True):
            response = self.complete(self.start())
        self.assertFalse(License.unscoped.exists())
        code = re.search(r'\b(\d{6})\b', mail.outbox[-1].body).group(1)
        owner = APIClient()
        owner.credentials(HTTP_AUTHORIZATION=f"Token {response.json()['token']}")
        verified = owner.post('/api/registration/email/verify/', {'code': code}, format='json')
        self.assertEqual(verified.status_code, 200, verified.content)
        self.assertEqual(verified.json()['trial']['status'], 'TRIAL')
        licence = License.unscoped.get()
        self.assertEqual((licence.plan, licence.machine_limit), ('free_trial', 2))
        self.assertAlmostEqual((licence.expires_at - licence.activated_at).days, 30)

    def test_trial_device_limit_is_a_maximum_of_two(self):
        from django.core.exceptions import ValidationError
        business = CompanyProfile.objects.create(name='Limits')
        now = timezone.now()
        common = dict(business=business, plan='free_trial', subscription_duration='trial',
                      activated_at=now, expires_at=now + timedelta(days=30), license_payload={})
        older = License.unscoped.create(license_key='WPA-OLD-ONE', machine_limit=1, **common)
        older.save()  # an existing 1-device trial stays valid
        License.unscoped.create(license_key='WPA-NEW-TWO', machine_limit=2, **common)
        with self.assertRaises(ValidationError):
            License.unscoped.create(license_key='WPA-BAD-THREE', machine_limit=3, **common)

    def test_trial_only_once_per_owner_email(self):
        existing = CompanyProfile.objects.create(name='Earlier')
        TrialClaim.objects.create(email_hash=TrialClaim.hash_email(' Owner@NewShop.example '), business=existing)
        response = self.complete(self.start())
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['licence']['status'], 'NONE')
        self.assertFalse(License.unscoped.exists())


@override_settings(REGISTRATION_ENABLED=True, LICENSE_ENFORCEMENT_ENABLED=False)
class NewBusinessIsolationTests(Base):
    def test_new_business_sees_nothing_of_the_existing_one(self):
        original = CompanyProfile.objects.create(name='Original')
        admin = User.objects.create_user(username='orig', email='orig@example.com', password='x', role='ADMIN')
        from Core.tenancy import business_context
        with business_context(original.pk):
            category = Category.objects.create(name='Drinks', created_by=admin, updated_by=admin)
            product = Product.objects.create(name='Cola', category=category, cost_price=Decimal('1'),
                                             selling_price=Decimal('2'), created_by=admin, updated_by=admin)
        body = self.complete(self.start()).json()
        owner_client = APIClient()
        owner_client.credentials(HTTP_AUTHORIZATION=f"Token {body['token']}")
        products = owner_client.get('/api/inventory/products/').json()
        rows = products['results'] if isinstance(products, dict) else products
        self.assertNotIn(product.pk, {r['id'] for r in rows})
        self.assertEqual(owner_client.get(f'/api/inventory/products/{product.pk}/').status_code, 404)
        # The same category name is free in the new business.
        created = owner_client.post('/api/inventory/categories/', {'name': 'Drinks'}, format='json')
        self.assertEqual(created.status_code, 201, created.content[:300])


@override_settings(REGISTRATION_ENABLED=True, LICENSE_ENFORCEMENT_ENABLED=False)
class SettingsAndPaymentTests(Base):
    def owner_client(self, email):
        body = self.complete(self.start(), payload(email=email, name=email)).json()
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {body['token']}")
        return client, body

    def test_business_settings_per_business(self):
        a, _ = self.owner_client('a@example.com')
        b, _ = self.owner_client('b@example.com')
        self.assertEqual(a.patch('/api/core/business-settings/', {'currency_code': 'zwg'},
                                 format='json').json()['currency_code'], 'ZWG')
        self.assertEqual(b.get('/api/core/business-settings/').json()['currency_code'], 'USD')
        self.assertEqual(a.patch('/api/core/business-settings/', {'currency_code': 'X'},
                                 format='json').status_code, 400)

    def test_cashier_cannot_change_settings(self):
        a, body = self.owner_client('c@example.com')
        business = CompanyProfile.objects.get(public_id=body['business']['public_id'])
        cashier = User.objects.create_user(username='cash', email='cash@example.com', password='x', role='CASHIER')
        BusinessMembership.objects.update_or_create(user=cashier, business=business, defaults={'role': 'CASHIER'})
        from rest_framework.authtoken.models import Token
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Token {Token.objects.create(user=cashier).key}')
        self.assertEqual(client.get('/api/core/business-settings/').status_code, 200)
        self.assertEqual(client.patch('/api/core/business-settings/', {'currency_code': 'EUR'},
                                      format='json').status_code, 403)

    def test_only_owner_or_admin_changes_the_currency(self):
        owner, body = self.owner_client('m@example.com')
        business = CompanyProfile.objects.get(public_id=body['business']['public_id'])
        manager = User.objects.create_user(username='mgr', email='mgr@example.com', password='x', role='MANAGER')
        BusinessMembership.objects.update_or_create(user=manager, business=business, defaults={'role': 'MANAGER'})
        from rest_framework.authtoken.models import Token
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Token {Token.objects.create(user=manager).key}')
        refused = client.patch('/api/core/business-settings/', {'currency_code': 'ZWG'}, format='json')
        self.assertEqual(refused.status_code, 403)
        # Sending the current value unchanged is not a change.
        self.assertEqual(client.patch('/api/core/business-settings/', {'currency_code': 'USD'},
                                      format='json').status_code, 200)
        # The manager still manages payment methods.
        self.assertEqual(client.post('/api/core/payment-methods/', {'name': 'EcoCash'},
                                     format='json').status_code, 201)
        self.assertEqual(owner.patch('/api/core/business-settings/', {'currency_code': 'ZWG'},
                                     format='json').json()['currency_code'], 'ZWG')

    def test_payment_methods_per_business_and_delete_deactivates(self):
        a, _ = self.owner_client('d@example.com')
        b, _ = self.owner_client('e@example.com')
        listed = a.get('/api/core/payment-methods/').json()
        rows = listed['results'] if isinstance(listed, dict) else listed
        self.assertEqual(len(rows), 3)
        b_rows = b.get('/api/core/payment-methods/').json()
        b_rows = b_rows['results'] if isinstance(b_rows, dict) else b_rows
        self.assertFalse({r['id'] for r in rows} & {r['id'] for r in b_rows})
        self.assertEqual(a.get(f"/api/core/payment-methods/{b_rows[0]['id']}/").status_code, 404)
        self.assertEqual(a.post('/api/core/payment-methods/', {'name': 'cash'}, format='json').status_code, 400)
        target = rows[0]['id']
        self.assertEqual(a.delete(f'/api/core/payment-methods/{target}/').status_code, 204)
        self.assertFalse(PaymentMethod.unscoped.get(pk=target).is_active)


@override_settings(REGISTRATION_ENABLED=True, LICENSE_ENFORCEMENT_ENABLED=False)
class ThrottleTests(Base):
    def test_anonymous_callers_are_rate_limited(self):
        codes = [self.client.post('/api/registration/sessions/', {'setup_id': str(uuid.uuid4())},
                                  format='json').status_code for _ in range(12)]
        self.assertIn(429, codes)
        self.assertLessEqual(codes.count(201), 10)


@override_settings(REGISTRATION_ENABLED=True, LICENSE_ENFORCEMENT_ENABLED=False)
class AppContractTests(Base):
    """
    The exact bodies the Phase 4 app sends (frontend utils/setupWizard.ts:
    progressData and completePayload; see __tests__/setup/setupWizard.test.ts).
    """

    APP_PROGRESS = {
        'business': {'name': '  New Shop ', 'phone': '0771000000', 'city': 'Harare'},
        'region': {'country': 'zw', 'timezone': 'Africa/Harare', 'currency': 'usd'},
        'branch': {'name': 'Town', 'code': 'twn'},
        'owner': {'firstName': 'Ann', 'lastName': 'Owner', 'email': ' Owner@NewShop.example '},
        'paymentMethods': ['Cash', 'Card', 'Mobile money'],
    }
    APP_COMPLETE = {
        'business': {'name': 'New Shop', 'phone': '0771000000', 'city': 'Harare', 'country': 'ZW',
                     'timezone': 'Africa/Harare', 'currency_code': 'USD'},
        'branch': {'name': 'Town', 'code': 'TWN'},
        'owner': {'first_name': 'Ann', 'last_name': 'Owner', 'email': 'owner@newshop.example',
                  'password': 'Str0ng-Passphrase!42'},
        'payment_methods': ['Cash', 'Card', 'Mobile money'],
    }

    def test_app_progress_and_complete_bodies_are_accepted(self):
        setup_id = self.start()
        saved = self.client.patch(f'/api/registration/sessions/{setup_id}/',
                                  {'step': 'owner', 'data': self.APP_PROGRESS}, format='json')
        self.assertEqual(saved.status_code, 200, saved.content[:300])
        resumed = self.client.get(f'/api/registration/sessions/{setup_id}/').json()
        self.assertEqual((resumed['step'], resumed['data']), ('owner', self.APP_PROGRESS))
        first = self.complete(setup_id, self.APP_COMPLETE)
        self.assertEqual(first.status_code, 201, first.content[:300])
        # The app's retry after a dropped connection: same body -> same business.
        again = self.complete(setup_id, self.APP_COMPLETE)
        self.assertEqual((again.status_code, again.json()['business']['public_id']),
                         (200, first.json()['business']['public_id']))
        body = first.json()
        for key in ('token', 'business', 'owner', 'licence'):
            self.assertIn(key, body)
        self.assertEqual(body['licence']['status'], 'PENDING_VERIFICATION')
