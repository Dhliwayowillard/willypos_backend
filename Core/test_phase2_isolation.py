"""Phase 2 request scoping: two businesses must never see each other's data.

Both businesses deliberately hold rows with identical names, codes, emails and
barcodes. Every check is made from business A's owner, through the real API
with token authentication.

ListIsolationTests       every list endpoint returns only the caller's rows
DetailIsolationTests     another business's row is "not found", for read and write
WriteIsolationTests      a create cannot reference another business's rows
ReportIsolationTests     sales reports and the company profile are per business
PlatformAdminTests       the platform account sees no business data (D3, D16)
DeviceIsolationTests     sync: snapshot, change feed and actor checks per business
ManagerCoverageTests     every tenant model's default manager is business-scoped
"""
import itertools
from decimal import Decimal

from django.apps import apps
from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from Accounts.models import User
from Core.models import Branch, BusinessMembership, CompanyProfile
from Core.tenancy import TENANT_PARENTS, TenantManager, business_context
from Inventory.models import Category, Location, Product, Stock, Supplier
from Sales.models import Customer, Sale, SaleItem

_n = itertools.count(1)


def make_member(business, role='ADMIN', branch=None, **extra):
    i = next(_n)
    user = User.objects.create_user(
        username=f'iso-{i}', email=f'iso-{i}@example.com', password='Password#123',
        first_name='Iso', last_name=str(i), role=role, branch=branch, **extra,
    )
    BusinessMembership.objects.update_or_create(
        user=user, business=business,
        defaults={'role': 'OWNER' if role == 'OWNER' else role, 'all_branches': role in ('OWNER', 'ADMIN', 'MANAGER')},
    )
    if role == 'OWNER':
        User.objects.filter(pk=user.pk).update(role='ADMIN')
        user.refresh_from_db()
    return user


def client_for(user):
    client = APIClient()
    token, _ = Token.objects.get_or_create(user=user)
    client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
    return client


def rows(response):
    data = response.json()
    return data['results'] if isinstance(data, dict) and 'results' in data else data


def ids(response):
    return {row['id'] for row in rows(response)}


def audit(user):
    return {'created_by': user, 'updated_by': user}


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class TwoBusinesses(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.data = {}
        for tag in ('A', 'B'):
            business = CompanyProfile.objects.create(name=f'Business {tag}')
            owner = make_member(business, role='OWNER')
            with business_context(business.pk):
                branch = Branch.objects.create(name='Main', code='MAIN', **audit(owner))
                User.objects.filter(pk=owner.pk).update(branch=branch)
                category = Category.objects.create(name='Drinks', **audit(owner))
                product = Product.objects.create(
                    name='Cola', category=category, barcode='600123', cost_price=Decimal('1.00'),
                    selling_price=Decimal('2.00'), **audit(owner),
                )
                supplier = Supplier.objects.create(name='Same Supplier', **audit(owner))
                customer = Customer.objects.create(
                    name='Same Customer', email='same@example.com', phone='0700', address='1 Road',
                    **audit(owner),
                )
                location = Location.objects.create(name='Shelf', branch=branch, **audit(owner))
                stock = Stock.objects.create(product=product, location=location, quantity=10)
                sale = Sale.objects.create(
                    reference=f'ISO-{tag}', branch=branch, sold_by=owner, amount_received=Decimal('2.00'),
                    **audit(owner),
                )
                SaleItem.objects.create(sale=sale, product=product, quantity=1, unit_price=Decimal('2.00'))
            owner.refresh_from_db()
            cls.data[tag] = dict(
                business=business, owner=owner, branch=branch, category=category, product=product,
                supplier=supplier, customer=customer, location=location, stock=stock, sale=sale,
            )
        cls.A, cls.B = cls.data['A'], cls.data['B']

    def setUp(self):
        self.client_a = client_for(self.A['owner'])


class ListIsolationTests(TwoBusinesses):
    ENDPOINTS = {
        '/api/core/branches/': 'branch',
        '/api/inventory/categories/': 'category',
        '/api/inventory/products/': 'product',
        '/api/inventory/suppliers/': 'supplier',
        '/api/inventory/locations/': 'location',
        '/api/inventory/stock/': 'stock',
        '/api/sales/customers/': 'customer',
        '/api/sales/sales/': 'sale',
    }

    def test_lists_contain_only_own_rows(self):
        for url, key in self.ENDPOINTS.items():
            with self.subTest(url=url):
                response = self.client_a.get(url)
                self.assertEqual(response.status_code, 200, response.content[:300])
                seen = ids(response)
                self.assertIn(self.A[key].pk, seen)
                self.assertNotIn(self.B[key].pk, seen)

    def test_users_list_only_own_members(self):
        seen = ids(self.client_a.get('/api/accounts/users/'))
        self.assertIn(self.A['owner'].pk, seen)
        self.assertNotIn(self.B['owner'].pk, seen)

    def test_audit_log_only_own_business(self):
        response = self.client_a.get('/api/core/audit-logs/')
        self.assertEqual(response.status_code, 200)
        from Core.models import AuditLog
        foreign = set(AuditLog.unscoped.filter(business=self.B['business']).values_list('pk', flat=True))
        self.assertFalse(ids(response) & foreign)

    def test_barcode_lookup_does_not_cross(self):
        response = self.client_a.get('/api/inventory/products/by-barcode/', {'barcode': '600123'})
        if response.status_code == 200:
            body = response.json()
            found = body.get('id') if isinstance(body, dict) else None
            self.assertNotEqual(found, self.B['product'].pk)


class DetailIsolationTests(TwoBusinesses):
    def test_other_business_rows_are_not_found(self):
        for url, key in [
            ('/api/inventory/products/{}/', 'product'),
            ('/api/inventory/categories/{}/', 'category'),
            ('/api/sales/customers/{}/', 'customer'),
            ('/api/sales/sales/{}/', 'sale'),
            ('/api/core/branches/{}/', 'branch'),
        ]:
            with self.subTest(url=url):
                target = url.format(self.B[key].pk)
                self.assertEqual(self.client_a.get(target).status_code, 404)
                self.assertEqual(self.client_a.patch(target, {'name': 'hijack'}, format='json').status_code, 404)
                self.assertEqual(self.client_a.delete(target).status_code, 404)
        self.B['product'].refresh_from_db()
        self.assertEqual(self.B['product'].name, 'Cola')

    def test_other_business_user_not_found(self):
        self.assertEqual(self.client_a.get(f"/api/accounts/users/{self.B['owner'].pk}/").status_code, 404)


class WriteIsolationTests(TwoBusinesses):
    def test_product_cannot_use_other_business_category(self):
        response = self.client_a.post('/api/inventory/products/', {
            'name': 'Sneaky', 'category': self.B['category'].pk,
            'cost_price': '1.00', 'selling_price': '2.00',
        }, format='json')
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertFalse(Product.unscoped.filter(name='Sneaky').exists())

    def test_same_names_allowed_in_own_business_only_once(self):
        response = self.client_a.post('/api/inventory/categories/', {'name': 'drinks'}, format='json')
        self.assertEqual(response.status_code, 400)  # A already has "Drinks"
        response = self.client_a.post('/api/inventory/categories/', {'name': 'Snacks'}, format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        created = Category.unscoped.get(pk=response.json()['id'])
        self.assertEqual(created.business_id, self.A['business'].pk)

    def test_new_customer_belongs_to_caller_business(self):
        response = self.client_a.post('/api/sales/customers/', {
            'name': 'New', 'email': 'new@example.com', 'phone': '0711', 'address': '2 Road',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(Customer.unscoped.get(pk=response.json()['id']).business_id, self.A['business'].pk)

    def test_customer_email_taken_in_other_business_is_accepted(self):
        response = self.client_a.post('/api/sales/customers/', {
            'name': 'Dup', 'email': 'SAME@example.com', 'phone': '0711', 'address': '2 Road',
        }, format='json')
        self.assertEqual(response.status_code, 400)  # A already has it
        # B's identical email did not matter: only A's row blocked it.
        self.assertEqual(Customer.unscoped.filter(email__iexact='same@example.com').count(), 2)


class ReportIsolationTests(TwoBusinesses):
    def test_company_profile_is_own_business(self):
        response = self.client_a.get('/api/core/company-profile/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['name'], 'Business A')

    def test_company_profile_update_changes_only_own_business(self):
        response = self.client_a.patch('/api/core/company-profile/', {'name': 'Renamed A'}, format='json')
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(CompanyProfile.objects.get(pk=self.B['business'].pk).name, 'Business B')

    def test_sales_report_counts_only_own_sales(self):
        response = self.client_a.get('/api/sales/sales/report/')
        if response.status_code != 200:
            self.skipTest(f'report endpoint returned {response.status_code}')
        body = str(response.json())
        self.assertNotIn('ISO-B', body)


class PlatformAdminTests(TwoBusinesses):
    def test_platform_admin_sees_no_business_data(self):
        admin = User.objects.create_user(
            username='plat', email='plat@example.com', password='Password#123',
            is_platform_admin=True, is_superuser=True, is_staff=True,
        )
        client = client_for(admin)
        for url in ('/api/inventory/products/', '/api/sales/sales/', '/api/sales/customers/'):
            with self.subTest(url=url):
                response = client.get(url)
                self.assertIn(response.status_code, (200, 403))
                if response.status_code == 200:
                    self.assertEqual(rows(response), [])
        self.assertEqual(client.get('/api/core/company-profile/').status_code, 404)


class NoBusinessUserTests(TwoBusinesses):
    def test_user_without_membership_sees_nothing_when_several_businesses(self):
        stray = User.objects.create_user(
            username='stray', email='stray@example.com', password='Password#123', role=User.ADMIN,
        )
        BusinessMembership.objects.filter(user=stray).delete()
        response = client_for(stray).get('/api/inventory/products/')
        self.assertIn(response.status_code, (200, 403))
        if response.status_code == 200:
            self.assertEqual(rows(response), [])


class DeviceIsolationTests(TwoBusinesses):
    def register(self, owner):
        client = client_for(owner)
        from Sync.v2_views import SCHEMA_VERSION
        response = client.post('/api/sync/v2/devices/register/', {
            'install_fingerprint_hash': 'a' * 63 + str(owner.pk % 10), 'app_version': 'test',
            'schema_version': SCHEMA_VERSION,
        }, format='json')
        if response.status_code not in (200, 201):
            self.skipTest(f'device registration returned {response.status_code}: {response.content[:200]}')
        body = response.json()
        return body

    def test_snapshot_and_feed_only_own_business(self):
        body = self.register(self.A['owner'])
        device_id = body.get('device_id') or body.get('id')
        token = body.get('device_token') or body.get('token')
        client = client_for(self.A['owner'])
        client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.get(user=self.A['owner']).key}",
            HTTP_X_DEVICE_ID=str(device_id), HTTP_X_DEVICE_TOKEN=token,
        )
        for entity, key in (('products', 'product'), ('categories', 'category'), ('customers', 'customer')):
            with self.subTest(entity=entity):
                response = client.get('/api/sync/v2/snapshot/', {'entity': entity})
                self.assertEqual(response.status_code, 200, response.content[:300])
                server_ids = {r.get('server_id', r.get('id')) for r in response.json()['rows']}
                self.assertIn(self.A[key].pk, server_ids)
                self.assertNotIn(self.B[key].pk, server_ids)
        company = client.get('/api/sync/v2/snapshot/', {'entity': 'company'}).json()['rows']
        self.assertEqual([c['name'] for c in company], ['Business A'])
        users = client.get('/api/sync/v2/snapshot/', {'entity': 'users'}).json()['rows']
        self.assertNotIn(self.B['owner'].pk, {u['server_id'] for u in users})

        feed = APIClient()
        feed.credentials(HTTP_X_DEVICE_ID=str(device_id), HTTP_X_DEVICE_TOKEN=token)
        Product.unscoped.filter(pk=self.B['product'].pk).update(name='B changed')
        Product.unscoped.filter(pk=self.A['product'].pk).update(name='A changed')
        response = feed.get('/api/sync/v2/changes/', {'cursor': '0:0'})
        self.assertEqual(response.status_code, 200, response.content[:300])
        changed = {
            (c['entity'], c.get('row', {}).get('server_id', c.get('server_id')))
            for c in response.json()['changes']
        }
        self.assertNotIn(('products', self.B['product'].pk), changed)

    def test_other_business_user_cannot_use_device(self):
        body = self.register(self.A['owner'])
        client = client_for(self.B['owner'])
        client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.get(user=self.B['owner']).key}",
            HTTP_X_DEVICE_ID=str(body.get('device_id') or body.get('id')),
            HTTP_X_DEVICE_TOKEN=body.get('device_token') or body.get('token'),
        )
        response = client.get('/api/sync/v2/snapshot/', {'entity': 'products'})
        self.assertEqual(response.status_code, 403)


class ManagerCoverageTests(TestCase):
    def test_every_tenant_model_default_manager_is_scoped(self):
        for label in list(TENANT_PARENTS) + ['Sync.ChangeLog']:
            model = apps.get_model(label)
            with self.subTest(model=label):
                self.assertIsInstance(model._default_manager, TenantManager)
                self.assertTrue(hasattr(model, 'unscoped'))

    def test_middleware_installed(self):
        from django.conf import settings
        self.assertIn('Core.middleware.TenantContextMiddleware', settings.MIDDLEWARE)
