"""Sync v2: device registration and the initial snapshot download."""
import hashlib
import itertools
from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from Accounts.models import User
from Core.models import Branch
from Inventory.models import Category, Location, Product, Stock
from Sync.models import Device

_n = itertools.count(1)
FP1 = hashlib.sha256(b'install-1').hexdigest()
FP2 = hashlib.sha256(b'install-2').hexdigest()


def make_user(role, branch=None):
    n = next(_n)
    return User.objects.create_user(
        username=f'v2-{n}', email=f'v2-{n}@example.com', password='Password#123',
        first_name='Test', last_name='User', role=role, branch=branch,
    )


class V2Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user(User.ADMIN)
        cls.branch = Branch.objects.create(name='Main', code='MAIN', created_by=cls.admin, updated_by=cls.admin)
        cls.other_branch = Branch.objects.create(name='Other', code='OTH', created_by=cls.admin, updated_by=cls.admin)
        cls.manager = make_user(User.MANAGER, cls.branch)
        cls.cashier = make_user(User.CASHIER, cls.branch)
        cls.foreign_cashier = make_user(User.CASHIER, cls.other_branch)
        cat = Category.objects.create(name='Snacks', created_by=cls.admin, updated_by=cls.admin)
        cls.product = Product.objects.create(
            name='Chips', category=cat, cost_price=Decimal('4.00'), selling_price=Decimal('10.50'),
            bundle_quantity=3, bundle_price=Decimal('28.00'), created_by=cls.admin, updated_by=cls.admin,
        )
        cls.loc = Location.objects.create(name='Shop', branch=cls.branch, created_by=cls.admin, updated_by=cls.admin)
        cls.other_loc = Location.objects.create(
            name='Elsewhere', branch=cls.other_branch, created_by=cls.admin, updated_by=cls.admin)
        Stock.objects.create(product=cls.product, location=cls.loc, quantity=7)
        Stock.objects.create(product=cls.product, location=cls.other_loc, quantity=99)

    def client_for(self, user, device=None, token=None):
        c = APIClient()
        c.force_authenticate(user)
        if device:
            c.credentials(HTTP_X_DEVICE_ID=str(device), HTTP_X_DEVICE_TOKEN=token)
        return c

    def register(self, user=None, fp=FP1, **extra):
        return self.client_for(user or self.manager).post(
            '/api/sync/v2/devices/register/',
            {'install_fingerprint_hash': fp, 'app_version': '1.0', 'schema_version': 1, **extra},
            format='json',
        )


class RegisterTests(V2Base):
    def test_manager_registers_and_credential_is_stored_hashed(self):
        r = self.register()
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual(len(body['device_code']), 4)
        dev = Device.objects.get(pk=body['device_id'])
        self.assertEqual(dev.status, 'ACTIVE')
        self.assertNotEqual(dev.token_hash, body['device_token'])
        self.assertEqual(dev.token_hash, hashlib.sha256(body['device_token'].encode()).hexdigest())
        self.assertEqual(body['next_receipt_seq'], 1)

    def test_cashier_cannot_register(self):
        self.assertEqual(self.register(self.cashier).status_code, 403)

    def test_user_without_branch_is_refused(self):
        r = self.register(make_user(User.MANAGER))
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()['code'], 'no_branch')

    def test_bad_fingerprint_is_refused(self):
        self.assertEqual(self.register(fp='nope').status_code, 400)

    def test_same_install_reissues_token_and_keeps_code(self):
        first = self.register().json()
        second = self.register().json()
        self.assertEqual(first['device_id'], second['device_id'])
        self.assertEqual(first['device_code'], second['device_code'])
        self.assertNotEqual(first['device_token'], second['device_token'])
        # the old credential no longer works
        r = self.client_for(self.cashier, first['device_id'], first['device_token']).get('/api/sync/v2/snapshot/begin/')
        self.assertEqual(r.status_code, 401)

    def test_second_device_needs_explicit_replace(self):
        first = self.register().json()
        refused = self.register(fp=FP2)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()['code'], 'device_already_registered')
        self.assertEqual(Device.objects.get(pk=first['device_id']).status, 'ACTIVE')
        replaced = self.register(fp=FP2, replace=True)
        self.assertEqual(replaced.status_code, 201)
        self.assertEqual(Device.objects.get(pk=first['device_id']).status, 'REPLACED')
        self.assertNotEqual(replaced.json()['device_code'], first['device_code'])
        # the replaced device is locked out
        r = self.client_for(self.cashier, first['device_id'], first['device_token']).get('/api/sync/v2/snapshot/begin/')
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()['code'], 'device_not_active')


class SnapshotTests(V2Base):
    def setUp(self):
        self.dev = self.register().json()

    def get(self, user, path, **kw):
        return self.client_for(user, kw.pop('device', self.dev['device_id']),
                               kw.pop('token', self.dev['device_token'])).get(path)

    def test_requires_device_credentials(self):
        r = self.client_for(self.cashier).get('/api/sync/v2/snapshot/begin/')
        self.assertEqual(r.status_code, 401)
        r = self.get(self.cashier, '/api/sync/v2/snapshot/begin/', token='wrong')
        self.assertEqual(r.status_code, 401)

    def test_user_from_another_branch_is_refused(self):
        self.assertEqual(self.get(self.foreign_cashier, '/api/sync/v2/snapshot/begin/').status_code, 403)

    def test_begin_returns_cursor(self):
        body = self.get(self.cashier, '/api/sync/v2/snapshot/begin/').json()
        txid, seq = body['cursor'].split(':')
        self.assertTrue(int(txid) > 0 and int(seq) > 0)
        self.assertEqual(body['entities'][0], 'categories')

    def test_products_in_cents_with_cost_hidden_from_cashier(self):
        rows = self.get(self.cashier, '/api/sync/v2/snapshot/?entity=products').json()['rows']
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['price_cents'], 1050)
        self.assertEqual(row['bundle_price_cents'], 2800)
        self.assertNotIn('cost_cents', row)

    def test_cost_is_sent_to_manager(self):
        row = self.get(self.manager, '/api/sync/v2/snapshot/?entity=products').json()['rows'][0]
        self.assertEqual(row['cost_cents'], 400)

    def test_stock_and_locations_are_limited_to_the_branch(self):
        locs = self.get(self.cashier, '/api/sync/v2/snapshot/?entity=locations').json()['rows']
        self.assertEqual([l['name'] for l in locs], ['Shop'])
        stock = self.get(self.cashier, '/api/sync/v2/snapshot/?entity=stock').json()['rows']
        self.assertEqual([s['server_qty'] for s in stock], [7])
        self.assertEqual(stock[0]['location_id'], str(self.loc.client_id))

    def test_users_are_branch_scoped_and_carry_no_credentials(self):
        rows = self.get(self.cashier, '/api/sync/v2/snapshot/?entity=users').json()['rows']
        names = {r['username'] for r in rows}
        self.assertIn(self.cashier.email, names)
        self.assertNotIn(self.foreign_cashier.email, names)
        for r in rows:
            self.assertFalse(any('pass' in k or 'token' in k for k in r))
        cashier_row = next(r for r in rows if r['username'] == self.cashier.email)
        self.assertFalse(cashier_row['can_view_cost'])
        self.assertEqual(cashier_row['scopes']['sales'], 'write')

    def test_paging_walks_all_rows_exactly_once(self):
        cat = Category.objects.first()
        for i in range(7):
            Product.objects.create(name=f'P{i}', category=cat, cost_price=1, selling_price=2,
                                   created_by=self.admin, updated_by=self.admin)
        seen, after = [], 0
        for _ in range(10):
            page = self.get(self.manager, f'/api/sync/v2/snapshot/?entity=products&limit=3&after={after}').json()
            seen += [r['server_id'] for r in page['rows']]
            if page['done']:
                break
            after = page['next_after']
        self.assertEqual(len(seen), 8)
        self.assertEqual(len(set(seen)), 8)

    def test_unknown_entity_and_bad_paging(self):
        self.assertEqual(self.get(self.cashier, '/api/sync/v2/snapshot/?entity=nope').status_code, 400)
        self.assertEqual(self.get(self.cashier, '/api/sync/v2/snapshot/?entity=products&after=x').status_code, 400)

    def test_company_row(self):
        body = self.get(self.cashier, '/api/sync/v2/snapshot/?entity=company').json()
        self.assertTrue(body['done'])
        self.assertIn('name', body['rows'][0])
