"""Purchase list date filter: whole days, both ends included (phone test 2026-12-11)."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Accounts.models import User
from Core.models import Branch
from Inventory.models import Purchase, Supplier

URL = '/api/inventory/purchases/'


class PurchaseDateFilterTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='boss', email='boss@example.com', password='secret123',
            first_name='B', last_name='S', role=User.ADMIN,
        )
        branch = Branch.objects.create(name='Main', code='MAIN', created_by=self.admin, updated_by=self.admin)
        supplier = Supplier.objects.create(name='Acme', email='a@example.com', phone='1',
                                           created_by=self.admin, updated_by=self.admin)

        def purchase(days_ago):
            p = Purchase.objects.create(supplier=supplier, branch=branch, created_by=self.admin,
                                        updated_by=self.admin)
            Purchase.objects.filter(pk=p.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
            return p.pk

        self.today, self.three_days, self.ten_days = purchase(0), purchase(3), purchase(10)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def ids(self, **params):
        response = self.client.get(URL, params)
        self.assertEqual(response.status_code, 200, response.content[:300])
        body = response.json()
        rows = body['results'] if isinstance(body, dict) else body
        return {r['id'] for r in rows}

    def day(self, days_ago):
        return (timezone.now() - timedelta(days=days_ago)).date().isoformat()

    def test_today_includes_todays_purchases(self):
        self.assertEqual(self.ids(start_date=self.day(0), end_date=self.day(0)), {self.today})

    def test_range_includes_both_end_days(self):
        self.assertEqual(self.ids(start_date=self.day(3), end_date=self.day(0)), {self.today, self.three_days})
        self.assertEqual(self.ids(start_date=self.day(10), end_date=self.day(3)), {self.three_days, self.ten_days})

    def test_no_dates_lists_all(self):
        self.assertEqual(self.ids(), {self.today, self.three_days, self.ten_days})
