"""Dashboard figures from the server (phone test 2026-12-10)."""
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Accounts.models import User
from Core.models import Branch
from Inventory.models import Category, Location, Product, Purchase, PurchaseItem, Stock, Supplier
from Sales.models import Sale, SaleItem

URL = '/api/inventory/dashboard/'


class DashboardTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='boss', email='boss@example.com', password='secret123',
            first_name='B', last_name='S', role=User.ADMIN,
        )
        self.branch = Branch.objects.create(name='Main', code='MAIN', created_by=self.admin, updated_by=self.admin)
        self.location = Location.objects.create(branch=self.branch, name='Shelf', created_by=self.admin,
                                                updated_by=self.admin)
        category = Category.objects.create(name='Tools', created_by=self.admin, updated_by=self.admin)

        def product(name, cost, price, qty=None):
            p = Product.objects.create(name=name, category=category, cost_price=Decimal(cost),
                                       selling_price=Decimal(price), reorder_level=1,
                                       created_by=self.admin, updated_by=self.admin)
            if qty is not None:
                Stock.objects.create(product=p, location=self.location, quantity=qty, reserved_quantity=0)
            return p

        self.hammer = product('Hammer', '4.00', '10.00', qty=5)    # cost value 20
        self.saw = product('Saw', '6.00', '15.00', qty=0)          # out of stock
        self.nails = product('Nails', '1.00', '2.00')               # never stocked: out of stock too
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def _get(self, user=None, **params):
        client = self.client
        if user is not None:
            client = APIClient()
            client.force_authenticate(user)
        response = client.get(URL, params)
        self.assertEqual(response.status_code, 200, response.content[:400])
        return response.json()

    def test_counts_and_cost_value(self):
        data = self._get()
        self.assertEqual(data['out_of_stock'], 2)   # Saw (0) and Nails (no stock record)
        self.assertEqual(data['inventory_value_cost'], '20.00')  # 5 x 4.00, not selling price
        self.assertEqual(data['suppliers'], 0)       # no fixed "1"
        Supplier.objects.create(name='Acme', email='a@example.com', phone='1', created_by=self.admin,
                                updated_by=self.admin)
        self.assertEqual(self._get()['suppliers'], 1)

    def test_sales_and_purchases_totals_per_day(self):
        sale = Sale.objects.create(reference='S-1', status=Sale.COMPLETED, payment_method='CASH',
                                   payment_status=Sale.PAID, sold_by=self.admin, created_by=self.admin,
                                   updated_by=self.admin, branch=self.branch)
        SaleItem.objects.create(sale=sale, product=self.hammer, quantity=2, unit_price=Decimal('10.00'),
                                discount_percentage=Decimal('0'))
        Sale.objects.create(reference='S-2', status=Sale.CANCELLED, payment_method='CASH',
                            payment_status=Sale.PAID, sold_by=self.admin, created_by=self.admin,
                            updated_by=self.admin, branch=self.branch)
        supplier = Supplier.objects.create(name='Acme', email='a@example.com', phone='1', created_by=self.admin,
                                           updated_by=self.admin)
        purchase = Purchase.objects.create(supplier=supplier, branch=self.branch, created_by=self.admin,
                                           updated_by=self.admin)
        PurchaseItem.objects.create(purchase=purchase, product=self.saw, quantity=3, cost_price=Decimal('6.00'))
        old = Purchase.objects.create(supplier=supplier, branch=self.branch, created_by=self.admin,
                                      updated_by=self.admin)
        PurchaseItem.objects.create(purchase=old, product=self.saw, quantity=1, cost_price=Decimal('6.00'))
        Purchase.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=3))

        today = self._get()
        self.assertEqual((today['sales_total'], today['sales_count']), ('20.00', 1))
        self.assertEqual((today['purchases_total'], today['purchases_count']), ('18.00', 1))
        self.assertEqual(len(today['series']), 1)

        start = (timezone.localdate() - timedelta(days=3)).isoformat()
        week = self._get(start=start, end=timezone.localdate().isoformat())
        self.assertEqual(week['purchases_total'], '24.00')
        self.assertEqual(len(week['series']), 4)
        self.assertEqual(week['series'][0]['purchases'], '6.00')
        self.assertEqual(week['series'][-1]['sales'], '20.00')

    def test_no_cost_value_for_users_who_cannot_see_costs(self):
        seller = User.objects.create_user(
            username='ann', email='ann@example.com', password='secret123',
            first_name='A', last_name='N', role=User.SALES, branch=self.branch,
        )
        data = self._get(user=seller)
        self.assertIsNone(data['inventory_value_cost'])

    def test_bad_period_is_refused(self):
        self.assertEqual(self.client.get(URL, {'start': 'x'}).status_code, 400)
        self.assertEqual(self.client.get(URL, {'start': '2026-01-01', 'end': '2026-12-31'}).status_code, 400)
