"""Phase 6 (server side): the phone learns whose data it holds (P6-1).

Every device answer the phone uses to sync carries `binding`: the device's
business (id, public_id, name), branch and device id. The phone records it and
locks on a mismatch. The field is additive: older apps ignore it.
"""
from rest_framework.test import APIClient

from Core.models import Branch, CompanyProfile
from Core.tenancy import business_context
from Sync.test_phase5_devices import Base, fingerprint, make_member


class BindingTests(Base):
    def setUp(self):
        super().setUp()
        self.till = self.new_device('till')
        session = self.sign_in(self.till, self.cashier)
        self.api = self.session_client(session['token'])
        self.headers = self.device_headers(self.till)

    def expected(self, business=None, branch=None, device=None):
        business = business or self.business
        return {
            'business': {'id': business.pk, 'public_id': str(business.public_id), 'name': business.name},
            'branch_id': (branch or self.main).pk,
            'device_id': device or self.till['device_id'],
        }

    def test_activation_names_the_business(self):
        self.assertEqual(self.till['business']['id'], self.business.pk)
        self.assertEqual(self.till['business']['public_id'], str(self.business.public_id))

    def test_snapshot_begin_feed_and_status_carry_binding(self):
        begin = self.api.get('/api/sync/v2/snapshot/begin/', **self.headers)
        self.assertEqual(begin.status_code, 200, begin.content[:300])
        self.assertEqual(begin.json()['binding'], self.expected())

        feed = APIClient().get('/api/sync/v2/changes/', {'cursor': begin.json()['cursor']}, **self.headers)
        self.assertEqual(feed.status_code, 200, feed.content[:300])
        self.assertEqual(feed.json()['binding'], self.expected())

        status = APIClient().get('/api/sync/v2/status/', **self.headers)
        self.assertEqual(status.status_code, 200, status.content[:300])
        self.assertEqual(status.json()['binding'], self.expected())

    def test_each_business_gets_its_own_binding(self):
        other = CompanyProfile.objects.create(name='Shop B')
        other_owner = make_member(other, 'OWNER')
        with business_context(other.pk):
            branch = Branch.objects.create(name='B Main', code='BMAIN', created_by=other_owner,
                                           updated_by=other_owner)
        other_api = APIClient()
        from rest_framework.authtoken.models import Token
        other_api.credentials(HTTP_AUTHORIZATION=f'Token {Token.objects.get_or_create(user=other_owner)[0].key}')
        code = other_api.post('/api/devices/activation-codes/', {'branch_id': branch.pk}, format='json')
        self.assertEqual(code.status_code, 201, code.content[:300])
        device = APIClient().post('/api/devices/activate/', {
            'code': code.json()['code'], 'install_fingerprint_hash': fingerprint('b-till'),
        }, format='json').json()
        status = APIClient().get('/api/sync/v2/status/', **self.device_headers(device))
        self.assertEqual(status.status_code, 200, status.content[:300])
        self.assertEqual(status.json()['binding'], self.expected(other, branch, device['device_id']))
        self.assertNotEqual(status.json()['binding']['business']['public_id'], str(self.business.public_id))


class ReleaseTests(Base):
    """P6-3: an owner or admin frees a phone (outbox empty) so it can join elsewhere."""

    def release(self, device, user, password=None, outbox_empty=True):
        from Sync.test_phase5_devices import PASSWORD
        return APIClient().post('/api/devices/release/', {
            'email': user.email, 'password': password or PASSWORD, 'outbox_empty': outbox_empty,
        }, format='json', **self.device_headers(device))

    def test_owner_releases_the_phone_and_its_sessions_end(self):
        from Sync.models import Device
        till = self.new_device('till')
        session = self.sign_in(till, self.cashier)
        response = self.release(till, self.owner)
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(Device.unscoped.get(pk=till['device_id']).status, 'REVOKED')
        self.assertEqual(response.json()['sessions_ended'], 1)
        gone = self.session_client(session['token']).get('/api/accounts/profile/')
        self.assertIn(gone.status_code, (401, 403))
        # The released credential no longer works.
        status = APIClient().get('/api/sync/v2/status/', **self.device_headers(till))
        self.assertEqual(status.status_code, 403)

    def test_cashier_and_manager_cannot_release(self):
        from Sync.models import Device
        till = self.new_device('till')
        for user in (self.cashier, self.manager):
            response = self.release(till, user)
            self.assertEqual((response.status_code, response.json().get('code')), (403, 'not_owner_or_admin'))
        self.assertEqual(Device.unscoped.get(pk=till['device_id']).status, 'ACTIVE')

    def test_wrong_password_and_waiting_sales_are_refused(self):
        till = self.new_device('till')
        self.assertEqual(self.release(till, self.owner, password='wrong').status_code, 401)
        waiting = self.release(till, self.owner, outbox_empty=False)
        self.assertEqual((waiting.status_code, waiting.json()['code']), (409, 'outbox_not_empty'))

    def test_owner_of_another_business_cannot_release(self):
        till = self.new_device('till')
        other = CompanyProfile.objects.create(name='Shop C')
        stranger = make_member(other, 'OWNER')
        response = self.release(till, stranger)
        self.assertEqual(response.status_code, 403)

    def test_device_credentials_are_required(self):
        response = APIClient().post('/api/devices/release/', {
            'email': self.owner.email, 'password': 'x', 'outbox_empty': True}, format='json')
        self.assertIn(response.status_code, (401, 403))
