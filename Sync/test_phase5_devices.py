"""Phase 5 (server side): activation codes, device kinds, device-bound sessions (D4/D5, D20).

ActivationTests        a new phone joins with a one-time code; replacing a till; who may create codes
MonitorDeviceTests     monitoring phones never sync and do not count as the branch's till
DeviceSessionTests     sign-in per device; several sessions; business fixed by the session
RevocationTests        sign-out, retire device, deactivate user or membership, password change, expiry
CodeIsolationTests     codes, devices and sessions are per business
"""
import hashlib
import itertools
from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from Accounts.models import DeviceSession, User, UserSecurity
from Accounts.device_sessions import hash_session_key
from Core.models import Branch, BusinessMembership, CompanyProfile
from Core.tenancy import business_context
from Sync.models import Device, DeviceActivationCode

PASSWORD = 'Password#123'
_n = itertools.count(1)


def fingerprint(tag):
    return hashlib.sha256(f'install-{tag}'.encode()).hexdigest()


def make_member(business, role, branch=None, all_branches=None):
    i = next(_n)
    user = User.objects.create_user(
        username=f'p5-{i}', email=f'p5-{i}@example.com', password=PASSWORD,
        first_name='P5', last_name=str(i), role='ADMIN' if role == 'OWNER' else role, branch=branch,
    )
    BusinessMembership.objects.update_or_create(
        user=user, business=business,
        defaults={'role': role, 'all_branches': role in ('OWNER', 'ADMIN') if all_branches is None else all_branches},
    )
    return user


def legacy_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Token {Token.objects.get_or_create(user=user)[0].key}')
    return client


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class Base(TestCase):
    def setUp(self):
        cache.clear()  # throttle counters
        self.business = CompanyProfile.objects.create(name='Shop A')
        self.owner = make_member(self.business, 'OWNER')
        with business_context(self.business.pk):
            self.main = Branch.objects.create(name='Main', code='MAIN', created_by=self.owner, updated_by=self.owner)
            self.east = Branch.objects.create(name='East', code='EAST', created_by=self.owner, updated_by=self.owner)
        User.objects.filter(pk=self.owner.pk).update(branch=self.main)
        self.owner.refresh_from_db()
        self.manager = make_member(self.business, 'MANAGER', branch=self.main, all_branches=False)
        self.cashier = make_member(self.business, 'CASHIER', branch=self.main, all_branches=False)
        self.east_cashier = make_member(self.business, 'CASHIER', branch=self.east, all_branches=False)
        self.owner_api = legacy_client(self.owner)

    # --- helpers -----------------------------------------------------------
    def new_code(self, api=None, **body):
        body.setdefault('branch_id', self.main.pk)
        response = (api or self.owner_api).post('/api/devices/activation-codes/', body, format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        return response.json()['code']

    def activate(self, code, tag='phone-1'):
        return APIClient().post('/api/devices/activate/', {
            'code': code, 'install_fingerprint_hash': fingerprint(tag), 'app_version': '2.0.0', 'schema_version': 1,
        }, format='json')

    def new_device(self, tag='phone-1', **code_body):
        response = self.activate(self.new_code(**code_body), tag)
        self.assertEqual(response.status_code, 201, response.content[:300])
        return response.json()

    def device_headers(self, device):
        return {'HTTP_X_DEVICE_ID': str(device['device_id']), 'HTTP_X_DEVICE_TOKEN': device['device_token']}

    def sign_in(self, device, user, expect=201):
        response = APIClient().post('/api/accounts/device-login/', {'email': user.email, 'password': PASSWORD},
                                    format='json', **self.device_headers(device))
        self.assertEqual(response.status_code, expect, response.content[:300])
        return response.json()

    def sign_in_approved(self, device, user, approver_key):
        """A staff sign-in that the person's other phone (signed in with ``approver_key``) allows."""
        asked = APIClient().post('/api/accounts/device-login/', {'email': user.email, 'password': PASSWORD},
                                 format='json', **self.device_headers(device))
        self.assertEqual((asked.status_code, asked.json()['code']), (409, 'approval_needed'), asked.content[:300])
        approver = self.session_client(approver_key)
        waiting = approver.get('/api/accounts/session-check/').json()['waiting_sign_in']
        answer = approver.post(f"/api/accounts/sign-in-requests/{waiting['id']}/answer/", {'allow': True},
                               format='json')
        self.assertEqual(answer.status_code, 200, answer.content[:300])
        done = self.complete(device, asked.json()['request_key'])
        self.assertEqual(done.status_code, 201, done.content[:300])
        return done.json()

    def complete(self, device, request_key):
        return APIClient().post('/api/accounts/device-login/complete/', {'request_key': request_key},
                                format='json', **self.device_headers(device))

    def session_client(self, key):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Token {key}')
        return client


class ActivationTests(Base):
    def test_new_phone_joins_with_a_code(self):
        code = self.new_code()
        self.assertRegex(code, r'^[2-9A-HJKMNP-Z]{4}-[2-9A-HJKMNP-Z]{4}$')
        response = self.activate(code)
        self.assertEqual(response.status_code, 201, response.content[:300])
        body = response.json()
        self.assertEqual((body['kind'], body['branch']['id'], body['business']['public_id']),
                         ('POS', self.main.pk, str(self.business.public_id)))
        device = Device.unscoped.get(pk=body['device_id'])
        self.assertEqual((device.status, device.business_id, device.registered_by_id),
                         ('ACTIVE', self.business.pk, self.owner.pk))
        self.assertNotEqual(device.token_hash, body['device_token'])
        # The credential works for sync, and the code cannot be used twice.
        status = APIClient().get('/api/sync/v2/status/', **self.device_headers(body))
        self.assertEqual(status.status_code, 200, status.content[:300])
        self.assertEqual(self.activate(code, 'phone-2').json()['code'], 'code_invalid')

    def test_code_is_stored_only_as_a_keyed_hash(self):
        code = self.new_code().replace('-', '')
        row = DeviceActivationCode.unscoped.get()
        self.assertNotIn(code, row.code_hash)
        self.assertNotEqual(row.code_hash, hashlib.sha256(code.encode()).hexdigest())
        self.assertEqual(row.hint, code[-2:])

    def test_lowercase_and_spaces_are_accepted(self):
        code = self.new_code()
        self.assertEqual(self.activate(code.lower().replace('-', ' ')).status_code, 201)

    def test_second_till_is_refused_without_a_replace_code(self):
        self.new_device('phone-1')
        code = self.new_code()
        response = self.activate(code, 'phone-2')
        self.assertEqual((response.status_code, response.json()['code']), (409, 'device_already_registered'))
        # Refusal does not use up the code.
        self.assertTrue(DeviceActivationCode.unscoped.get(hint=code[-2:]).is_usable)

    def test_replace_code_retires_the_old_till_and_its_sessions(self):
        old = self.new_device('phone-1')
        key = self.sign_in(old, self.cashier)['token']
        new = self.new_device('phone-2', replace_existing=True)
        self.assertEqual(Device.unscoped.get(pk=old['device_id']).status, 'REPLACED')
        self.assertEqual(Device.unscoped.get(pk=new['device_id']).status, 'ACTIVE')
        self.assertEqual(self.session_client(key).get('/api/accounts/profile/').status_code, 401)

    def test_same_installation_activating_again_gets_a_new_credential(self):
        first = self.new_device('phone-1')
        again = self.new_device('phone-1')
        self.assertEqual(first['device_id'], again['device_id'])
        self.assertNotEqual(first['device_token'], again['device_token'])
        self.assertEqual(APIClient().get('/api/sync/v2/status/', **self.device_headers(first)).status_code, 401)

    def test_expired_and_cancelled_codes(self):
        code = self.new_code()
        DeviceActivationCode.unscoped.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.activate(code).status_code, 400)
        code = self.new_code()
        row = DeviceActivationCode.unscoped.get(hint=code[-2:], expires_at__gt=timezone.now())
        self.assertEqual(self.owner_api.delete(f'/api/devices/activation-codes/{row.pk}/').status_code, 204)
        self.assertEqual(self.activate(code).status_code, 400)
        self.assertEqual(self.activate('ZZZZ-ZZZZ').status_code, 400)

    def test_who_may_create_codes(self):
        manager_api = legacy_client(self.manager)
        self.new_code(manager_api)  # own branch
        self.assertEqual(manager_api.post('/api/devices/activation-codes/', {'branch_id': self.east.pk},
                                          format='json').status_code, 403)
        self.assertEqual(manager_api.post('/api/devices/activation-codes/', {'replace_existing': True},
                                          format='json').status_code, 403)
        self.assertEqual(legacy_client(self.cashier).post('/api/devices/activation-codes/', {},
                                                          format='json').status_code, 403)
        self.new_code(branch_id=self.east.pk)  # the owner: any branch
        listed = manager_api.get('/api/devices/activation-codes/').json()['results']
        self.assertEqual({r['branch']['id'] for r in listed}, {self.main.pk})
        self.assertNotIn('code', listed[0])  # never shown again

    def test_all_branches_manager_is_still_a_manager(self):
        wide = make_member(self.business, 'MANAGER', branch=self.main, all_branches=True)
        api = legacy_client(wide)
        self.assertEqual(api.post('/api/devices/activation-codes/', {'replace_existing': True},
                                  format='json').status_code, 403)
        self.assertEqual(api.post('/api/devices/activation-codes/', {'branch_id': self.east.pk},
                                  format='json').status_code, 403)
        till = self.new_device('till')
        self.assertEqual(api.post(f"/api/devices/{till['device_id']}/revoke/").status_code, 403)
        key = self.sign_in(till, self.cashier)['token']
        session = DeviceSession.unscoped.get(user=self.cashier)
        self.assertEqual(api.post(f'/api/accounts/sessions/{session.pk}/revoke/').status_code, 404)
        self.assertEqual(self.session_client(key).get('/api/accounts/profile/').status_code, 200)

    def test_activation_is_rate_limited(self):
        codes = [self.activate('AAAA-AAAA', f'x{i}').status_code for i in range(62)]
        self.assertIn(429, codes)
        self.assertNotIn(429, codes[:60])  # 60 per hour per address


class MonitorDeviceTests(Base):
    def test_monitor_phone_never_syncs_and_does_not_take_the_till_slot(self):
        monitor = self.new_device('owner-phone', kind='MONITOR')
        self.assertEqual(monitor['kind'], 'MONITOR')
        till = self.new_device('till')  # the branch's POS slot is still free
        self.assertEqual(till['kind'], 'POS')
        for path in ('/api/sync/v2/status/', '/api/sync/v2/changes/'):
            response = APIClient().get(path, **self.device_headers(monitor))
            self.assertEqual((response.status_code, response.json().get('code')), (403, 'monitor_device'))
        # The owner signs in on it and reads online.
        key = self.sign_in(monitor, self.owner)['token']
        self.assertEqual(self.session_client(key).get('/api/core/company-profile/').status_code, 200)

    def test_cashier_cannot_use_a_monitor_phone(self):
        monitor = self.new_device('owner-phone', kind='MONITOR')
        self.assertEqual(self.sign_in(monitor, self.cashier, expect=403)['code'], 'monitor_not_allowed')

    def test_reinstalled_monitor_replaces_its_old_registration(self):
        first = self.new_device('owner-phone', kind='MONITOR')
        second = self.new_device('owner-phone', kind='MONITOR')
        self.assertEqual(Device.unscoped.get(pk=first['device_id']).status, 'REPLACED')
        self.assertEqual(Device.unscoped.get(pk=second['device_id']).status, 'ACTIVE')


class DeviceSessionTests(Base):
    def setUp(self):
        super().setUp()
        self.till = self.new_device('till')

    def test_sign_in_returns_a_device_session(self):
        body = self.sign_in(self.till, self.cashier)
        self.assertTrue(body['token'].startswith('wds_'))
        self.assertEqual((body['device']['id'], body['business']['public_id']),
                         (self.till['device_id'], str(self.business.public_id)))
        session = DeviceSession.unscoped.get(pk=body['session_id'])
        self.assertNotEqual(session.key_hash, body['token'])
        self.assertEqual((session.user_id, session.device_id, session.business_id),
                         (self.cashier.pk, self.till['device_id'], self.business.pk))
        profile = self.session_client(body['token']).get('/api/accounts/profile/')
        self.assertEqual((profile.status_code, profile.json()['id']), (200, self.cashier.pk))

    def test_two_cashiers_share_a_till_and_sign_out_separately(self):
        first = self.sign_in(self.till, self.cashier)['token']
        manager = self.sign_in(self.till, self.manager)['token']
        self.assertEqual(self.session_client(first).post('/api/accounts/logout/').status_code, 200)
        self.assertEqual(self.session_client(first).get('/api/accounts/profile/').status_code, 401)
        self.assertEqual(self.session_client(manager).get('/api/accounts/profile/').status_code, 200)

    def test_staff_second_phone_waits_for_the_first_phone_to_allow_it(self):
        # Staff: one phone at a time; the phone they are on must allow a new one (10 Dec).
        a = self.sign_in(self.till, self.manager)['token']
        monitor = self.new_device('owner-phone', kind='MONITOR')
        asked = APIClient().post('/api/accounts/device-login/', {'email': self.manager.email, 'password': PASSWORD},
                                 format='json', **self.device_headers(monitor))
        body = asked.json()
        self.assertEqual((asked.status_code, body['code']), (409, 'approval_needed'))
        self.assertNotIn('token', body)  # nothing is signed in yet
        self.assertEqual(body['other_device']['code'], self.till['device_code'])
        self.assertEqual(self.complete(monitor, body['request_key']).status_code, 202)  # still waiting

        # The first phone still works and sees the request.
        first = self.session_client(a)
        check = first.get('/api/accounts/session-check/')
        self.assertEqual(check.status_code, 200)
        waiting = check.json()['waiting_sign_in']
        self.assertEqual(waiting['device']['code'], monitor['device_code'])
        self.assertEqual(first.post(f"/api/accounts/sign-in-requests/{waiting['id']}/answer/", {'allow': True},
                                    format='json').status_code, 200)

        done = self.complete(monitor, body['request_key'])
        self.assertEqual(done.status_code, 201, done.content[:300])
        b = done.json()['token']
        old = first.get('/api/accounts/session-check/')
        self.assertEqual((old.status_code, old.json()['code']), (401, 'signed_in_elsewhere'))
        self.assertEqual(old.json()['elsewhere']['device_code'], monitor['device_code'])
        self.assertEqual(old.json()['elsewhere']['kind'], 'MONITOR')
        self.assertEqual(self.session_client(b).get('/api/accounts/session-check/').json()['waiting_sign_in'], None)
        # The request works once.
        self.assertEqual(self.complete(monitor, body['request_key']).status_code, 410)

    def test_refused_sign_in(self):
        a = self.sign_in(self.till, self.manager)['token']
        monitor = self.new_device('owner-phone', kind='MONITOR')
        asked = APIClient().post('/api/accounts/device-login/', {'email': self.manager.email, 'password': PASSWORD},
                                 format='json', **self.device_headers(monitor)).json()
        first = self.session_client(a)
        waiting = first.get('/api/accounts/session-check/').json()['waiting_sign_in']
        first.post(f"/api/accounts/sign-in-requests/{waiting['id']}/answer/", {'allow': False}, format='json')
        refused = self.complete(monitor, asked['request_key'])
        self.assertEqual((refused.status_code, refused.json()['code']), (403, 'sign_in_denied'))
        self.assertEqual(first.get('/api/accounts/profile/').status_code, 200)

    def test_no_answer_expires_and_the_owner_can_end_the_old_sign_in(self):
        from Accounts.models import SignInRequest
        a = self.sign_in(self.till, self.manager)['token']
        monitor = self.new_device('owner-phone', kind='MONITOR')
        asked = APIClient().post('/api/accounts/device-login/', {'email': self.manager.email, 'password': PASSWORD},
                                 format='json', **self.device_headers(monitor)).json()
        SignInRequest.unscoped.update(expires_at=timezone.now() - timedelta(seconds=1))
        expired = self.complete(monitor, asked['request_key'])
        self.assertEqual((expired.status_code, expired.json()['code']), (410, 'approval_expired'))
        self.assertIsNone(self.session_client(a).get('/api/accounts/session-check/').json()['waiting_sign_in'])
        # Owner override: People -> Devices -> sign out the old session; then a normal sign-in.
        old = DeviceSession.unscoped.get(key_hash=hash_session_key(a))
        self.assertEqual(self.owner_api.post(f'/api/accounts/sessions/{old.pk}/revoke/').status_code, 200)
        self.sign_in(monitor, self.manager)

    def test_only_the_same_person_on_another_phone_can_answer(self):
        a = self.sign_in(self.till, self.manager)['token']
        cashier = self.sign_in(self.till, self.cashier)['token']
        monitor = self.new_device('owner-phone', kind='MONITOR')
        APIClient().post('/api/accounts/device-login/', {'email': self.manager.email, 'password': PASSWORD},
                         format='json', **self.device_headers(monitor))
        rid = self.session_client(a).get('/api/accounts/session-check/').json()['waiting_sign_in']['id']
        self.assertIsNone(self.session_client(cashier).get('/api/accounts/session-check/').json()['waiting_sign_in'])
        other = self.session_client(cashier).post(f'/api/accounts/sign-in-requests/{rid}/answer/',
                                                   {'allow': True}, format='json')
        self.assertEqual(other.status_code, 404)
        stranger = APIClient().post('/api/accounts/device-login/complete/', {'request_key': 'wsr_guess'},
                                    format='json', **self.device_headers(monitor))
        self.assertEqual(stranger.status_code, 410)

    def test_wrong_password_never_asks_the_other_phone(self):
        a = self.sign_in(self.till, self.manager)['token']
        monitor = self.new_device('owner-phone', kind='MONITOR')
        wrong = APIClient().post('/api/accounts/device-login/', {'email': self.manager.email, 'password': 'nope'},
                                 format='json', **self.device_headers(monitor))
        self.assertEqual(wrong.status_code, 401)
        self.assertIsNone(self.session_client(a).get('/api/accounts/session-check/').json()['waiting_sign_in'])

    def test_cashier_signing_in_again_on_the_same_till_ends_the_older_session(self):
        first = self.sign_in(self.till, self.cashier)['token']
        second = self.sign_in(self.till, self.cashier)['token']
        self.assertEqual(self.session_client(first).get('/api/accounts/profile/').status_code, 401)
        self.assertEqual(self.session_client(second).get('/api/accounts/profile/').status_code, 200)

    def test_only_the_owner_stays_signed_in_on_several_phones(self):
        monitor = self.new_device('owner-phone', kind='MONITOR')
        a = self.sign_in(self.till, self.owner)['token']
        b = self.sign_in(monitor, self.owner)['token']
        for key in (a, b):
            self.assertEqual(self.session_client(key).get('/api/accounts/profile/').status_code, 200)
        classic = APIClient().post('/api/accounts/login/', {'email': self.owner.email, 'password': PASSWORD},
                                   format='json')
        self.assertEqual(classic.status_code, 200)
        listed = self.session_client(a).get('/api/accounts/sessions/').json()['results']
        self.assertEqual(len(listed), 2)
        self.assertEqual([r['current'] for r in listed if r['device']['id'] == self.till['device_id']], [True])

    def test_an_admin_is_on_one_phone_at_a_time(self):
        admin = make_member(self.business, 'ADMIN')
        monitor = self.new_device('owner-phone', kind='MONITOR')
        first = self.sign_in(self.till, admin)['token']
        second = self.sign_in_approved(monitor, admin, first)['token']
        self.assertEqual(self.session_client(first).get('/api/accounts/profile/').status_code, 401)
        self.assertEqual(self.session_client(second).get('/api/accounts/profile/').status_code, 200)

    def test_another_persons_sign_in_does_not_end_mine(self):
        cashier = self.sign_in(self.till, self.cashier)['token']
        monitor = self.new_device('owner-phone', kind='MONITOR')
        self.sign_in(monitor, self.manager)
        self.sign_in(self.till, self.owner)
        self.assertEqual(self.session_client(cashier).get('/api/accounts/profile/').status_code, 200)

    def test_refusals_at_sign_in(self):
        self.assertEqual(self.sign_in(self.till, self.east_cashier, expect=403)['code'], 'branch_mismatch')
        other = CompanyProfile.objects.create(name='Shop B')
        outsider = make_member(other, 'OWNER')
        self.assertEqual(self.sign_in(self.till, outsider, expect=403)['code'], 'device_business_mismatch')
        platform = User.objects.create_user(username='plat', email='plat@example.com', password=PASSWORD,
                                            is_platform_admin=True)
        self.sign_in(self.till, platform, expect=403)
        wrong = APIClient().post('/api/accounts/device-login/', {'email': self.cashier.email, 'password': 'nope'},
                                 format='json', **self.device_headers(self.till))
        self.assertEqual(wrong.status_code, 401)
        no_device = APIClient().post('/api/accounts/device-login/',
                                     {'email': self.cashier.email, 'password': PASSWORD}, format='json')
        self.assertIn(no_device.status_code, (401, 403))  # refused without device credentials

    def test_two_factor_still_required(self):
        UserSecurity.objects.create(user=self.manager, two_factor_enabled=True)
        body = self.sign_in(self.till, self.manager, expect=401)
        self.assertEqual(body['code'], 'two_factor_required')

    def test_business_is_fixed_by_the_session(self):
        other = CompanyProfile.objects.create(name='Shop B')
        BusinessMembership.objects.create(user=self.owner, business=other, role='OWNER', all_branches=True)
        key = self.sign_in(self.till, self.owner)['token']
        client = self.session_client(key)
        profile = client.get('/api/core/company-profile/', HTTP_X_BUSINESS_ID=str(other.public_id))
        self.assertEqual(profile.json()['name'], 'Shop A')

    def test_session_from_another_device_cannot_drive_this_devices_sync(self):
        monitor = self.new_device('owner-phone', kind='MONITOR')
        key = self.sign_in(monitor, self.owner)['token']
        response = self.session_client(key).get('/api/sync/v2/snapshot/begin/',
                                                **self.device_headers(self.till))
        self.assertEqual(response.status_code, 403)

    def test_session_works_for_the_tills_own_snapshot(self):
        key = self.sign_in(self.till, self.cashier)['token']
        response = self.session_client(key).get('/api/sync/v2/snapshot/begin/',
                                                **self.device_headers(self.till))
        self.assertEqual(response.status_code, 200, response.content[:300])


class RevocationTests(Base):
    def setUp(self):
        super().setUp()
        self.till = self.new_device('till')
        self.key = self.sign_in(self.till, self.cashier)['token']
        self.client_ = self.session_client(self.key)

    def assertRefused(self, code):
        response = self.client_.get('/api/accounts/profile/')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json().get('code'), code)

    def test_owner_retires_the_device(self):
        response = self.owner_api.post(f"/api/devices/{self.till['device_id']}/revoke/")
        self.assertEqual((response.status_code, response.json()['sessions_ended']), (200, 1))
        self.assertRefused('session_revoked')
        self.assertEqual(APIClient().get('/api/sync/v2/status/', **self.device_headers(self.till)).status_code, 403)
        self.assertEqual(legacy_client(self.manager).post(
            f"/api/devices/{self.till['device_id']}/revoke/").status_code, 403)

    def test_deactivated_user(self):
        User.objects.filter(pk=self.cashier.pk).update(is_active=False)
        response = self.client_.get('/api/accounts/profile/')
        self.assertEqual(response.status_code, 401)

    def test_inactive_membership(self):
        BusinessMembership.objects.filter(user=self.cashier).update(is_active=False)
        self.assertRefused('membership_inactive')

    def test_moved_to_another_branch(self):
        User.objects.filter(pk=self.cashier.pk).update(branch=self.east)
        self.assertRefused('branch_access_removed')

    def test_expiry_and_sliding_renewal(self):
        session = DeviceSession.unscoped.get()
        DeviceSession.unscoped.update(last_used_at=timezone.now() - timedelta(minutes=5))
        self.assertEqual(self.client_.get('/api/accounts/profile/').status_code, 200)
        self.assertGreater(DeviceSession.unscoped.get().expires_at, session.expires_at)
        DeviceSession.unscoped.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertRefused('session_expired')

    def test_idle_timeout_applies_per_session(self):
        UserSecurity.objects.create(user=self.cashier, session_timeout_minutes=30)
        DeviceSession.unscoped.update(last_used_at=timezone.now() - timedelta(minutes=31))
        self.assertRefused('session_idle')
        self.assertEqual(DeviceSession.unscoped.get().revoke_reason, 'idle_timeout')

    def test_password_change_ends_other_sessions_only(self):
        other_till_key = self.key
        monitor = self.new_device('owner-phone', kind='MONITOR')
        a = self.sign_in(self.till, self.owner)['token']
        b = self.sign_in(monitor, self.owner)['token']  # the owner may use several phones
        response = self.session_client(a).post('/api/accounts/change-password/', {
            'old_password': PASSWORD, 'new_password': 'N3w-Password#456', 'new_password_confirm': 'N3w-Password#456',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(self.session_client(a).get('/api/accounts/profile/').status_code, 200)
        self.assertEqual(self.session_client(b).get('/api/accounts/profile/').status_code, 401)
        # Another user's session on the same till is not affected.
        self.assertEqual(self.session_client(other_till_key).get('/api/accounts/profile/').status_code, 200)

    def test_revoking_sessions(self):
        session_id = DeviceSession.unscoped.get().pk
        # A cashier cannot see or end someone else's session...
        owner_key = self.sign_in(self.till, self.owner)['token']
        owner_session = DeviceSession.unscoped.get(user=self.owner).pk
        self.assertEqual(self.client_.post(f'/api/accounts/sessions/{owner_session}/revoke/').status_code, 404)
        # ...the owner can end the cashier's.
        response = self.session_client(owner_key).post(f'/api/accounts/sessions/{session_id}/revoke/')
        self.assertEqual((response.status_code, response.json()['ended']), (200, True))
        self.assertRefused('session_revoked')


class CodeIsolationTests(Base):
    def test_codes_devices_and_sessions_are_per_business(self):
        till = self.new_device('till')
        self.sign_in(till, self.cashier)
        code = self.new_code()
        other = CompanyProfile.objects.create(name='Shop B')
        other_owner = make_member(other, 'OWNER')
        with business_context(other.pk):
            other_branch = Branch.objects.create(name='Main', code='MAIN', created_by=other_owner,
                                                 updated_by=other_owner)
        User.objects.filter(pk=other_owner.pk).update(branch=other_branch)
        b = legacy_client(other_owner)
        self.assertEqual(b.get('/api/devices/activation-codes/').json()['results'], [])
        self.assertEqual(b.get('/api/devices/').json()['results'], [])
        row = DeviceActivationCode.unscoped.get(hint=code[-2:])
        self.assertEqual(b.delete(f'/api/devices/activation-codes/{row.pk}/').status_code, 404)
        self.assertEqual(b.post(f"/api/devices/{till['device_id']}/revoke/").status_code, 404)
        self.assertEqual(b.post('/api/devices/activation-codes/', {'branch_id': self.main.pk},
                                format='json').status_code, 400)
        session = DeviceSession.unscoped.get()
        self.assertEqual(b.post(f'/api/accounts/sessions/{session.pk}/revoke/').status_code, 404)
        # The owner's own view lists the till with its signed-in cashier.
        listed = self.owner_api.get('/api/devices/').json()['results']
        self.assertEqual([(d['id'], [s['user']['id'] for s in d['sessions']]) for d in listed],
                         [(till['device_id'], [self.cashier.pk])])


class AppContractTests(Base):
    """
    The app decides whether to fall back to the classic sign-in from these
    bodies (frontend utils/deviceLogin.ts): phone problems carry only
    `detail` or the code `device_not_active`; people problems carry `error`.
    """

    def login(self, headers, password=PASSWORD, user=None):
        return APIClient().post('/api/accounts/device-login/',
                                {'email': (user or self.cashier).email, 'password': password},
                                format='json', **headers)

    def test_refusal_bodies(self):
        till = self.new_device('till')
        wrong = self.login(self.device_headers(till), password='nope')
        self.assertEqual(wrong.status_code, 401)
        self.assertIn('error', wrong.json())

        bad_device = self.login({'HTTP_X_DEVICE_ID': str(till['device_id']), 'HTTP_X_DEVICE_TOKEN': 'forged'})
        self.assertIn(bad_device.status_code, (401, 403))
        self.assertEqual(set(bad_device.json()), {'detail'})

        self.owner_api.post(f"/api/devices/{till['device_id']}/revoke/")
        retired = self.login(self.device_headers(till))
        self.assertEqual((retired.status_code, retired.json().get('code')), (403, 'device_not_active'))

    def test_app_activation_body_with_dash(self):
        # The app sends the code as shown: "XXXX-XXXX".
        code = self.new_code()
        self.assertIn('-', code)
        response = APIClient().post('/api/devices/activate/', {
            'code': code, 'install_fingerprint_hash': fingerprint('app'), 'app_version': '1.0.0',
            'schema_version': 5,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(set(response.json()) >= {'device_id', 'device_code', 'device_token', 'kind', 'business',
                                                  'branch', 'next_receipt_seq'}, True)


class PinOnOnePhoneTests(Base):
    """Staff PINs work on one phone: the one where they last signed in online (10 Dec)."""

    def pin_off(self, device):
        response = APIClient().get('/api/sync/v2/status/', **self.device_headers(device))
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()['pin_off_users']

    def test_staff_who_signed_in_elsewhere_are_listed_owner_never(self):
        till = self.new_device('till')
        monitor = self.new_device('owner-phone', kind='MONITOR')
        self.sign_in(till, self.cashier)
        manager_on_till = self.sign_in(till, self.manager)['token']
        self.sign_in(till, self.owner)
        self.assertEqual(self.pin_off(till), [])
        manager_on_monitor = self.sign_in_approved(monitor, self.manager, manager_on_till)['token']
        self.sign_in(monitor, self.owner)
        self.assertEqual(self.pin_off(till), [self.manager.pk])
        # (A monitoring phone never syncs, so it is never asked; PINs matter on tills.)
        # Signing in online on the till again makes it the manager's phone again.
        self.sign_in_approved(till, self.manager, manager_on_monitor)
        self.assertEqual(self.pin_off(till), [])
        # An admin is not exempt: only the owner is (11 Dec).
        admin = make_member(self.business, 'ADMIN')
        admin_on_till = self.sign_in(till, admin)['token']
        self.sign_in_approved(monitor, admin, admin_on_till)
        self.assertEqual(self.pin_off(till), [admin.pk])

    def test_changes_feed_carries_the_list(self):
        till = self.new_device('till')
        monitor = self.new_device('owner-phone', kind='MONITOR')
        self.sign_in(monitor, self.manager)
        key = self.sign_in(till, self.cashier)['token']
        begin = self.session_client(key).get('/api/sync/v2/snapshot/begin/', **self.device_headers(till))
        self.assertEqual(begin.status_code, 200, begin.content[:300])
        feed = APIClient().get('/api/sync/v2/changes/', {'cursor': begin.json()['cursor']},
                               **self.device_headers(till))
        self.assertEqual(feed.status_code, 200, feed.content[:300])
        self.assertEqual(feed.json()['pin_off_users'], [self.manager.pk])
