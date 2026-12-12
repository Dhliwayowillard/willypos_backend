"""
Phase 7 exit test: reports reconcile per business.

Business A has three sales (2.00 + 3.00 + 5.00 = 10.00); business B has one
sale of 999.00. Every report A can open shows A's numbers and nothing of B's.
"""
from decimal import Decimal

from django.test import override_settings
from django.utils import timezone

from Core.tenancy import business_context
from Core.test_phase2_isolation import TwoBusinesses, audit, client_for
from Sales.models import Sale, SaleItem


def _amounts(body):
    return str(body)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class ReportReconciliationTests(TwoBusinesses):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for tag, prices in (('A', ('3.00', '5.00')), ('B', ('997.00',))):
            d = cls.data[tag]
            with business_context(d['business'].pk):
                for i, price in enumerate(prices):
                    sale = Sale.objects.create(
                        reference=f'REP-{tag}-{i}', branch=d['branch'], sold_by=d['owner'],
                        amount_received=Decimal(price), **audit(d['owner']),
                    )
                    SaleItem.objects.create(sale=sale, product=d['product'], quantity=1,
                                            unit_price=Decimal(price))
        # Reports count completed sales: A: 2 + 3 + 5 = 10.00 in 3 sales; B: 2 + 997 = 999.00 in 2 sales.
        Sale.unscoped.filter(reference__startswith='REP-').update(status='COMPLETED')
        Sale.unscoped.filter(reference__in=['ISO-A', 'ISO-B']).update(status='COMPLETED')

    def setUp(self):
        self.client_a = client_for(self.A['owner'])
        self.client_b = client_for(self.B['owner'])
        self.today = timezone.localdate().isoformat()

    def report(self, client):
        response = client.get('/api/sales/sales/report/', {'start_date': self.today, 'end_date': self.today})
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()

    def test_sales_report_totals_are_per_business(self):
        a, b = self.report(self.client_a), self.report(self.client_b)
        self.assertEqual((Decimal(str(a['summary']['gross_sales'])), a['summary']['transactions']),
                         (Decimal('10.00'), 3), a['summary'])
        self.assertEqual((Decimal(str(b['summary']['gross_sales'])), b['summary']['transactions']),
                         (Decimal('999.00'), 2), b['summary'])
        self.assertNotIn('REP-B', _amounts(a))
        self.assertNotIn('REP-A', _amounts(b))

    def test_daily_report_and_summaries_show_only_own_sales(self):
        for path in ('/api/sales/sales/daily-report/', '/api/sales/sales/today/', '/api/sales/sales/summary/'):
            response = self.client_a.get(path, {'date': self.today, 'start_date': self.today,
                                                'end_date': self.today})
            self.assertEqual(response.status_code, 200, (path, response.content[:300]))
            body = _amounts(response.json())
            self.assertNotIn('REP-B', body, path)
            self.assertNotIn('ISO-B', body, path)
            self.assertNotIn('997', body, path)
            self.assertNotIn('999', body, path)

    def test_sales_list_count_is_per_business(self):
        response = self.client_a.get('/api/sales/sales/', {'limit': 100})
        rows = response.json()
        rows = rows.get('results', rows) if isinstance(rows, dict) else rows
        self.assertEqual(sorted(r['reference'] for r in rows), ['ISO-A', 'REP-A-0', 'REP-A-1'])
