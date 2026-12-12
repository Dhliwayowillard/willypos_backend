"""Several products adjusted at once, all or nothing (phone test 2026-12-10)."""
from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from Accounts.models import User
from Core.models import Branch
from Inventory.models import Category, Location, Product, Stock, StockAdjustment

URL = '/api/inventory/adjustments/batch/'


class BatchAdjustmentTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(
            username='mgr', email='mgr@example.com', password='secret123',
            first_name='M', last_name='G', role=User.MANAGER,
        )
        self.branch = Branch.objects.create(name='Main', code='MAIN', created_by=self.manager,
                                            updated_by=self.manager)
        self.manager.branch = self.branch
        self.manager.save(update_fields=['branch'])
        category = Category.objects.create(name='Tools', created_by=self.manager, updated_by=self.manager)
        self.location = Location.objects.create(branch=self.branch, name='Shelf', created_by=self.manager,
                                                updated_by=self.manager)
        self.products = []
        for i, qty in enumerate((10, 5, 0)):
            product = Product.objects.create(
                name=f'Item {i}', category=category, cost_price=Decimal('1.00'),
                selling_price=Decimal('2.00'), reorder_level=1, created_by=self.manager, updated_by=self.manager,
            )
            Stock.objects.create(product=product, location=self.location, quantity=qty, reserved_quantity=0)
            self.products.append(product)
        self.client = APIClient()
        self.client.force_authenticate(self.manager)

    def _qty(self, product):
        return Stock.objects.get(product=product, location=self.location).quantity

    def test_all_lines_are_saved_with_the_shared_reason(self):
        body = {'reason': 'Stock count', 'reference': 'CNT-1', 'items': [
            {'product': self.products[0].pk, 'quantity_after': 8},
            {'product': self.products[1].pk, 'quantity_after': 7},
            {'product': self.products[2].pk, 'quantity_after': 3},
        ]}
        response = self.client.post(URL, body, format='json')
        self.assertEqual(response.status_code, 201, response.content[:400])
        self.assertEqual(response.json()['count'], 3)
        self.assertEqual([self._qty(p) for p in self.products], [8, 7, 3])
        self.assertEqual(set(StockAdjustment.objects.values_list('reason', flat=True)), {'Stock count'})

    def test_one_bad_line_saves_nothing_and_names_the_line(self):
        body = {'reason': 'Stock count', 'items': [
            {'product': self.products[0].pk, 'quantity_after': 8},
            {'product': self.products[1].pk, 'quantity_after': 5},  # unchanged: refused
        ]}
        response = self.client.post(URL, body, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('1', response.json()['items'])
        self.assertEqual([self._qty(p) for p in self.products], [10, 5, 0])
        self.assertFalse(StockAdjustment.objects.exists())

    def test_empty_duplicate_and_missing_reason_are_refused(self):
        p = self.products[0].pk
        self.assertEqual(self.client.post(URL, {'reason': 'x', 'items': []}, format='json').status_code, 400)
        dup = {'reason': 'x', 'items': [{'product': p, 'quantity_after': 1}, {'product': p, 'quantity_after': 2}]}
        self.assertEqual(self.client.post(URL, dup, format='json').status_code, 400)
        no_reason = {'items': [{'product': p, 'quantity_after': 1}]}
        self.assertEqual(self.client.post(URL, no_reason, format='json').status_code, 400)
        self.assertEqual(self._qty(self.products[0]), 10)

    def test_cashier_cannot_adjust(self):
        cashier = User.objects.create_user(
            username='till', email='till@example.com', password='secret123',
            first_name='T', last_name='L', role=User.CASHIER, branch=self.branch,
        )
        client = APIClient()
        client.force_authenticate(cashier)
        body = {'reason': 'x', 'items': [{'product': self.products[0].pk, 'quantity_after': 1}]}
        self.assertEqual(client.post(URL, body, format='json').status_code, 403)
        self.assertEqual(self._qty(self.products[0]), 10)
