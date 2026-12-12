"""The owner signs in on a new phone and joins it there (no second phone needed).

Found in phone testing: after "Move this phone" the phone shows only "Join with
a code", and when it was the business's only working phone nobody could make
a code. /api/devices/owner-join/ lets the owner or an admin sign in on the
phone itself; the same rules as a typed code apply.
"""
from rest_framework.test import APIClient

from Core.models import Branch, CompanyProfile
from Core.tenancy import business_context
from Sync.models import Device
from Sync.test_phase5_devices import PASSWORD, Base, fingerprint, make_member


class OwnerJoinTests(Base):
    def join(self, user=None, password=None, tag='new-phone', **extra):
        body = {
            'email': (user or self.owner).email, 'password': password or PASSWORD,
            'install_fingerprint_hash': fingerprint(tag), 'app_version': '2.0.0', 'schema_version': 1,
            'kind': 'POS',
        }
        body.update(extra)
        return APIClient().post('/api/devices/owner-join/', body, format='json')

    def test_two_branches_ask_which_one_then_join(self):
        ask = self.join()
        self.assertEqual((ask.status_code, ask.json()['code']), (400, 'choose_branch'))
        names = [b['name'] for b in ask.json()['businesses'][0]['branches']]
        self.assertEqual(names, ['East', 'Main'])

        done = self.join(branch_id=self.main.pk)
        self.assertEqual(done.status_code, 201, done.content[:300])
        body = done.json()
        self.assertEqual((body['kind'], body['branch']['id']), ('POS', self.main.pk))
        self.assertTrue(body['device_token'])
        self.assertNotIn('token', body)  # no owner session is handed to the phone
        # The phone's credential works: people can sign in on it.
        self.sign_in(body, self.cashier)

    def test_single_branch_joins_straight_away(self):
        with business_context(self.business.pk):
            Branch.objects.filter(pk=self.east.pk).update(is_active=False)
        done = self.join()
        self.assertEqual(done.status_code, 201, done.content[:300])
        self.assertEqual(done.json()['branch']['id'], self.main.pk)

    def test_working_till_is_replaced_only_when_asked(self):
        old = self.new_device('old-till')
        refused = self.join(branch_id=self.main.pk)
        self.assertEqual((refused.status_code, refused.json()['code']), (409, 'device_already_registered'))
        self.assertEqual(refused.json()['current_device'], old['device_code'])
        self.assertEqual(Device.unscoped.get(pk=old['device_id']).status, 'ACTIVE')

        done = self.join(branch_id=self.main.pk, replace_existing=True)
        self.assertEqual(done.status_code, 201, done.content[:300])
        self.assertEqual(Device.unscoped.get(pk=old['device_id']).status, 'REPLACED')

    def test_same_phone_joining_again_gets_a_fresh_credential(self):
        first = self.join(branch_id=self.main.pk).json()
        again = self.join(branch_id=self.main.pk)
        self.assertEqual(again.status_code, 201, again.content[:300])
        self.assertEqual(again.json()['device_id'], first['device_id'])

    def test_monitoring_phone(self):
        done = self.join(branch_id=self.main.pk, kind='MONITOR')
        self.assertEqual((done.status_code, done.json()['kind']), (201, 'MONITOR'))

    def test_only_owner_or_admin(self):
        for user in (self.manager, self.cashier):
            response = self.join(user=user, branch_id=self.main.pk)
            self.assertEqual((response.status_code, response.json()['code']), (403, 'not_owner_or_admin'))
        self.assertFalse(Device.unscoped.filter(business=self.business).exists())

    def test_wrong_password_is_refused(self):
        response = self.join(password='wrong', branch_id=self.main.pk)
        self.assertEqual(response.status_code, 401)
        self.assertFalse(Device.unscoped.filter(business=self.business).exists())

    def test_branch_of_another_business_is_refused(self):
        other = CompanyProfile.objects.create(name='Shop C')
        stranger = make_member(other, 'OWNER')
        with business_context(other.pk):
            far = Branch.objects.create(name='Far', code='FAR', created_by=stranger, updated_by=stranger)
        response = self.join(branch_id=far.pk)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Device.unscoped.filter(branch=far).exists())

    def test_bad_fingerprint_keeps_its_answer(self):
        response = self.join(install_fingerprint_hash='nope', branch_id=self.main.pk)
        self.assertEqual((response.status_code, response.json()['code']), (400, 'bad_fingerprint'))
        typed = APIClient().post('/api/devices/activate/', {'code': 'X', 'install_fingerprint_hash': 'nope'},
                                 format='json')
        self.assertEqual((typed.status_code, typed.json()['code']), (400, 'bad_fingerprint'))
