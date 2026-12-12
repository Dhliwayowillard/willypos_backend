"""Stage 8: offline sales show up in the server's reports only once uploaded,
on the day they were made, and the device can reconcile against the server."""
import uuid
from decimal import Decimal

from rest_framework.test import APIClient

from Sales.models import Sale
from Sync.test_v2_upload import UploadBase

RECONCILE = '/api/sync/v2/reconcile/'
DAILY = '/api/sales/sales/daily-report/'
REPORT = '/api/sales/sales/report/'
DAY = '2026-06-01'


class ReportsAfterSyncTests(UploadBase):
    def manager_api(self):
        c = APIClient()
        c.force_authenticate(self.manager)
        return c

    def daily(self, day=DAY):
        r = self.manager_api().get(DAILY, {'date': day})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_sale_is_not_in_reports_until_uploaded(self):
        op = self.sale_op(qty=2, unit_cents=1050)
        # Built on the phone, not uploaded yet: the server knows nothing.
        body = self.daily()
        self.assertEqual(body['summary']['transactions'], 0)
        self.assertEqual(body['results'], [])

        res = self.upload(op).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED')
        body = self.daily()
        self.assertEqual(body['summary']['transactions'], 1)
        self.assertEqual(Decimal(body['summary']['net_sales']), Decimal('21.00'))
        self.assertEqual([row['reference'] for row in body['results']], [res['result']['reference']])
        self.assertEqual(body['payment_breakdown'][0]['method'], 'CASH')

    def test_sale_is_reported_on_the_day_it_was_made(self):
        op = self.sale_op()
        op['payload']['sale']['occurred_at'] = '2026-05-20T23:59:00.000Z'
        self.assertEqual(self.upload(op).json()['results'][0]['status'], 'ACKED')
        self.assertEqual(self.daily('2026-05-20')['summary']['transactions'], 1)
        self.assertEqual(self.daily('2026-05-21')['summary']['transactions'], 0)
        self.assertEqual(self.daily(DAY)['summary']['transactions'], 0)

    def test_sales_report_includes_uploaded_sales(self):
        self.upload(self.sale_op(qty=1, unit_cents=1050), self.sale_op(qty=3, unit_cents=1000))
        r = self.manager_api().get(REPORT, {'start_date': DAY, 'end_date': DAY})
        self.assertEqual(r.status_code, 200, r.content)
        summary = r.json()['summary']
        self.assertEqual(summary['transactions'], 2)
        self.assertEqual(Decimal(summary['net_sales']), Decimal('40.50'))

    def test_lost_reply_and_retries_never_double_count(self):
        # The phone uploads, the reply is lost, the app restarts and uploads
        # again (same operation, then the same sale under a new operation id).
        op = self.sale_op(qty=2, unit_cents=1050)
        self.upload(op)
        self.upload(op)
        self.upload(dict(op, op_id=str(uuid.uuid4())))

        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(self.stock().quantity, 5)
        self.assertEqual(self.daily()['summary']['transactions'], 1)
        self.assertEqual(Decimal(self.daily()['summary']['net_sales']), Decimal('21.00'))
        body = self.api().get(RECONCILE, {'date': DAY}).json()
        self.assertEqual((body['count'], body['total_cents']), (1, 2100))

    def test_rejected_sale_never_reaches_reports(self):
        bad = self.sale_op(total_cents=1050)
        bad['payload']['items'][0]['quantity'] = 0  # malformed: quarantined
        self.assertEqual(self.upload(bad).json()['results'][0]['status'], 'QUARANTINED')
        self.assertEqual(self.daily()['summary']['transactions'], 0)
        self.assertEqual(Sale.objects.count(), 0)


class ReconcileTests(UploadBase):
    def get(self, params=None, **kw):
        return self.api(**kw).get(RECONCILE, params or {'date': DAY})

    def test_requires_device_credentials(self):
        self.assertEqual(APIClient().get(RECONCILE, {'date': DAY}).status_code, 401)
        self.assertEqual(self.get(token='wrong').status_code, 401)

    def test_lists_this_devices_sales_with_totals(self):
        a = self.sale_op(qty=2, unit_cents=1050)
        b = self.sale_op(qty=1, unit_cents=1050, method='CARD')
        self.upload(a, b)
        body = self.get().json()
        self.assertEqual(body['device_code'], self.code)
        self.assertEqual(body['count'], 2)
        self.assertEqual(body['total_cents'], 3150)
        self.assertEqual(
            [(s['receipt_no'], s['total_cents'], s['payment_method'], s['status']) for s in body['sales']],
            [
                (a['payload']['sale']['receipt_no'], 2100, 'CASH', 'COMPLETED'),
                (b['payload']['sale']['receipt_no'], 1050, 'CARD', 'COMPLETED'),
            ],
        )
        self.assertEqual(body['sales'][0]['client_id'], a['payload']['sale']['id'])
        self.assertFalse(body['truncated'])

    def test_other_days_and_other_sources_are_left_out(self):
        same_day = self.sale_op()
        later = self.sale_op()
        later['payload']['sale']['occurred_at'] = '2026-06-03T10:00:00.000Z'
        self.upload(same_day, later)
        # A sale made on the server's own web app is not this device's.
        web = Sale.objects.create(
            reference='WEB-1', sold_by=self.cashier, branch=self.branch,
            status=Sale.COMPLETED, payment_method='CASH', created_by=self.cashier, updated_by=self.cashier,
        )
        Sale.objects.filter(pk=web.pk).update(created_at='2026-06-01T09:00:00Z')

        day = self.get({'date': DAY}).json()
        self.assertEqual(day['count'], 1)
        self.assertEqual([s['receipt_no'] for s in day['sales']], [f'SALE-{self.code}-000001'])
        span = self.get({'start_date': DAY, 'end_date': '2026-06-03'}).json()
        self.assertEqual(span['count'], 2)
        self.assertEqual(self.get({'date': '2026-06-02'}).json()['count'], 0)

    def test_cancelled_sale_is_listed_but_not_counted(self):
        res = self.upload(self.sale_op(qty=2, unit_cents=1050)).json()['results'][0]
        Sale.objects.filter(pk=res['result']['server_id']).update(status=Sale.CANCELLED)
        body = self.get().json()
        self.assertEqual(body['count'], 0)
        self.assertEqual(body['total_cents'], 0)
        self.assertEqual(body['sales'][0]['status'], 'CANCELLED')

    def test_bad_dates_are_refused(self):
        for params in (
            {'date': 'yesterday'},
            {'start_date': '2026-06-05', 'end_date': '2026-06-01'},
            {'start_date': '2026-01-01', 'end_date': '2026-03-01'},
        ):
            r = self.get(params)
            self.assertEqual(r.status_code, 400, params)
            self.assertEqual(r.json()['code'], 'bad_date')
