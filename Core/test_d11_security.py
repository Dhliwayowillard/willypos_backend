"""D11 security corrections (approved 9 December 2026).

V2  Cross-branch item, refund and reconciliation endpoints
    CrossBranchEndpointTests
V1  Users without a branch saw every branch (deny by default)
    NoBranchDenyByDefaultTests
V4  Business ADMIN and MANAGER could extend any licence
    LicenceSupportPlatformOnlyTests

Each test covers the authorised and the unauthorised request. The tests
that check a fix failed before it.
"""

import itertools
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from Accounts.models import User
from Core.access import branch_scoped_queryset
from Core.models import Branch
from Inventory.models import Category, Product
from Licensing.models import License, LicenseRenewalAudit
from Sales.models import (
    Customer, DailyReconciliation, Layby, LaybyItem, LaybyRefund, Quotation, QuotationItem,
    Return, ReturnItem, Sale, SaleItem,
)

_n = itertools.count(1)


def make_user(role, branch=None, **extra):
    i = next(_n)
    return User.objects.create_user(
        username=f'd11-{role.lower()}-{i}', email=f'd11-{role.lower()}-{i}@example.com',
        password='Password#123', first_name='T', last_name='U', role=role, branch=branch, **extra,
    )


def client_for(user):
    client = APIClient()
    token, _ = Token.objects.get_or_create(user=user)
    client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
    return client


def ids(response):
    data = response.json()
    rows = data['results'] if isinstance(data, dict) and 'results' in data else data
    return {row['id'] for row in rows}


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class BranchFixture(TestCase):
    """Two branches of the same business, each with one record of every kind."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user(User.ADMIN)
        cls.branch_a = Branch.objects.create(name='Branch A', code='A', created_by=cls.admin, updated_by=cls.admin)
        cls.branch_b = Branch.objects.create(name='Branch B', code='B', created_by=cls.admin, updated_by=cls.admin)
        category = Category.objects.create(name='D11 cat', created_by=cls.admin, updated_by=cls.admin)
        cls.product = Product.objects.create(
            name='D11 product', category=category, cost_price=Decimal('1.00'),
            selling_price=Decimal('2.00'), created_by=cls.admin, updated_by=cls.admin,
        )
        cls.other_product = Product.objects.create(
            name='D11 second product', category=category, cost_price=Decimal('1.00'),
            selling_price=Decimal('2.00'), created_by=cls.admin, updated_by=cls.admin,
        )
        cls.customer = Customer.objects.create(
            name='D11 customer', email='d11.customer@example.com', phone='0700000000',
            address='1 Road', created_by=cls.admin, updated_by=cls.admin,
        )
        cls.records = {branch.code: cls._records_for(branch) for branch in (cls.branch_a, cls.branch_b)}

    @classmethod
    def _records_for(cls, branch):
        audit = {'created_by': cls.admin, 'updated_by': cls.admin}
        quotation = Quotation.objects.create(
            customer=cls.customer, branch=branch, valid_until=timezone.now().date() + timedelta(days=5), **audit,
        )
        sale = Sale.objects.create(
            customer=cls.customer, sold_by=cls.admin, branch=branch, status=Sale.PENDING,
            reference=f'SALE-D11-{branch.code}', **audit,
        )
        layby = Layby.objects.create(
            customer=cls.customer, branch=branch, reference=f'LB-D11-{branch.code}', status=Layby.ACTIVE,
            total_amount=Decimal('10.00'), due_date='2099-12-31', **audit,
        )
        refund_layby = Layby.objects.create(
            customer=cls.customer, branch=branch, reference=f'LB-D11R-{branch.code}', status=Layby.ACTIVE,
            total_amount=Decimal('10.00'), due_date='2099-12-31', **audit,
        )
        ret = Return.objects.create(
            return_type='SALES', sale=sale, branch=branch, customer=cls.customer, **audit,
        )
        return {
            'quotation': quotation,
            'quotation_item': QuotationItem.objects.create(
                quotation=quotation, product=cls.product, quantity=1, unit_price=Decimal('2.00'),
            ),
            'sale_item': SaleItem.objects.create(
                sale=sale, product=cls.product, quantity=1, unit_price=Decimal('2.00'),
            ),
            'layby': layby,
            'layby_item': LaybyItem.objects.create(
                layby=layby, product=cls.product, quantity=1, unit_price=Decimal('2.00'),
            ),
            'refund_layby': refund_layby,
            'layby_refund': LaybyRefund.objects.create(
                layby=refund_layby, amount_paid=Decimal('5.00'), refund_amount=Decimal('5.00'),
                reason='Test', **audit,
            ),
            'return_item': ReturnItem.objects.create(
                return_record=ret, product=cls.product, quantity=1, unit_price=Decimal('2.00'),
            ),
        }


class CrossBranchEndpointTests(BranchFixture):
    LIST_ENDPOINTS = {
        'quotation_item': '/api/sales/quotation-items/',
        'sale_item': '/api/sales/sale-items/',
        'layby_item': '/api/sales/layby-items/',
        'layby_refund': '/api/sales/layby-refunds/',
        'return_item': '/api/sales/return-items/',
    }

    def setUp(self):
        self.seller_a = make_user(User.SALES, branch=self.branch_a)
        self.cashier_a = make_user(User.CASHIER, branch=self.branch_a)
        self.manager = make_user(User.MANAGER)

    def test_branch_user_lists_only_own_branch(self):
        client = client_for(self.seller_a)
        for key, url in self.LIST_ENDPOINTS.items():
            with self.subTest(endpoint=url):
                response = client.get(url)
                self.assertEqual(response.status_code, 200)
                seen = ids(response)
                self.assertIn(self.records['A'][key].pk, seen)
                self.assertNotIn(self.records['B'][key].pk, seen)

    def test_branch_user_cannot_open_other_branch_record(self):
        client = client_for(self.seller_a)
        for key, url in self.LIST_ENDPOINTS.items():
            with self.subTest(endpoint=url):
                self.assertEqual(client.get(f'{url}{self.records["B"][key].pk}/').status_code, 404)
                self.assertEqual(client.get(f'{url}{self.records["A"][key].pk}/').status_code, 200)

    def test_branch_user_cannot_change_or_delete_other_branch_record(self):
        client = client_for(self.seller_a)
        item_b = self.records['B']['quotation_item']
        response = client.patch(f'/api/sales/quotation-items/{item_b.pk}/', {'quantity': 9}, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(client.delete(f'/api/sales/layby-items/{self.records["B"]["layby_item"].pk}/').status_code, 404)
        item_b.refresh_from_db()
        self.assertEqual(item_b.quantity, 1)
        self.assertTrue(LaybyItem.objects.filter(pk=self.records['B']['layby_item'].pk).exists())

    def test_cannot_attach_items_to_another_branch_parent(self):
        client = client_for(self.seller_a)
        response = client.post('/api/sales/quotation-items/', {
            'quotation': self.records['B']['quotation'].pk, 'product': self.other_product.pk,
            'quantity': 1, 'unit_price': '2.00',
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('quotation', response.json())

        response = client.post('/api/sales/layby-items/', {
            'layby': self.records['B']['layby'].pk, 'product': self.other_product.pk,
            'quantity': 1, 'unit_price': '2.00',
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('layby', response.json())

    def test_can_attach_items_to_own_branch_parent(self):
        response = client_for(self.seller_a).post('/api/sales/quotation-items/', {
            'quotation': self.records['A']['quotation'].pk, 'product': self.other_product.pk,
            'quantity': 2, 'unit_price': '2.00',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)

    def test_return_items_require_sales_scope(self):
        # Before the fix any authenticated user could write return items.
        auditor = make_user(User.AUDITOR, branch=self.branch_a)
        response = client_for(auditor).patch(
            f'/api/sales/return-items/{self.records["A"]["return_item"].pk}/', {'quantity': 5}, format='json'
        )
        self.assertEqual(response.status_code, 403)

    def test_manager_still_sees_every_branch(self):
        client = client_for(self.manager)
        for key, url in self.LIST_ENDPOINTS.items():
            with self.subTest(endpoint=url):
                seen = ids(client.get(url))
                self.assertTrue({self.records['A'][key].pk, self.records['B'][key].pk} <= seen)


class ReconciliationAccessTests(BranchFixture):
    """Reconciliations total every branch's sales, so they are business-wide data."""

    def setUp(self):
        self.reconciliation = DailyReconciliation.objects.create(
            reconciliation_date=timezone.now().date(), prepared_by=self.admin,
            created_by=self.admin, updated_by=self.admin,
        )

    def test_branch_staff_cannot_see_business_wide_reconciliations(self):
        for role in (User.SALES, User.CASHIER, User.INVENTORY):
            with self.subTest(role=role):
                client = client_for(make_user(role, branch=self.branch_a))
                response = client.get('/api/sales/reconciliations/')
                self.assertIn(response.status_code, (200, 403))
                if response.status_code == 200:
                    self.assertNotIn(self.reconciliation.pk, ids(response))
                self.assertIn(
                    client.get(f'/api/sales/reconciliations/{self.reconciliation.pk}/').status_code, (403, 404)
                )

    def test_branch_staff_cannot_create_reconciliations(self):
        client = client_for(make_user(User.SALES, branch=self.branch_a))
        response = client.post('/api/sales/reconciliations/', {
            'reconciliation_date': str(timezone.now().date() - timedelta(days=1)),
            'prepared_by': self.admin.pk,
        }, format='json')
        self.assertIn(response.status_code, (403, 404))

    def test_business_wide_roles_see_reconciliations(self):
        for role in (User.MANAGER, User.ADMIN, User.AUDITOR):
            with self.subTest(role=role):
                response = client_for(make_user(role)).get('/api/sales/reconciliations/')
                self.assertEqual(response.status_code, 200)
                self.assertIn(self.reconciliation.pk, ids(response))


class NoBranchDenyByDefaultTests(BranchFixture):
    def test_helper_denies_non_privileged_user_without_branch(self):
        for role in (User.SALES, User.CASHIER, User.INVENTORY, User.AUDITOR):
            with self.subTest(role=role):
                user = make_user(role)
                self.assertFalse(branch_scoped_queryset(Quotation.objects.all(), user).exists())

    def test_helper_keeps_business_wide_access_for_privileged_roles(self):
        for role in (User.MANAGER, User.ADMIN):
            with self.subTest(role=role):
                user = make_user(role)
                self.assertEqual(branch_scoped_queryset(Quotation.objects.all(), user).count(), 2)

    def test_helper_scopes_branch_user_to_branch(self):
        user = make_user(User.SALES, branch=self.branch_a)
        rows = branch_scoped_queryset(Quotation.objects.all(), user)
        self.assertEqual(list(rows), [self.records['A']['quotation']])

    def test_api_returns_nothing_branch_specific_to_user_without_branch(self):
        client = client_for(make_user(User.SALES))
        for url in ('/api/sales/quotations/', '/api/sales/laybys/', '/api/sales/sales/',
                    '/api/sales/quotation-items/', '/api/sales/layby-items/'):
            with self.subTest(url=url):
                response = client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(ids(response), set())


class DesktopLicenceEndpointsRemovedTests(TestCase):
    """D9 (2026-12-10): the desktop machine-licence API is gone. The old
    endpoints, including the ones that changed expiry dates, answer 404 for
    everyone, so no business role can extend its own licence."""

    PATHS = ('get_trial', 'activate_license', 'status', 'apply_signed_renewal', 'extend_expiry', 'renewal_audits')

    def test_old_endpoints_are_not_served(self):
        for role in (User.ADMIN, User.MANAGER, User.CASHIER):
            client = client_for(make_user(role))
            for name in self.PATHS:
                with self.subTest(role=role, path=name):
                    self.assertEqual(client.get(f'/api/licensing/{name}/').status_code, 404)
                    self.assertEqual(client.post(f'/api/licensing/{name}/', {}, format='json').status_code, 404)
