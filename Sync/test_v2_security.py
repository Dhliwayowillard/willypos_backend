"""Stage 9 security: who may talk to the sync API, and what one device or
branch can ever see or change of another's."""
import hashlib
import uuid
from unittest import mock

from django.test import override_settings
from rest_framework.test import APIClient

from Accounts.models import User
from Inventory.models import Stock
from Sales.models import Customer, Sale
from Sync.models import Device
from Sync.test_v2_snapshot import FP1, FP2, make_user
from Sync.test_v2_upload import UPLOAD, UploadBase

CHANGES = '/api/sync/v2/changes/?cursor=0:0'
STATUS = '/api/sync/v2/status/'
RECONCILE = '/api/sync/v2/reconcile/?date=2026-06-01'
SNAPSHOT_BEGIN = '/api/sync/v2/snapshot/begin/'


class SecurityBase(UploadBase):
    """Device A belongs to the main branch, device B to the other branch."""

    def setUp(self):
        super().setUp()
        self.other_manager = make_user(User.MANAGER, self.other_branch)
        self.dev_b = self.register(self.other_manager, fp=FP2).json()
        self.code_b = self.dev_b['device_code']

    def b_api(self):
        return self.api(device=self.dev_b['device_id'], token=self.dev_b['device_token'])

    def sale_for_b(self, **kw):
        op = self.sale_op(
            actor=kw.pop('actor', self.foreign_cashier),
            receipt=kw.pop('receipt', f'SALE-{self.code_b}-{self.seq + 1:06d}'),
            **kw,
        )
        op['payload']['sale']['device_code'] = self.code_b
        return op

    def upload_b(self, *ops):
        return self.b_api().post(UPLOAD, {'operations': list(ops)}, format='json')

    def results(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['results']


class DeviceAccessTests(SecurityBase):
    def call(self, client, method, path):
        if method == 'post':
            return client.post(path, {'operations': [self.sale_op()]}, format='json')
        return client.get(path)

    ENDPOINTS = (('post', UPLOAD), ('get', CHANGES), ('get', STATUS), ('get', RECONCILE))

    def with_headers(self, device_id, token):
        c = APIClient()
        c.credentials(HTTP_X_DEVICE_ID=device_id, HTTP_X_DEVICE_TOKEN=token)
        return c

    def test_every_endpoint_refuses_missing_or_wrong_credentials(self):
        a_id, a_token = str(self.dev['device_id']), self.dev['device_token']
        bad = {
            'no headers at all': APIClient(),
            'wrong token': self.with_headers(a_id, 'wrong'),
            'empty token': self.with_headers(a_id, ''),
            'token of another device': self.with_headers(a_id, self.dev_b['device_token']),
            'unknown device id': self.with_headers('999999', a_token),
            'device id is not a number': self.with_headers('abc', a_token),
            'device id with sql': self.with_headers("1 OR 1=1", a_token),
        }
        for method, path in self.ENDPOINTS:
            for name, client in bad.items():
                with self.subTest(endpoint=path, case=name):
                    self.assertEqual(self.call(client, method, path).status_code, 401)
        self.assertEqual(Sale.objects.count(), 0)

    def test_a_logged_in_user_without_the_device_is_not_enough(self):
        for who in (self.admin, self.manager, self.cashier):
            c = APIClient()
            c.force_authenticate(who)
            for method, path in self.ENDPOINTS:
                with self.subTest(user=who.role, endpoint=path):
                    self.assertEqual(self.call(c, method, path).status_code, 401)

    def test_the_device_alone_cannot_download_a_snapshot(self):
        c = self.with_headers(str(self.dev['device_id']), self.dev['device_token'])
        self.assertIn(c.get(SNAPSHOT_BEGIN).status_code, (401, 403))

    def test_revoked_device_is_locked_out_of_everything(self):
        Device.objects.filter(pk=self.dev['device_id']).update(status='REVOKED')
        for method, path in self.ENDPOINTS:
            with self.subTest(endpoint=path):
                r = self.call(self.api(), method, path)
                self.assertEqual(r.status_code, 403)
                self.assertEqual(r.json()['code'], 'device_not_active')
        self.assertEqual(Sale.objects.count(), 0)

    def test_replaced_phone_is_locked_out_of_everything(self):
        # A lost phone: the manager registers a new one with replace.
        r = self.register(fp=hashlib.sha256(b'new-phone').hexdigest(), replace=True)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Device.objects.get(pk=self.dev['device_id']).status, 'REPLACED')
        for method, path in self.ENDPOINTS:
            with self.subTest(endpoint=path):
                r = self.call(self.api(), method, path)
                self.assertEqual(r.status_code, 403)
                self.assertEqual(r.json()['code'], 'device_not_active')
        self.assertEqual(Sale.objects.count(), 0)

    def test_a_replaced_phone_cannot_slip_a_sale_in_mid_batch(self):
        # Revoked between authentication and processing: the per-operation
        # check refuses it and nothing is written.
        op = self.sale_op()
        real = Device.objects.select_for_update

        def revoke_then_lock(*a, **k):
            Device.objects.filter(pk=self.dev['device_id']).update(status='REVOKED')
            return real(*a, **k)

        with mock.patch.object(Device.objects, 'select_for_update', side_effect=revoke_then_lock):
            res = self.results(self.upload(op))[0]
        self.assertEqual(res['status'], 'QUARANTINED')
        self.assertEqual(res['code'], 'device_not_active')
        self.assertEqual(Sale.objects.count(), 0)
        self.assertEqual(self.stock().quantity, 7)

    def test_the_stored_credential_is_a_hash_and_old_tokens_stop_working(self):
        stored = Device.objects.get(pk=self.dev['device_id']).token_hash
        self.assertNotIn(self.dev['device_token'], stored)
        fresh = self.register().json()  # same installation signs in again
        self.assertNotEqual(fresh['device_token'], self.dev['device_token'])
        self.assertEqual(self.upload(self.sale_op()).status_code, 401)  # old token
        ok = self.upload(self.sale_op(), token=fresh['device_token'])
        self.assertEqual(ok.status_code, 200)


class PermissionTests(SecurityBase):
    def test_only_a_manager_can_register_or_replace_a_device(self):
        for who in (self.cashier, make_user(User.AUDITOR, self.branch), make_user(User.SALES, self.branch)):
            r = self.register(who, fp=hashlib.sha256(who.email.encode()).hexdigest(), replace=True)
            self.assertEqual(r.status_code, 403, who.role)
        self.assertEqual(Device.objects.get(pk=self.dev['device_id']).status, 'ACTIVE')

    def test_read_only_staff_sale_is_kept_but_flagged(self):
        auditor = make_user(User.AUDITOR, self.branch)
        res = self.results(self.upload(self.sale_op(actor=auditor)))[0]
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertIn('actor_cannot_sell', [f['code'] for f in res['result']['flags']])
        self.assertEqual(Sale.objects.get().sold_by, auditor)

    def test_cashier_sale_is_not_flagged_for_permission(self):
        res = self.results(self.upload(self.sale_op()))[0]
        self.assertNotIn('actor_cannot_sell', [f['code'] for f in res['result']['flags']])

    def test_read_only_staff_cannot_create_customers(self):
        auditor = make_user(User.AUDITOR, self.branch)
        res = self.results(self.upload(self.customer_op(actor=auditor)))[0]
        self.assertEqual(res['status'], 'QUARANTINED')
        self.assertEqual(res['code'], 'permission')
        self.assertEqual(Customer.objects.count(), 0)

    def test_cashier_cannot_price_below_list_unnoticed(self):
        # 5.00 of 10.50: beyond the 20% a cashier may give alone (2026-12-11).
        res = self.results(self.upload(self.sale_op(unit_cents=500)))[0]
        codes = [f['code'] for f in res['result']['flags']]
        self.assertIn('discount_not_approved', codes)

    def test_deactivated_staff_sale_is_flagged(self):
        User.objects.filter(pk=self.cashier.pk).update(is_active=False)
        res = self.results(self.upload(self.sale_op()))[0]
        self.assertIn('inactive_actor', [f['code'] for f in res['result']['flags']])

    def test_a_sale_cannot_be_attributed_to_someone_else(self):
        op = self.sale_op(actor=self.cashier)
        op['payload']['sale']['cashier'] = {'local_id': 'x', 'server_id': self.manager.pk}
        res = self.results(self.upload(op))[0]
        self.assertEqual(res['code'], 'actor_mismatch')
        self.assertEqual(Sale.objects.count(), 0)

    def test_snapshot_hides_cost_from_cashiers_and_other_branch_staff(self):
        for user, expect_cost in ((self.cashier, False), (self.manager, True)):
            c = self.client_for(user, self.dev['device_id'], self.dev['device_token'])
            r = c.get('/api/sync/v2/snapshot/?entity=products&after=0&limit=10')
            self.assertEqual(r.status_code, 200)
            self.assertEqual('cost_cents' in r.json()['rows'][0], expect_cost, user.role)
        c = self.client_for(self.foreign_cashier, self.dev['device_id'], self.dev['device_token'])
        self.assertEqual(c.get(SNAPSHOT_BEGIN).status_code, 403)


class BranchIsolationTests(SecurityBase):
    def test_a_device_cannot_replay_another_devices_sale_id(self):
        original = self.sale_op()
        self.assertEqual(self.results(self.upload(original))[0]['status'], 'ACKED')

        spy = self.sale_for_b()
        spy['payload']['sale']['id'] = original['payload']['sale']['id']
        res = self.results(self.upload_b(spy))[0]
        self.assertEqual(res['status'], 'QUARANTINED')
        self.assertEqual(res['code'], 'sale_id_clash')
        self.assertNotIn('result', res)  # nothing about the other device's sale is revealed
        self.assertEqual(Sale.objects.count(), 1)

    def test_the_same_device_repeating_its_sale_is_still_acknowledged(self):
        op = self.sale_op()
        self.upload(op)
        again = dict(op, op_id=str(uuid.uuid4()))
        res = self.results(self.upload(again))[0]
        self.assertEqual(res['status'], 'ACKED')
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(self.stock().quantity, 5)

    def test_a_device_cannot_reuse_another_devices_operation_id(self):
        mine = self.sale_op()
        self.upload(mine)
        replay = self.sale_for_b()
        replay['op_id'] = mine['op_id']
        res = self.results(self.upload_b(replay))[0]
        self.assertEqual(res['status'], 'QUARANTINED')
        self.assertEqual(res['code'], 'op_id_reused')
        self.assertNotIn('result', res)
        self.assertEqual(Sale.objects.count(), 1)

    def test_a_device_cannot_use_another_devices_receipt_numbers(self):
        for receipt in (f'SALE-{self.code}-000777', f'{self.code_b}-000001', 'SALE-ZZZZ-000001', 'ANY'):
            res = self.results(self.upload_b(self.sale_for_b(receipt=receipt)))[0]
            self.assertEqual(res['code'], 'receipt_mismatch', receipt)
        self.assertEqual(Sale.objects.count(), 0)

    def test_a_device_cannot_claim_another_devices_code(self):
        op = self.sale_for_b()
        op['payload']['sale']['device_code'] = self.code
        self.assertEqual(self.results(self.upload_b(op))[0]['code'], 'device_mismatch')
        mine = self.sale_op()
        mine['payload']['sale']['device_code'] = self.code_b
        self.assertEqual(self.results(self.upload(mine))[0]['code'], 'device_mismatch')
        self.assertEqual(Sale.objects.count(), 0)

    def test_a_device_cannot_act_as_staff_of_another_branch(self):
        res = self.results(self.upload_b(self.sale_for_b(actor=self.cashier)))[0]
        self.assertEqual(res['code'], 'actor_wrong_branch')
        res = self.results(self.upload(self.sale_op(actor=self.foreign_cashier)))[0]
        self.assertEqual(res['code'], 'actor_wrong_branch')
        res = self.results(self.upload_b(self.customer_op(actor=self.cashier)))[0]
        self.assertEqual(res['code'], 'actor_wrong_branch')
        self.assertEqual(Sale.objects.count(), 0)
        self.assertEqual(Customer.objects.count(), 0)

    def test_a_sale_only_ever_moves_its_own_branch_stock(self):
        res = self.results(self.upload_b(self.sale_for_b(qty=4)))[0]
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(Stock.objects.get(product=self.product, location=self.other_loc).quantity, 95)
        self.assertEqual(self.stock().quantity, 7)
        sale = Sale.objects.get()
        self.assertEqual(sale.branch, self.other_branch)
        self.assertEqual(sale.device_id, self.code_b)

    def test_reconcile_lists_only_the_callers_sales(self):
        mine = self.sale_op()
        self.upload(mine)
        theirs = self.sale_for_b()
        self.upload_b(theirs)
        a = self.api().get(RECONCILE).json()
        b = self.b_api().get(RECONCILE).json()
        self.assertEqual([s['receipt_no'] for s in a['sales']], [mine['payload']['sale']['receipt_no']])
        self.assertEqual([s['receipt_no'] for s in b['sales']], [theirs['payload']['sale']['receipt_no']])
        self.assertEqual(a['total_cents'] + b['total_cents'], 2 * 2100)

    def test_status_shows_only_the_callers_device_and_conflicts(self):
        self.upload(self.sale_op(qty=10))  # oversells branch A
        a = self.api().get(STATUS).json()
        b = self.b_api().get(STATUS).json()
        self.assertEqual(a['device']['code'], self.code)
        self.assertEqual(b['device']['code'], self.code_b)
        self.assertEqual(a['open_stock_conflicts'], 1)
        self.assertEqual(b['open_stock_conflicts'], 0)

    def test_the_change_feed_never_carries_another_branchs_rows(self):
        # Writes after setUp, so the feed has something from both branches.
        Stock.objects.filter(location=self.loc).update(quantity=11)
        Stock.objects.filter(location=self.other_loc).update(quantity=12)
        with mock.patch('Sync.v2_views._oldest_open_txid', return_value=2**62):
            body = self.b_api().get('/api/sync/v2/changes/?cursor=0:0&limit=1000').json()
        stock = [c['row'] for c in body['changes'] if c['entity'] == 'stock']
        self.assertTrue(stock)
        self.assertEqual({r['location_id'] for r in stock}, {str(self.other_loc.client_id)})
        locations = [c['row'] for c in body['changes'] if c['entity'] == 'locations']
        self.assertEqual({r['id'] for r in locations}, {str(self.other_loc.client_id)})
        # Staff accounts are never mirrored through the feed at all.
        self.assertNotIn('users', {c.get('entity') for c in body['changes']})

    def test_the_snapshot_never_carries_another_branchs_rows(self):
        c = self.client_for(self.other_manager, self.dev_b['device_id'], self.dev_b['device_token'])
        stock = c.get('/api/sync/v2/snapshot/?entity=stock&after=0&limit=100').json()['rows']
        self.assertEqual({r['location_id'] for r in stock}, {str(self.other_loc.client_id)})
        users = c.get('/api/sync/v2/snapshot/?entity=users&after=0&limit=100').json()['rows']
        self.assertNotIn(self.cashier.email, {u['username'] for u in users})
        locations = c.get('/api/sync/v2/snapshot/?entity=locations&after=0&limit=100').json()['rows']
        self.assertEqual({r['id'] for r in locations}, {str(self.other_loc.client_id)})

    def test_one_branch_user_cannot_use_the_other_branchs_device(self):
        c = self.client_for(self.manager, self.dev_b['device_id'], self.dev_b['device_token'])
        self.assertEqual(c.get(SNAPSHOT_BEGIN).status_code, 403)


class InputSafetyTests(SecurityBase):
    def test_hostile_payloads_are_quarantined_not_crashes(self):
        base = self.sale_op()
        cases = {
            'operations is an object': {'operations': {'a': 1}},
            'operation is a string': {'operations': ['x']},
            'op id is not a uuid': {'operations': [dict(base, op_id="1'; DROP TABLE sales;--")]},
            'unknown type': {'operations': [dict(base, type='user.delete')]},
            'payload is a list': {'operations': [dict(base, payload=[1])]},
            'schema from the future': {'operations': [dict(base, schema_version=99)]},
        }
        for name, body in cases.items():
            with self.subTest(name):
                r = self.api().post(UPLOAD, body, format='json')
                self.assertIn(r.status_code, (200, 400), name)
                if r.status_code == 200:
                    self.assertEqual({x['status'] for x in r.json()['results']}, {'QUARANTINED'})
        self.assertEqual(Sale.objects.count(), 0)
        self.assertEqual(self.stock().quantity, 7)

    def test_absurd_numbers_are_quarantined(self):
        for field, value in (('quantity', 10**12), ('quantity', -1), ('unit_price_cents', -5),
                             ('unit_price_cents', 10**15), ('quantity', 'many'), ('quantity', True)):
            op = self.sale_op()
            op['payload']['items'][0][field] = value
            res = self.results(self.upload(op))[0]
            self.assertEqual(res['status'], 'QUARANTINED', (field, value))
        self.assertEqual(Sale.objects.count(), 0)
        self.assertEqual(self.stock().quantity, 7)

    def test_an_upload_cannot_set_server_only_fields(self):
        op = self.sale_op()
        op['payload']['sale'].update({
            'status': 'CANCELLED', 'branch': self.other_branch.pk, 'branch_id': self.other_branch.pk,
            'sold_by': self.admin.pk, 'cost_cents': 1, 'device_id': 'EVIL', 'source_device': 'web',
        })
        op['payload']['items'][0]['cost_cents'] = 1
        res = self.results(self.upload(op))[0]
        self.assertEqual(res['status'], 'ACKED', res)
        sale = Sale.objects.get()
        self.assertEqual(sale.status, Sale.COMPLETED)
        self.assertEqual(sale.branch, self.branch)
        self.assertEqual(sale.sold_by, self.cashier)
        self.assertEqual(sale.device_id, self.code)
        self.assertEqual(sale.source_device, 'mobile-pos')
