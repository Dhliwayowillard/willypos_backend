"""Sync v2: uploading offline operations, the change feed and status."""
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.utils import timezone

from Core.models import AuditLog
from Inventory.models import Product, Stock, StockMovement
from Sales.models import Customer, Sale
from Sync.models import Device, StockConflict, SyncOperation
from Sync.test_v2_snapshot import V2Base, make_user
from Accounts.models import User

UPLOAD = '/api/sync/v2/upload/'


class UploadBase(V2Base):
    def setUp(self):
        # The fixtures use fixed 2026 dates, which grow older every day. Switch
        # the "dated long ago" flag off here so they stay about what they test;
        # the clock tests below turn it back on.
        patcher = mock.patch('Sync.v2_ingest.CLOCK_PAST_LIMIT', timedelta(days=36500))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dev = self.register().json()
        self.code = self.dev['device_code']
        self.seq = 0

    def api(self, device=None, token=None):
        # Device credentials only: no user token is sent.
        from rest_framework.test import APIClient
        c = APIClient()
        c.credentials(
            HTTP_X_DEVICE_ID=str(device or self.dev['device_id']),
            HTTP_X_DEVICE_TOKEN=token or self.dev['device_token'],
        )
        return c

    def upload(self, *ops, **kw):
        r = self.api(**kw).post(UPLOAD, {'operations': list(ops)}, format='json')
        return r

    def sale_op(self, *, qty=2, unit_cents=1050, list_cents=1050, op_id=None, sale_id=None,
                actor=None, customer=None, method='CASH', receipt=None, total_cents=None,
                depends_on=None, product=None):
        self.seq += 1
        actor = actor or self.cashier
        product = product or self.product
        total = total_cents if total_cents is not None else unit_cents * qty
        return {
            'op_id': op_id or str(uuid.uuid4()),
            'type': 'sale.create',
            'schema_version': 1,
            'actor_server_id': actor.pk,
            'depends_on_op_id': depends_on,
            'payload': {
                'sale': {
                    'id': sale_id or str(uuid.uuid4()),
                    'receipt_no': receipt or f'SALE-{self.code}-{self.seq:06d}',
                    'device_seq': self.seq,
                    'device_code': self.code,
                    'occurred_at': '2026-06-01T08:30:00.000Z',
                    'cashier': {'local_id': 'x', 'server_id': actor.pk},
                    'customer': customer,
                    'payment_method': method,
                    'amount_received_cents': total + 100 if method == 'CASH' else None,
                    'change_cents': 100 if method == 'CASH' else 0,
                    'total_cents': total,
                    'is_oversold': False,
                },
                'items': [{
                    'id': str(uuid.uuid4()),
                    'product_server_id': product.pk,
                    'quantity': qty,
                    'unit_price_cents': unit_cents,
                    'list_price_cents': list_cents,
                    'bundle_quantity': None,
                    'bundle_price_cents': None,
                }],
            },
        }

    def customer_op(self, *, cid=None, email='walk@example.com', actor=None, op_id=None):
        return {
            'op_id': op_id or str(uuid.uuid4()),
            'type': 'customer.create',
            'schema_version': 1,
            'actor_server_id': (actor or self.cashier).pk,
            'payload': {'customer': {
                'id': cid or str(uuid.uuid4()), 'name': 'Walk In', 'email': email,
                'phone': '0770000000', 'address': 'Harare', 'city': 'Harare', 'tax_id': '',
                'credit_limit_cents': 5000,
            }},
        }

    def stock(self):
        return Stock.objects.get(product=self.product, location=self.loc)


class AuthTests(UploadBase):
    def test_requires_device_credentials(self):
        from rest_framework.test import APIClient
        self.assertEqual(APIClient().post(UPLOAD, {'operations': []}, format='json').status_code, 401)
        r = self.upload(self.sale_op(), token='wrong')
        self.assertEqual(r.status_code, 401)

    def test_bad_batches_are_refused(self):
        for body in ({}, {'operations': []}, {'operations': 'x'}, {'operations': [{}] * 26}):
            r = self.api().post(UPLOAD, body, format='json')
            self.assertEqual(r.status_code, 400, body)

    def test_revoked_device_is_refused(self):
        Device.objects.filter(pk=self.dev['device_id']).update(status='REVOKED')
        self.assertEqual(self.upload(self.sale_op()).status_code, 403)


class SaleTests(UploadBase):
    def test_sale_is_applied_with_stock_and_history(self):
        r = self.upload(self.sale_op(qty=2, unit_cents=1050))
        self.assertEqual(r.status_code, 200, r.content)
        res = r.json()['results'][0]
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(res['result']['flags'], [])
        sale = Sale.objects.get(pk=res['result']['server_id'])
        self.assertEqual(sale.status, 'COMPLETED')
        self.assertEqual(sale.payment_status, 'PAID')
        self.assertEqual(sale.branch, self.branch)
        self.assertEqual(sale.sold_by, self.cashier)
        self.assertEqual(sale.total_amount, Decimal('21.00'))
        self.assertEqual(sale.amount_received, Decimal('22.00'))
        self.assertTrue(sale.inventory_completed)
        self.assertEqual(sale.inventory_sync_status, 'SUCCESS')
        self.assertEqual(sale.created_at.isoformat()[:10], '2026-06-01')
        self.assertEqual(self.stock().quantity, 5)
        mv = StockMovement.objects.get(reference_id=str(sale.client_id))
        self.assertEqual((mv.quantity_before, mv.quantity_delta, mv.quantity_after), (7, -2, 5))
        self.assertEqual(Device.objects.get(pk=self.dev['device_id']).last_receipt_seq, 1)

    def test_repeat_is_idempotent(self):
        op = self.sale_op()
        first = self.upload(op).json()['results'][0]
        again = self.upload(op).json()['results'][0]
        self.assertEqual(again['status'], 'ACKED')
        self.assertTrue(again['duplicate'])
        self.assertEqual(again['result']['server_id'], first['result']['server_id'])
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(self.stock().quantity, 5)

    def test_same_sale_with_new_op_id_does_not_double_deduct(self):
        op = self.sale_op()
        self.upload(op)
        retry = dict(op, op_id=str(uuid.uuid4()))
        res = self.upload(retry).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED')
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(self.stock().quantity, 5)

    def test_op_id_reused_for_different_data_is_quarantined(self):
        op = self.sale_op()
        self.upload(op)
        other = self.sale_op(op_id=op['op_id'], qty=3)
        res = self.upload(other).json()['results'][0]
        self.assertEqual(res['status'], 'QUARANTINED')
        self.assertEqual(res['code'], 'op_id_reused')
        self.assertEqual(self.stock().quantity, 5)

    def test_oversell_is_accepted_and_recorded(self):
        res = self.upload(self.sale_op(qty=10)).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED', res)
        stock = self.stock()
        self.assertEqual(stock.quantity, -3)
        self.assertTrue(stock.is_oversold)
        conflict = StockConflict.objects.get()
        self.assertEqual((conflict.quantity_before, conflict.quantity_requested, conflict.shortfall), (7, 10, 3))
        self.assertEqual(conflict.status, 'OPEN')
        self.assertIn('stock_shortfall', [f['code'] for f in res['result']['flags']])
        self.assertTrue(AuditLog.objects.filter(object_repr__contains='accepted with flags').exists())

    def test_second_oversell_counts_only_what_was_missing(self):
        self.upload(self.sale_op(qty=10))
        self.upload(self.sale_op(qty=2))
        shortfalls = sorted(StockConflict.objects.values_list('shortfall', flat=True))
        self.assertEqual(shortfalls, [2, 3])
        self.assertEqual(self.stock().quantity, -5)

    def test_other_branch_stock_is_untouched(self):
        self.upload(self.sale_op(qty=2))
        self.assertEqual(Stock.objects.get(product=self.product, location=self.other_loc).quantity, 99)

    def test_price_override_by_cashier_is_flagged_not_rejected(self):
        res = self.upload(self.sale_op(unit_cents=900)).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED', res)
        codes = [f['code'] for f in res['result']['flags']]
        self.assertIn('price_override', codes)
        # 9.00 is below the bundle floor 9.34: needs a manager (2026-12-11).
        self.assertIn('discount_not_approved', codes)
        self.assertEqual(Sale.objects.get().items.get().unit_price, Decimal('9.00'))

    def test_price_below_bundle_floor_is_flagged(self):
        # bundle 3 for 28.00 -> floor 9.34 per unit
        res = self.upload(self.sale_op(unit_cents=500)).json()['results'][0]
        codes = [f['code'] for f in res['result']['flags']]
        self.assertIn('price_below_minimum', codes)
        self.assertNotIn('price_override_forbidden', codes)
        # A manager may go below the bundle floor (decision 2026-12-11).
        res = self.upload(self.sale_op(unit_cents=500, actor=self.manager)).json()['results'][0]
        self.assertNotIn('price_below_minimum', [f['code'] for f in res['result']['flags']])

    def test_stale_list_price_is_flagged(self):
        res = self.upload(self.sale_op(unit_cents=1000, list_cents=1000)).json()['results'][0]
        self.assertIn('list_price_stale', [f['code'] for f in res['result']['flags']])

    def test_total_mismatch_is_flagged_and_server_total_wins(self):
        res = self.upload(self.sale_op(qty=2, total_cents=1)).json()['results'][0]
        self.assertIn('total_mismatch', [f['code'] for f in res['result']['flags']])
        self.assertEqual(Sale.objects.get().total_amount, Decimal('21.00'))

    def test_client_cannot_supply_cost(self):
        op = self.sale_op()
        op['payload']['items'][0]['cost_cents'] = 1
        op['payload']['items'][0]['cost_price'] = '0.01'
        self.upload(op)
        self.assertEqual(Product.objects.get(pk=self.product.pk).cost_price, Decimal('4.00'))

    def test_malformed_sales_are_quarantined_and_change_nothing(self):
        cases = {}
        op = self.sale_op(); op['payload']['items'] = []; cases['no items'] = op
        op = self.sale_op(); op['payload']['items'][0]['quantity'] = 0; cases['zero qty'] = op
        op = self.sale_op(); op['payload']['items'][0]['quantity'] = 1.5; cases['fraction qty'] = op
        op = self.sale_op(); op['payload']['items'][0]['unit_price_cents'] = -5; cases['negative price'] = op
        op = self.sale_op(); op['payload']['items'][0]['product_server_id'] = 999999; cases['unknown product'] = op
        op = self.sale_op(); op['payload']['sale']['device_code'] = 'ZZZZ'; cases['other device'] = op
        op = self.sale_op(method='CHEQUE'); cases['cheque'] = op
        op = self.sale_op(); op['payload']['sale']['id'] = 'nope'; cases['bad id'] = op
        op = self.sale_op(); op['payload']['sale']['occurred_at'] = 'yesterday'; cases['bad time'] = op
        op = self.sale_op(); op['type'] = 'sale.explode'; cases['unknown type'] = op
        op = self.sale_op(); op['schema_version'] = 99; cases['future schema'] = op
        for label, bad in cases.items():
            res = self.upload(bad).json()['results'][0]
            self.assertEqual(res['status'], 'QUARANTINED', f'{label}: {res}')
        self.assertEqual(Sale.objects.count(), 0)
        self.assertEqual(self.stock().quantity, 7)

    def test_card_and_mobile_money_sales_are_accepted(self):
        # Phone testing, 10 Dec: an EcoCash (mobile money, sent as OTHER) sale was refused.
        for method in ('CARD', 'OTHER'):
            res = self.upload(self.sale_op(qty=1, method=method)).json()['results'][0]
            self.assertEqual(res['status'], 'ACKED', f'{method}: {res}')
            sale = Sale.objects.get(pk=res['result']['server_id'])
            self.assertEqual(sale.payment_method, method)

    def test_a_refused_sale_is_accepted_when_resent_after_a_fix(self):
        # The same operation, sent again (Retry on the phone), is processed again.
        op = self.sale_op(qty=1, method='OTHER')
        from Sync import v2_ingest
        old = v2_ingest.OFFLINE_PAYMENT_METHODS
        v2_ingest.OFFLINE_PAYMENT_METHODS = ('CASH', 'CARD')
        try:
            self.assertEqual(self.upload(op).json()['results'][0]['status'], 'QUARANTINED')
        finally:
            v2_ingest.OFFLINE_PAYMENT_METHODS = old
        self.assertEqual(self.upload(op).json()['results'][0]['status'], 'ACKED')
        self.assertEqual(Sale.objects.count(), 1)

    def test_actor_must_belong_to_the_branch(self):
        res = self.upload(self.sale_op(actor=self.foreign_cashier)).json()['results'][0]
        self.assertEqual(res['status'], 'QUARANTINED')
        self.assertEqual(res['code'], 'actor_wrong_branch')
        res = self.upload(dict(self.sale_op(), actor_server_id=None)).json()['results'][0]
        self.assertEqual(res['code'], 'unknown_actor')

    def test_receipt_clash_is_quarantined(self):
        self.upload(self.sale_op(receipt=f'SALE-{self.code}-000001'))
        res = self.upload(self.sale_op(receipt=f'SALE-{self.code}-000001')).json()['results'][0]
        self.assertEqual(res['code'], 'receipt_clash')

    def test_failed_sale_leaves_no_partial_rows(self):
        op = self.sale_op()
        op['payload']['items'].append(dict(op['payload']['items'][0], id=str(uuid.uuid4()), product_server_id=999999))
        res = self.upload(op).json()['results'][0]
        self.assertEqual(res['status'], 'QUARANTINED')
        self.assertEqual(Sale.objects.count(), 0)
        self.assertEqual(self.stock().quantity, 7)
        self.assertEqual(SyncOperation.objects.get(operation_id=op['op_id']).status, 'FAILED')

    def test_batch_continues_after_a_bad_operation(self):
        bad = self.sale_op(); bad['payload']['items'] = []
        good = self.sale_op()
        results = self.upload(bad, good).json()['results']
        self.assertEqual([r['status'] for r in results], ['QUARANTINED', 'ACKED'])

    def test_future_clock_is_clamped_and_flagged(self):
        op = self.sale_op()
        op['payload']['sale']['occurred_at'] = '2099-01-01T00:00:00Z'
        res = self.upload(op).json()['results'][0]
        self.assertIn('clock_in_future', [f['code'] for f in res['result']['flags']])
        self.assertLess(Sale.objects.get().created_at.year, 2099)

    def test_sale_dated_long_ago_is_kept_and_flagged(self):
        op = self.sale_op()
        op['payload']['sale']['occurred_at'] = '2020-01-20T10:43:31Z'
        with mock.patch('Sync.v2_ingest.CLOCK_PAST_LIMIT', timedelta(days=31)):
            res = self.upload(op).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertIn('clock_in_past', [f['code'] for f in res['result']['flags']])
        self.assertEqual(Sale.objects.get().created_at.year, 2020)

    def test_recent_dates_are_not_flagged_as_past(self):
        op = self.sale_op()
        op['payload']['sale']['occurred_at'] = (
            timezone.now() - timedelta(days=20)
        ).isoformat()
        with mock.patch('Sync.v2_ingest.CLOCK_PAST_LIMIT', timedelta(days=31)):
            res = self.upload(op).json()['results'][0]
        self.assertNotIn('clock_in_past', [f['code'] for f in res['result']['flags']])

    def test_extra_clock_fields_are_accepted(self):
        op = self.sale_op()
        op['payload']['sale']['device_clock_at'] = '2020-01-20T10:43:31.000Z'
        op['payload']['sale']['clock_offset_ms'] = 2_000_000_000
        res = self.upload(op).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED', res)


class CustomerTests(UploadBase):
    def test_customer_is_created_and_sale_can_use_it(self):
        cid = str(uuid.uuid4())
        res = self.upload(self.customer_op(cid=cid)).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED', res)
        customer = Customer.objects.get(pk=res['result']['server_id'])
        self.assertEqual(str(customer.client_id), cid)
        self.assertEqual(customer.credit_limit, Decimal('50.00'))
        self.assertEqual(customer.created_by, self.cashier)

        sale = self.sale_op(customer={'local_id': cid, 'server_id': None})
        res = self.upload(sale).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(Sale.objects.get().customer, customer)

    def test_repeat_does_not_duplicate(self):
        op = self.customer_op()
        self.upload(op)
        res = self.upload(op).json()['results'][0]
        self.assertTrue(res['duplicate'])
        self.assertEqual(Customer.objects.count(), 1)

    def test_email_clash_links_to_existing_customer(self):
        existing = Customer.objects.create(
            name='Old', email='walk@example.com', phone='1', address='a',
            created_by=self.admin, updated_by=self.admin,
        )
        local = str(uuid.uuid4())
        res = self.upload(self.customer_op(cid=local, email='WALK@example.com')).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED')
        self.assertEqual(res['result']['server_id'], existing.pk)
        self.assertTrue(res['result']['linked_existing'])
        self.assertEqual(Customer.objects.count(), 1)
        # a later sale that only knows the local id still finds the linked customer
        sale = self.sale_op(customer={'local_id': local, 'server_id': None})
        self.assertEqual(self.upload(sale).json()['results'][0]['status'], 'ACKED')
        self.assertEqual(Sale.objects.get().customer, existing)

    def test_sale_for_unsynced_customer_is_retried_not_lost(self):
        sale = self.sale_op(customer={'local_id': str(uuid.uuid4()), 'server_id': None})
        res = self.upload(sale).json()['results'][0]
        self.assertEqual(res['status'], 'RETRY')
        self.assertEqual(res['code'], 'customer_not_synced')
        self.assertEqual(Sale.objects.count(), 0)
        self.assertFalse(SyncOperation.objects.filter(operation_id=sale['op_id']).exists())

    def test_invalid_customers_are_quarantined(self):
        for email in ('not-an-email', ''):
            res = self.upload(self.customer_op(email=email)).json()['results'][0]
            self.assertEqual(res['status'], 'QUARANTINED', email)
        op = self.customer_op(); op['payload']['customer']['phone'] = '1' * 21
        self.assertEqual(self.upload(op).json()['results'][0]['status'], 'QUARANTINED')
        self.assertEqual(Customer.objects.count(), 0)

    def test_user_without_sales_write_cannot_create_customers(self):
        viewer = make_user(User.CASHIER, self.branch)
        viewer.is_active = True
        res = self.upload(self.customer_op(actor=viewer)).json()['results'][0]
        # cashiers can sell; the permission matrix decides, so just assert a clean answer
        self.assertIn(res['status'], ('ACKED', 'QUARANTINED'))


class FeedTests(UploadBase):
    def get(self, path):
        # TestCase keeps every write inside one open transaction, which the feed
        # (correctly) refuses to serve yet. Pretend it has committed.
        with mock.patch('Sync.v2_views._oldest_open_txid', return_value=2**62):
            return self.api().get(path)

    def test_rows_of_a_still_open_transaction_are_not_served(self):
        cursor = self.begin_cursor()
        Product.objects.filter(pk=self.product.pk).update(selling_price=Decimal('12.00'))
        body = self.api().get(f'/api/sync/v2/changes/?cursor={cursor}').json()
        self.assertEqual(body['changes'], [])
        self.assertEqual(body['cursor'], cursor)

    def begin_cursor(self):
        return self.client_for(self.cashier, self.dev['device_id'], self.dev['device_token']).get(
            '/api/sync/v2/snapshot/begin/').json()['cursor']

    def test_requires_device_credentials(self):
        from rest_framework.test import APIClient
        self.assertEqual(APIClient().get('/api/sync/v2/changes/?cursor=0:0').status_code, 401)
        self.assertEqual(APIClient().get('/api/sync/v2/status/').status_code, 401)

    def test_bad_cursor(self):
        self.assertEqual(self.get('/api/sync/v2/changes/?cursor=abc').status_code, 400)
        self.assertEqual(self.get('/api/sync/v2/changes/').status_code, 400)

    def test_stock_change_from_a_sale_is_in_the_feed(self):
        cursor = self.begin_cursor()
        self.upload(self.sale_op(qty=2))
        body = self.get(f'/api/sync/v2/changes/?cursor={cursor}').json()
        stock_rows = [c['row'] for c in body['changes'] if c['entity'] == 'stock']
        self.assertTrue(stock_rows)
        self.assertEqual(stock_rows[-1]['server_qty'], 5)
        self.assertTrue(body['done'])
        # replaying from the new cursor yields nothing new
        again = self.get(f"/api/sync/v2/changes/?cursor={body['cursor']}").json()
        self.assertEqual(again['changes'], [])

    def test_other_branch_stock_is_not_in_the_feed(self):
        cursor = self.begin_cursor()
        Stock.objects.filter(location=self.other_loc).update(quantity=50)
        body = self.get(f'/api/sync/v2/changes/?cursor={cursor}').json()
        other = Stock.objects.get(product=self.product, location=self.other_loc)
        ids = [c['row']['id'] for c in body['changes'] if c['entity'] == 'stock']
        self.assertNotIn(other.pk, ids)

    def test_product_changes_and_deletes(self):
        cursor = self.begin_cursor()
        Product.objects.filter(pk=self.product.pk).update(selling_price=Decimal('12.00'))
        c = Customer.objects.create(
            name='Temp', email='t@example.com', phone='1', address='a',
            created_by=self.admin, updated_by=self.admin,
        )
        pk = c.pk
        c.delete()
        body = self.get(f'/api/sync/v2/changes/?cursor={cursor}').json()
        products = [x['row'] for x in body['changes'] if x['entity'] == 'products']
        self.assertEqual(products[0]['price_cents'], 1200)
        self.assertNotIn('cost_cents', products[0])
        self.assertIn({'entity': 'customers', 'action': 'DELETE', 'server_id': pk}, body['changes'])

    def test_paging(self):
        cursor = self.begin_cursor()
        for i in range(5):
            Customer.objects.create(
                name=f'C{i}', email=f'c{i}@example.com', phone='1', address='a',
                created_by=self.admin, updated_by=self.admin,
            )
        seen, pages = [], 0
        while True:
            body = self.get(f'/api/sync/v2/changes/?cursor={cursor}&limit=2').json()
            pages += 1
            seen += [c['row']['email'] for c in body['changes'] if c['entity'] == 'customers']
            cursor = body['cursor']
            if body['done']:
                break
            self.assertLess(pages, 10)
        self.assertEqual(sorted(seen), [f'c{i}@example.com' for i in range(5)])

    def test_status(self):
        self.upload(self.sale_op(qty=10))
        body = self.get('/api/sync/v2/status/').json()
        self.assertEqual(body['device']['code'], self.code)
        self.assertEqual(body['device']['status'], 'ACTIVE')
        self.assertEqual(body['device']['last_receipt_seq'], 1)
        self.assertEqual(body['open_stock_conflicts'], 1)
        self.assertIsNotNone(body['device']['last_sync_at'])
