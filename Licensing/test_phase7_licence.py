"""
Phase 7: the Android licence (D9, D21, P7-1..P7-3).

StateTests          ACTIVE / EXPIRING / GRACE / EXPIRED / SUSPENDED / NONE, lifetime
StatementTests      the signed statement verifies with the public key; sync answers carry it
EnforcementTests    off by default; when on: online and sync blocks, earlier sales accepted
DeviceLimitTests    POS limit at activation; replacing and monitor phones do not count
RenewalRequestTests owner only, one open at a time, audited
"""
import base64
import json
import uuid
from datetime import timedelta

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from django.conf import settings
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from Licensing import android
from Licensing.models import License, LicenseRenewalAudit, LicenseRenewalRequest
from Sync.models import Device
from Sync.test_phase5_devices import Base, legacy_client, make_member


def make_licence(business, plan='starter', days=100, duration='yearly', **extra):
    return License.unscoped.create(
        business=business, license_key=f'TEST-{uuid.uuid4().hex}', plan=plan, subscription_duration=duration,
        expires_at=None if duration == 'lifetime' else timezone.now() + timedelta(days=days), **extra)


def verify(signed):
    with open(settings.LICENSE_PUBLIC_KEY_PATH, 'rb') as f:
        key = serialization.load_pem_public_key(f.read())
    key.verify(base64.b64decode(signed['signature']), signed['statement'].encode('ascii'),
               padding.PKCS1v15(), hashes.SHA256())
    return json.loads(signed['statement'])


class StateTests(Base):
    def state(self, **kw):
        return android.licence_state(self.business.pk, **kw).state

    def test_states_over_time(self):
        self.assertEqual(self.state(), 'NONE')
        lic = make_licence(self.business, days=30)
        now = timezone.now()
        self.assertEqual(self.state(now=now), 'ACTIVE')
        self.assertEqual(self.state(now=lic.expires_at - timedelta(days=3)), 'EXPIRING')
        self.assertEqual(self.state(now=lic.expires_at + timedelta(days=3)), 'GRACE')
        self.assertEqual(self.state(now=lic.expires_at + timedelta(days=7)), 'GRACE')
        late = android.licence_state(self.business.pk, now=lic.expires_at + timedelta(days=8))
        self.assertEqual(late.state, 'EXPIRED')
        self.assertEqual(late.blocked_since, lic.expires_at + timedelta(days=7))

    def test_lifetime_and_suspension(self):
        lic = make_licence(self.business, plan='enterprise', duration='lifetime')
        self.assertEqual(self.state(now=timezone.now() + timedelta(days=5000)), 'ACTIVE')
        lic.suspended_at = timezone.now()
        lic.save()
        self.assertEqual(self.state(), 'SUSPENDED')

    def test_latest_active_licence_counts_and_pos_used(self):
        make_licence(self.business, days=-60)  # old, expired
        make_licence(self.business, days=200)  # renewed
        self.new_device('till')
        state = android.licence_state(self.business.pk)
        self.assertEqual((state.state, state.pos_used, state.pos_limit), ('ACTIVE', 1, 1))


class StatementTests(Base):
    def test_statement_is_signed_and_names_the_business(self):
        make_licence(self.business)
        body = verify(android.signed_statement(self.business))
        self.assertEqual(body['business_public_id'], str(self.business.public_id))
        self.assertEqual((body['v'], body['state'], body['plan']), (1, 'ACTIVE', 'starter'))
        self.assertFalse(body['blocks_new_transactions'])  # enforcement off

    def test_a_changed_statement_fails_verification(self):
        signed = android.signed_statement(self.business)
        signed['statement'] = signed['statement'].replace('NONE', 'ACTIVE')
        with self.assertRaises(Exception):
            verify(signed)

    def test_sync_status_and_licence_endpoint_carry_it(self):
        make_licence(self.business)
        till = self.new_device('till')
        status = APIClient().get('/api/sync/v2/status/', **self.device_headers(till)).json()
        self.assertEqual(verify(status['licence'])['state'], 'ACTIVE')
        mine = self.owner_api.get('/api/licensing/business/')
        self.assertEqual(mine.status_code, 200, mine.content[:300])
        self.assertEqual(mine.json()['state'], 'ACTIVE')
        self.assertEqual(verify(mine.json()['signed'])['plan'], 'starter')


class EnforcementTests(Base):
    def expire(self):
        lic = make_licence(self.business, days=-30)  # grace ended 23 days ago
        return android.licence_state(self.business.pk).blocked_since, lic

    def test_off_by_default_nothing_is_blocked(self):
        self.expire()
        self.assertFalse(android.licence_state(self.business.pk).blocks_new_transactions)
        android.assert_can_transact(self.business.pk)  # no exception
        response = self.owner_api.post('/api/sales/sales/', {}, format='json')
        self.assertNotEqual(response.json().get('code') if isinstance(response.json(), dict) else None,
                            'licence_blocked')

    @override_settings(ANDROID_LICENCE_ENFORCEMENT=True)
    def test_online_new_sale_blocked_after_grace_but_reading_works(self):
        self.expire()
        response = self.owner_api.post('/api/sales/sales/', {}, format='json')
        self.assertEqual((response.status_code, response.json().get('code')), (403, 'licence_blocked'))
        self.assertEqual(self.owner_api.get('/api/sales/sales/').status_code, 200)
        purchase = self.owner_api.post('/api/inventory/purchases/', {}, format='json')
        self.assertEqual(purchase.json().get('code'), 'licence_blocked')
        # Customers are not transactions.
        customer = self.owner_api.post('/api/sales/customers/', {}, format='json')
        self.assertNotEqual(customer.json().get('code'), 'licence_blocked')

    @override_settings(ANDROID_LICENCE_ENFORCEMENT=True)
    def test_grace_period_allows_new_sales(self):
        make_licence(self.business, days=-3)
        response = self.owner_api.post('/api/sales/sales/', {}, format='json')
        self.assertNotEqual(response.json().get('code') if isinstance(response.json(), dict) else None,
                            'licence_blocked')

    @override_settings(ANDROID_LICENCE_ENFORCEMENT=True)
    def test_suspension_blocks_at_once(self):
        make_licence(self.business, suspended_at=timezone.now(), suspended_reason='test')
        response = self.owner_api.post('/api/sales/sales/', {}, format='json')
        self.assertEqual(response.json().get('code'), 'licence_blocked')

    @override_settings(ANDROID_LICENCE_ENFORCEMENT=True)
    def test_sync_upload_keeps_later_sales_for_retry_and_accepts_earlier_ones(self):
        from Sync.v2_ingest import process_operation
        blocked_since, _ = self.expire()
        till = self.new_device_unchecked()
        device = Device.unscoped.get(pk=till['device_id'])

        def op(when):
            return {'op_id': str(uuid.uuid4()), 'type': 'sale.create', 'schema_version': 1,
                    'payload': {'sale': {'occurred_at': when.isoformat()}}}

        late = process_operation(device, op(blocked_since + timedelta(hours=1)))
        self.assertEqual((late['status'], late['code']), ('RETRY', 'licence_blocked'))
        early = process_operation(device, op(blocked_since - timedelta(hours=1)))
        self.assertNotEqual(early.get('code'), 'licence_blocked')  # judged on its content, not the licence

    def new_device_unchecked(self):
        # The device joins before enforcement matters for this test.
        with override_settings(ANDROID_LICENCE_ENFORCEMENT=False):
            return self.new_device('till')


@override_settings(ANDROID_LICENCE_ENFORCEMENT=True)
class DeviceLimitTests(Base):
    def test_starter_allows_one_till_then_refuses(self):
        make_licence(self.business, plan='starter')
        self.new_device('till-main')
        second = self.activate(self.new_code(branch_id=self.east.pk), 'till-east')
        self.assertEqual((second.status_code, second.json()['code']), (403, 'licence_device_limit'))

    def test_replacing_a_till_and_monitor_phones_do_not_count(self):
        make_licence(self.business, plan='starter')
        self.new_device('till-old')
        replaced = self.activate(self.new_code(replace_existing=True), 'till-new')
        self.assertEqual(replaced.status_code, 201, replaced.content[:300])
        monitor = self.activate(self.new_code(kind='MONITOR'), 'owner-phone')
        self.assertEqual(monitor.status_code, 201, monitor.content[:300])

    def test_trial_allows_two_tills(self):
        make_licence(self.business, plan='free_trial', duration='trial', days=30)
        self.new_device('till-main')
        self.assertEqual(self.activate(self.new_code(branch_id=self.east.pk), 'till-east').status_code, 201)

    def test_no_licence_refuses_new_tills_when_enforced(self):
        response = self.activate(self.new_code(), 'till')
        self.assertEqual((response.status_code, response.json()['code']), (403, 'licence_blocked'))


class RenewalRequestTests(Base):
    def test_owner_requests_once_and_it_is_audited(self):
        lic = make_licence(self.business)
        first = self.owner_api.post('/api/licensing/business/renewal-request/',
                                    {'plan': 'business', 'note': 'Two more shops'}, format='json')
        self.assertEqual(first.status_code, 201, first.content[:300])
        again = self.owner_api.post('/api/licensing/business/renewal-request/', {}, format='json')
        self.assertEqual((again.status_code, again.json()['code']), (409, 'request_open'))
        self.assertEqual(LicenseRenewalRequest.unscoped.filter(business=self.business).count(), 1)
        self.assertTrue(LicenseRenewalAudit.objects.filter(
            license=lic, action=LicenseRenewalAudit.ACTION_RENEWAL_REQUESTED).exists())
        mine = self.owner_api.get('/api/licensing/business/').json()
        self.assertEqual(mine['renewal_request']['requested_plan'], 'business')

    def test_manager_cannot_request(self):
        response = legacy_client(self.manager).post('/api/licensing/business/renewal-request/', {}, format='json')
        self.assertEqual(response.status_code, 403)

    def test_requests_are_per_business(self):
        from Core.models import CompanyProfile
        other = CompanyProfile.objects.create(name='Other')
        other_owner = make_member(other, 'OWNER')
        self.owner_api.post('/api/licensing/business/renewal-request/', {}, format='json')
        theirs = legacy_client(other_owner).get('/api/licensing/business/').json()
        self.assertIsNone(theirs['renewal_request'])
        self.assertEqual(theirs['state'], 'NONE')


class MonitorPhoneTests(Base):
    """D20: an owner's monitoring phone reads reports and never records transactions."""

    def test_monitor_session_reads_reports_but_cannot_sell(self):
        monitor = self.new_device('owner-phone', kind='MONITOR')
        session = self.sign_in(monitor, self.owner)
        api = self.session_client(session['token'])
        self.assertEqual(api.get('/api/sales/sales/report/').status_code, 200)
        sale = api.post('/api/sales/sales/', {}, format='json')
        self.assertEqual((sale.status_code, sale.json().get('code')), (403, 'monitor_device'))
        adjustment = api.post('/api/inventory/adjustments/', {}, format='json')
        self.assertEqual(adjustment.json().get('code'), 'monitor_device')

    def test_till_session_is_not_affected(self):
        till = self.new_device('till')
        session = self.sign_in(till, self.owner)
        sale = self.session_client(session['token']).post('/api/sales/sales/', {}, format='json')
        self.assertNotEqual(sale.json().get('code') if isinstance(sale.json(), dict) else None, 'monitor_device')
