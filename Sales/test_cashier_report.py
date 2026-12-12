from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from Accounts.models import User
from Inventory.models import Category, Product
from Sales.models import Customer, Return, Sale, SaleItem


class CashierMonitoringReportTests(TestCase):
    """Date ranges and per-cashier performance in the detailed daily report."""

    URL = '/api/sales/sales/daily-report/'

    def setUp(self):
        def user(username, role, first):
            return User.objects.create_user(
                username=username, email=f'{username}@example.com', password='secret123',
                first_name=first, last_name='X', role=role,
            )

        self.admin = user('boss', User.ADMIN, 'Boss')
        self.ann = user('ann', User.SALES, 'Ann')
        self.bob = user('bob', User.SALES, 'Bob')
        self.manager = user('mgr', User.MANAGER, 'Mia')
        self.inventory = user('inv', User.INVENTORY, 'Ivy')
        self.auditor = user('aud', User.AUDITOR, 'Audi')
        self.till = user('till', User.CASHIER, 'Till')

        category = Category.objects.create(name='Snacks', created_by=self.admin, updated_by=self.admin)
        self.chips = Product.objects.create(
            name='Chips', category=category, cost_price=Decimal('1.00'), selling_price=Decimal('10.00'),
            reorder_level=1, created_by=self.admin, updated_by=self.admin,
        )
        self.customer = Customer.objects.create(
            name='Alice', email='alice@example.com', created_by=self.admin, updated_by=self.admin,
        )
        self.today = timezone.localdate()
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def _sale(self, reference, cashier, qty=1, unit='10.00', discount='0', *,
              status=Sale.COMPLETED, days_ago=0, method='CASH'):
        sale = Sale.objects.create(
            reference=reference, status=status, payment_method=method, payment_status=Sale.PAID,
            sold_by=cashier, created_by=self.admin, updated_by=self.admin,
        )
        SaleItem.objects.create(
            sale=sale, product=self.chips, quantity=qty,
            unit_price=Decimal(unit), discount_percentage=Decimal(discount),
        )
        if days_ago:
            Sale.objects.filter(pk=sale.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return sale

    def _refund(self, sale, amount, number='R-1', status='APPROVED', days_ago=0):
        ret = Return.objects.create(
            return_number=number, return_type='SALES', sale=sale, customer=self.customer,
            status=status, reason='Damaged', total_amount=Decimal(amount),
            refund_amount=Decimal(amount), refund_method='CASH',
            approved_at=timezone.now() - timedelta(days=days_ago),
            created_by=self.admin, updated_by=self.admin,
        )
        return ret

    def _get(self, user=None, **params):
        if user is not None:
            self.client.force_authenticate(user)
        response = self.client.get(self.URL, params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def _performance(self, data):
        return {row['cashier_name']: row for row in data['cashier_performance']}

    # -- unified list + cashier table --------------------------------------
    def test_all_cashiers_share_one_chronological_list(self):
        first = self._sale('S-1', self.ann)
        second = self._sale('S-2', self.bob)
        third = self._sale('S-3', self.ann)
        for index, sale in enumerate((first, second, third)):
            Sale.objects.filter(pk=sale.pk).update(created_at=timezone.now() - timedelta(minutes=30 - index))
        data = self._get()
        self.assertEqual([r['reference'] for r in data['results']], ['S-3', 'S-2', 'S-1'])
        self.assertEqual([r['cashier_name'] for r in data['results']], ['Ann X', 'Bob X', 'Ann X'])

    def test_cashier_rows_add_up_to_the_summary(self):
        self._sale('S-1', self.ann, qty=2, discount='10')           # 20 gross, 2 discount
        self._sale('S-2', self.ann, qty=1)
        self._sale('S-3', self.bob, qty=3)
        self._sale('S-4', self.bob, status=Sale.PENDING)
        cancelled = self._sale('S-5', self.bob, status=Sale.CANCELLED)
        self._refund(Sale.objects.get(reference='S-3'), '10.00')
        data = self._get()
        rows = self._performance(data)
        self.assertEqual(rows['Ann X']['receipts'], 2)
        self.assertEqual(rows['Ann X']['units'], 3)
        self.assertEqual(rows['Ann X']['gross'], '30.00')
        self.assertEqual(rows['Ann X']['discounts'], '2.00')
        self.assertEqual(rows['Ann X']['net'], '28.00')
        self.assertEqual(rows['Bob X']['gross'], '30.00')
        self.assertEqual(rows['Bob X']['refunds'], '10.00')
        self.assertEqual(rows['Bob X']['net'], '20.00')
        self.assertEqual((rows['Bob X']['pending'], rows['Bob X']['cancelled']), (1, 1))
        self.assertEqual(cancelled.status, Sale.CANCELLED)

        summary = data['summary']
        for field, key in (('gross', 'gross_sales'), ('discounts', 'discounts'),
                           ('refunds', 'refunds'), ('net', 'net_sales')):
            total = sum(Decimal(r[field]) for r in data['cashier_performance'])
            self.assertEqual(total, Decimal(summary[key]), field)
        self.assertEqual(sum(r['receipts'] for r in data['cashier_performance']), summary['transactions'])
        self.assertEqual(sum(r['units'] for r in data['cashier_performance']), summary['units_sold'])

    def test_refund_is_credited_to_the_original_cashier(self):
        sale = self._sale('S-1', self.ann, qty=2)
        self._refund(sale, '20.00')
        rows = self._performance(self._get())
        self.assertEqual(rows['Ann X']['refunds'], '20.00')
        self.assertEqual(rows['Ann X']['net'], '0.00')

    def test_pending_refund_is_not_counted(self):
        sale = self._sale('S-1', self.ann)
        self._refund(sale, '10.00', status='PENDING')
        self.assertEqual(self._get()['summary']['refunds'], '0.00')

    def test_cashier_table_and_totals_cover_every_page(self):
        for index in range(6):
            self._sale(f'S-{index}', self.ann if index % 2 else self.bob)
        page = self._get(limit=2, offset=0)
        self.assertEqual(len(page['results']), 2)
        self.assertEqual(page['summary']['transactions'], 6)
        self.assertEqual(sum(r['receipts'] for r in page['cashier_performance']), 6)

    def test_cashier_filter_keeps_every_cashier_in_the_table(self):
        self._sale('S-1', self.ann)
        self._sale('S-2', self.bob)
        data = self._get(sold_by=self.ann.id)
        self.assertEqual([r['reference'] for r in data['results']], ['S-1'])
        self.assertEqual(data['summary']['transactions'], 1)
        self.assertEqual(set(self._performance(data)), {'Ann X', 'Bob X'})

    def test_historical_prices_survive_a_catalogue_price_change(self):
        self._sale('S-1', self.ann, unit='8.00')
        Product.objects.filter(pk=self.chips.pk).update(selling_price=Decimal('50.00'))
        data = self._get()
        self.assertEqual(data['results'][0]['items'][0]['unit_price'], '8.00')
        self.assertEqual(self._performance(data)['Ann X']['gross'], '8.00')

    # -- date ranges -------------------------------------------------------
    def test_range_covers_all_days_and_excludes_outside(self):
        self._sale('TODAY', self.ann)
        self._sale('D2', self.bob, days_ago=2)
        self._sale('D5', self.ann, days_ago=5)
        start = (self.today - timedelta(days=3)).isoformat()
        data = self._get(start_date=start, end_date=self.today.isoformat())
        self.assertEqual(data['start_date'], start)
        self.assertEqual(data['end_date'], self.today.isoformat())
        self.assertEqual({r['reference'] for r in data['results']}, {'TODAY', 'D2'})
        self.assertEqual(data['summary']['transactions'], 2)

    def test_yesterday_and_single_date_still_work(self):
        self._sale('TODAY', self.ann)
        self._sale('YEST', self.ann, days_ago=1)
        yesterday = (self.today - timedelta(days=1)).isoformat()
        self.assertEqual([r['reference'] for r in self._get(date=yesterday)['results']], ['YEST'])
        data = self._get(start_date=yesterday, end_date=yesterday)
        self.assertEqual([r['reference'] for r in data['results']], ['YEST'])
        self.assertEqual(self._get()['date'], self.today.isoformat())

    def test_range_with_no_sales_is_empty_not_an_error(self):
        far = (self.today - timedelta(days=30)).isoformat()
        data = self._get(start_date=far, end_date=far)
        self.assertEqual(data['count'], 0)
        self.assertEqual(data['summary']['net_sales'], '0.00')
        self.assertEqual(data['cashier_performance'], [])

    def test_refund_dated_in_range_but_sale_outside_is_counted_in_range(self):
        old = self._sale('OLD', self.ann, days_ago=10)
        self._refund(old, '10.00', days_ago=0)
        data = self._get()
        self.assertEqual(data['summary']['refunds'], '10.00')
        self.assertEqual(self._performance(data)['Ann X']['refunds'], '10.00')

    def test_invalid_ranges_rejected(self):
        today = self.today.isoformat()
        past = (self.today - timedelta(days=1)).isoformat()
        for params in (
            {'start_date': today, 'end_date': past},
            {'start_date': '01-01-2026', 'end_date': today},
            {'start_date': (self.today - timedelta(days=200)).isoformat(), 'end_date': today},
        ):
            self.assertEqual(self.client.get(self.URL, params).status_code, 400, params)

    def test_filters_work_across_a_range(self):
        self._sale('A', self.ann, days_ago=1, method='CARD')
        self._sale('B', self.bob, days_ago=2)
        start = (self.today - timedelta(days=3)).isoformat()
        data = self._get(start_date=start, end_date=self.today.isoformat(), payment_method='CARD')
        self.assertEqual([r['reference'] for r in data['results']], ['A'])
        self.assertEqual(self._get(start_date=start, end_date=self.today.isoformat(), search='B')['count'], 1)

    # -- access ------------------------------------------------------------
    def test_roles_with_sales_report_read_access_can_see_cashier_performance(self):
        # Since D11 a user who is not ADMIN or MANAGER sees only their own
        # branch, and nothing when they have no branch, so the branch-bound
        # roles and the sale share one branch here.
        from Core.models import Branch
        branch = Branch.objects.create(name='Main', code='MAIN', created_by=self.admin, updated_by=self.admin)
        for member in (self.inventory, self.auditor, self.ann):
            member.branch = branch
            member.save(update_fields=['branch'])
        sale = self._sale('S-1', self.ann)
        Sale.objects.filter(pk=sale.pk).update(branch=branch)
        for user in (self.admin, self.manager, self.inventory, self.auditor, self.ann):
            data = self._get(user=user)
            self.assertEqual(len(data['cashier_performance']), 1, user.role)

    def test_cashier_without_a_branch_is_denied(self):
        self.client.force_authenticate(self.till)
        self.assertEqual(self.client.get(self.URL).status_code, 403)

    def test_cashier_sees_todays_report_for_their_branch_only(self):
        # Phone test 2026-12-10: a cashier needs the day's sales; only today, only their branch.
        from Core.models import Branch
        mine = Branch.objects.create(name='Main', code='MAIN', created_by=self.admin, updated_by=self.admin)
        other = Branch.objects.create(name='Other', code='OTH', created_by=self.admin, updated_by=self.admin)
        self.till.branch = mine
        self.till.save(update_fields=['branch'])
        today = self._sale('S-TODAY', self.ann)
        old = self._sale('S-OLD', self.ann, days_ago=3)
        elsewhere = self._sale('S-ELSEWHERE', self.bob)
        Sale.objects.filter(pk__in=[today.pk, old.pk]).update(branch=mine)
        Sale.objects.filter(pk=elsewhere.pk).update(branch=other)
        data = self._get(user=self.till)
        self.assertEqual([r['reference'] for r in data['results']], ['S-TODAY'])
        # Asking for another day, a range or another branch changes nothing.
        three_days_ago = (timezone.localdate() - timedelta(days=3)).isoformat()
        for params in ({'date': three_days_ago},
                       {'start_date': three_days_ago, 'end_date': timezone.localdate().isoformat()},
                       {'branch': other.pk}):
            data = self._get(user=self.till, **params)
            self.assertEqual([r['reference'] for r in data['results']], ['S-TODAY'], params)
        self.assertNotIn('cost', str(data).lower())
        self.assertNotIn('profit', str(data).lower())

    def test_other_branch_data_is_hidden(self):
        from Core.models import Branch
        mine = Branch.objects.create(name='Main', code='MAIN', created_by=self.admin, updated_by=self.admin)
        other = Branch.objects.create(name='Other', code='OTH', created_by=self.admin, updated_by=self.admin)
        self.inventory.branch = mine
        self.inventory.save(update_fields=['branch'])
        visible = self._sale('S-MINE', self.ann)
        hidden = self._sale('S-OTHER', self.bob)
        Sale.objects.filter(pk=visible.pk).update(branch=mine)
        Sale.objects.filter(pk=hidden.pk).update(branch=other)
        data = self._get(user=self.inventory)
        self.assertEqual([r['reference'] for r in data['results']], ['S-MINE'])
        self.assertEqual(set(self._performance(data)), {'Ann X'})

    # -- volume ------------------------------------------------------------
    def test_query_count_is_constant_and_totals_are_exact_for_many_receipts(self):
        for index in range(5):
            self._sale(f'A-{index}', self.ann if index % 2 else self.bob)
        with CaptureQueriesContext(connection) as small:
            self.client.get(self.URL)
        for index in range(60):
            self._sale(f'B-{index}', self.ann if index % 2 else self.bob, days_ago=0)
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(self.URL, {'limit': 10})
        self.assertEqual(len(small), len(large))
        data = response.json()
        self.assertEqual(data['summary']['transactions'], 65)
        self.assertEqual(data['summary']['gross_sales'], '650.00')
        self.assertEqual(sum(r['receipts'] for r in data['cashier_performance']), 65)
