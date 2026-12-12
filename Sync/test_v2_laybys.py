"""Sync v2: offline lay-bys, lay-by payments and sales returns (Stage 5d)."""
import uuid
from datetime import date
from decimal import Decimal
from unittest import mock

from Inventory.models import Stock, StockMovement
from Sales.models import Customer, Layby, LaybyItem, LaybyPayment, Return, ReturnItem, Sale, SaleItem
from Sync.models import Device
from Sync.test_v2_documents import DocsBase, OCCURRED


class LaybyBase(DocsBase):
    def layby_op(self, *, qty=2, unit_cents=1000, list_cents=1000, lid=None, reference=None, due='2099-01-01',
                 actor=None, items=None, customer='default', op_id=None):
        self.n += 1
        if customer == 'default':
            customer = {'local_id': 'x', 'server_id': self.customer_pk}
        return self._op('layby.create', {
            'layby': {
                'id': lid or str(uuid.uuid4()),
                'reference': reference or f'LB-{self.code}-{self.n:08d}',
                'customer': customer, 'due_date': due, 'notes': 'n',
                'occurred_at': OCCURRED, 'clock_suspect': False,
            },
            'items': self.lines(qty, unit_cents, list_cents, items=items),
        }, actor, op_id)

    def pay_op(self, lid, cents, *, pid=None, method='CASH', actor=None, op_id=None, occurred=OCCURRED):
        return self._op('layby.payment', {
            'payment': {
                'id': pid or str(uuid.uuid4()), 'layby_id': lid, 'method': method,
                'amount_cents': cents, 'reference': 'LBP-1', 'occurred_at': occurred, 'clock_suspect': False,
            },
        }, actor, op_id)

    def cancel_layby_op(self, lid, actor=None, reason='customer left'):
        return self._op('layby.cancel', {'layby_id': lid, 'reason': reason, 'occurred_at': OCCURRED}, actor)

    def make_layby(self, **kw):
        lid = str(uuid.uuid4())
        res = self.one(self.layby_op(lid=lid, **kw))
        self.assertEqual(res['status'], 'ACKED', res)
        return lid

    def codes(self, res):
        return [f['code'] for f in res['result']['flags']]


class LaybyCreateTests(LaybyBase):
    def test_layby_is_created_active_without_touching_stock(self):
        before = Stock.objects.get(product=self.product, location=self.loc).quantity
        res = self.one(self.layby_op(qty=3, unit_cents=1000))
        self.assertEqual(res['status'], 'ACKED', res)
        lb = Layby.objects.get(pk=res['result']['server_id'])
        self.assertEqual(lb.status, Layby.ACTIVE)
        self.assertEqual(lb.total_amount, Decimal('30.00'))
        self.assertEqual((lb.customer_id, lb.branch, lb.device_id), (self.customer_pk, self.branch, self.code))
        self.assertEqual(lb.due_date, date(2099, 1, 1))
        self.assertEqual(lb.created_at.isoformat()[:10], '2026-06-01')
        item = LaybyItem.objects.get(layby=lb)
        self.assertEqual((item.quantity, item.unit_price), (3, Decimal('10.00')))
        self.assertEqual(Stock.objects.get(product=self.product, location=self.loc).quantity, before)
        self.assertFalse(StockMovement.objects.filter(reference_id=str(lb.client_id)).exists())

    def test_price_change_by_a_cashier_is_flagged(self):
        res = self.one(self.layby_op(unit_cents=900, list_cents=1050))
        self.assertIn('price_override_forbidden', self.codes(res))
        self.assertEqual(Layby.objects.count(), 1)

    def test_repeats_do_not_create_a_second_layby(self):
        op = self.layby_op()
        self.one(op)
        self.assertTrue(self.one(op)['duplicate'])
        lb = op['payload']['layby']
        again = self.one(self.layby_op(lid=lb['id'], reference=lb['reference']))
        self.assertEqual(again['status'], 'ACKED')
        self.assertEqual(Layby.objects.count(), 1)

    def test_bad_laybys_are_quarantined(self):
        dup = str(uuid.uuid4())
        cases = {
            'reference_mismatch': self.layby_op(reference='LB-ZZZZ-00000001'),
            'malformed': self.layby_op(due='2026-06-01'),
            'unknown_product': self.layby_op(items=[{
                'id': str(uuid.uuid4()), 'product_server_id': 99999, 'quantity': 1,
                'unit_price_cents': 1, 'list_price_cents': 1}]),
            'malformed.': self.layby_op(items=[
                {'id': dup, 'product_server_id': self.product.pk, 'quantity': 1,
                 'unit_price_cents': 1000, 'list_price_cents': 1000},
                {'id': str(uuid.uuid4()), 'product_server_id': self.product.pk, 'quantity': 1,
                 'unit_price_cents': 1000, 'list_price_cents': 1000},
            ]),
            'malformed..': self.layby_op(unit_cents=0, list_cents=0),
        }
        for code, op in cases.items():
            res = self.one(op)
            self.assertEqual((res['status'], res['code']), ('QUARANTINED', code.rstrip('.')), res)
        self.assertEqual(Layby.objects.count(), 0)

    def test_unsynced_customer_is_retried_and_inactive_is_quarantined(self):
        res = self.one(self.layby_op(customer={'local_id': str(uuid.uuid4()), 'server_id': None}))
        self.assertEqual(res['status'], 'RETRY', res)
        Customer.objects.filter(pk=self.customer_pk).update(is_active=False)
        res = self.one(self.layby_op())
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'inactive_customer'))

    def test_existing_reference_is_quarantined(self):
        op = self.layby_op()
        self.one(op)
        res = self.one(self.layby_op(reference=op['payload']['layby']['reference']))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'reference_clash'))

    def test_due_date_already_passed_is_flagged_not_refused(self):
        res = self.one(self.layby_op(due='2026-06-02'))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertIn('due_date_passed', self.codes(res))


class LaybyPaymentTests(LaybyBase):
    def test_payments_add_up_and_complete_the_layby(self):
        lid = self.make_layby(qty=2, unit_cents=1000)  # 20.00
        res = self.one(self.pay_op(lid, 500))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(res['result']['layby_status'], 'ACTIVE')
        p = LaybyPayment.objects.get(pk=res['result']['server_id'])
        self.assertEqual((p.amount, p.payment_method, p.device_id), (Decimal('5.00'), 'CASH', self.code))
        self.assertEqual(p.created_at.isoformat()[:10], '2026-06-01')
        res = self.one(self.pay_op(lid, 1500, method='CARD'))
        self.assertEqual(res['result']['layby_status'], 'COMPLETED')
        self.assertEqual(Layby.objects.get(client_id=lid).status, Layby.COMPLETED)
        self.assertEqual(self.codes(res), [])

    def test_repeat_payment_is_recorded_once(self):
        lid = self.make_layby()
        op = self.pay_op(lid, 500)
        self.one(op)
        self.assertTrue(self.one(op)['duplicate'])
        again = self.one(self.pay_op(lid, 500, pid=op['payload']['payment']['id']))
        self.assertEqual(again['status'], 'ACKED')
        self.assertEqual(LaybyPayment.objects.count(), 1)

    def test_overpayment_is_recorded_and_flagged(self):
        lid = self.make_layby(qty=1, unit_cents=1000)
        res = self.one(self.pay_op(lid, 1500))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertIn('overpaid', self.codes(res))
        self.assertEqual(Layby.objects.get(client_id=lid).status, Layby.COMPLETED)

    def test_payment_on_a_closed_layby_is_quarantined(self):
        lid = self.make_layby()
        Layby.objects.filter(client_id=lid).update(status=Layby.CANCELLED)
        res = self.one(self.pay_op(lid, 500))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'layby_closed'))
        self.assertEqual(LaybyPayment.objects.count(), 0)
        self.assertEqual(Layby.objects.get(client_id=lid).status, Layby.CANCELLED)

    def test_unknown_layby_is_retried_and_other_branch_is_refused(self):
        res = self.one(self.pay_op(str(uuid.uuid4()), 500))
        self.assertEqual((res['status'], res['code']), ('RETRY', 'layby_not_synced'))
        lid = self.make_layby()
        Layby.objects.filter(client_id=lid).update(branch=self.other_branch)
        res = self.one(self.pay_op(lid, 500))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'layby_wrong_branch'))

    def test_payment_on_a_layby_made_on_the_web_is_accepted(self):
        web = Layby.objects.create(
            customer_id=self.customer_pk, branch=self.branch, reference='LB-WEB-1', total_amount=Decimal('50.00'),
            due_date=date(2099, 1, 1), created_by=self.manager, updated_by=self.manager,
        )
        res = self.one(self.pay_op(str(web.client_id), 2500))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(web.balance, Decimal('25.00'))

    def test_bad_payments_are_quarantined(self):
        lid = self.make_layby()
        for cents, method in ((0, 'CASH'), (500, 'CHEQUE')):
            res = self.one(self.pay_op(lid, cents, method=method))
            self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'malformed'), res)

    def test_a_user_without_sales_write_is_refused(self):
        lid = self.make_layby()
        from Sync.test_v2_snapshot import make_user
        from Accounts.models import User
        viewer = make_user(User.AUDITOR, self.branch)
        res = self.one(self.pay_op(lid, 500, actor=viewer))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'permission'))


class LaybyCancelTests(LaybyBase):
    def test_cancel_marks_it_cancelled_and_flags_money_paid(self):
        lid = self.make_layby()
        self.one(self.pay_op(lid, 500))
        res = self.one(self.cancel_layby_op(lid))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertIn('refund_due', self.codes(res))
        lb = Layby.objects.get(client_id=lid)
        self.assertEqual(lb.status, Layby.CANCELLED)
        self.assertIn('customer left', lb.notes)
        self.assertEqual(self.one(self.cancel_layby_op(lid))['status'], 'ACKED')

    def test_completed_layby_cannot_be_cancelled(self):
        lid = self.make_layby(qty=1, unit_cents=1000)
        self.one(self.pay_op(lid, 1000))
        res = self.one(self.cancel_layby_op(lid))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'layby_state'))
        self.assertEqual(Layby.objects.get(client_id=lid).status, Layby.COMPLETED)

    def test_unsynced_layby_is_retried(self):
        res = self.one(self.cancel_layby_op(str(uuid.uuid4())))
        self.assertEqual((res['status'], res['code']), ('RETRY', 'layby_not_synced'))


class ReturnTests(LaybyBase):
    def setUp(self):
        super().setUp()
        self.sale_id = str(uuid.uuid4())
        res = self.one(self.sale_op(qty=3, unit_cents=1050, sale_id=self.sale_id))
        self.assertEqual(res['status'], 'ACKED', res)
        self.sale = Sale.objects.get(client_id=self.sale_id)

    def return_op(self, qty=1, *, rid=None, reference=None, sale_id='sale', product=None, refund_cents=None,
                  method='CASH', actor=None, items=None, op_id=None):
        self.n += 1
        refund = refund_cents if refund_cents is not None else 1050 * qty
        return self._op('sales_return.create', {
            'return': {
                'id': rid or str(uuid.uuid4()),
                'reference': reference or f'SR-{self.code}-{self.n:08d}',
                'sale_id': self.sale_id if sale_id == 'sale' else sale_id,
                'reason': 'Faulty', 'notes': '', 'refund_method': method, 'refund_cents': refund,
                'occurred_at': OCCURRED, 'clock_suspect': False,
            },
            'items': items or [{
                'id': str(uuid.uuid4()), 'product_server_id': (product or self.product).pk,
                'quantity': qty, 'reason': 'Faulty',
            }],
        }, actor, op_id)

    def test_return_puts_stock_back_and_records_a_completed_return(self):
        before = self.stock().quantity  # 7 - 3
        res = self.one(self.return_op(2))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(res['result']['flags'], [])
        self.assertEqual(self.stock().quantity, before + 2)
        ret = Return.objects.get(pk=res['result']['server_id'])
        self.assertEqual((ret.status, ret.return_type, ret.sale_id), ('COMPLETED', 'SALES', self.sale.pk))
        self.assertEqual((ret.total_amount, ret.refund_amount, ret.refund_method),
                         (Decimal('21.00'), Decimal('21.00'), 'CASH'))
        self.assertEqual(ret.created_at.isoformat()[:10], '2026-06-01')
        item = ReturnItem.objects.get(return_record=ret)
        self.assertEqual((item.quantity, item.unit_price), (2, Decimal('10.50')))
        move = StockMovement.objects.filter(movement_type='RETURN').get()
        self.assertEqual(move.quantity_delta, 2)
        self.assertEqual(res['result']['stock_after'][0]['quantity'], before + 2)

    def test_repeat_is_applied_once(self):
        op = self.return_op(1)
        self.one(op)
        before = self.stock().quantity
        self.assertTrue(self.one(op)['duplicate'])
        again = self.one(self.return_op(1, rid=op['payload']['return']['id'], reference=op['payload']['return']['reference']))
        self.assertEqual(again['status'], 'ACKED')
        self.assertEqual(Return.objects.count(), 1)
        self.assertEqual(self.stock().quantity, before)

    def test_returns_are_capped_by_what_was_sold_and_already_returned(self):
        self.assertEqual(self.one(self.return_op(2))['status'], 'ACKED')
        res = self.one(self.return_op(2))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'return_exceeds_sale'), res)
        self.assertEqual(self.one(self.return_op(1))['status'], 'ACKED')
        res = self.one(self.return_op(1))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'return_exceeds_sale'))
        self.assertEqual(Return.objects.count(), 2)

    def test_a_product_that_was_not_sold_is_refused(self):
        from Inventory.models import Product
        other = Product.objects.create(
            name='Soda', category=self.product.category, cost_price=Decimal('1.00'),
            selling_price=Decimal('2.00'), created_by=self.admin, updated_by=self.admin,
        )
        res = self.one(self.return_op(1, product=other))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'product_not_on_sale'))

    def test_sale_from_another_device_or_the_web_is_refused(self):
        web = Sale.objects.create(
            reference='SALE-WEB-1', customer=None, sold_by=self.manager, branch=self.branch,
            status=Sale.COMPLETED, payment_status=Sale.PAID, payment_method='CASH',
            created_by=self.manager, updated_by=self.manager,
        )
        SaleItem.objects.create(sale=web, product=self.product, quantity=1, unit_price=Decimal('10.50'))
        res = self.one(self.return_op(1, sale_id=str(web.client_id)))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'sale_not_owned'))
        res = self.one(self.return_op(1, sale_id=str(uuid.uuid4())))
        self.assertEqual((res['status'], res['code']), ('RETRY', 'sale_not_synced'))

    def test_bad_returns_are_quarantined(self):
        cases = {
            'reference_mismatch': self.return_op(1, reference='SR-ZZZZ-00000001'),
            'malformed': self.return_op(1, method='CREDIT'),
            'malformed ': self.return_op(1, items=[
                {'id': str(uuid.uuid4()), 'product_server_id': self.product.pk, 'quantity': 0, 'reason': 'x'}]),
        }
        for code, op in cases.items():
            res = self.one(op)
            self.assertEqual((res['status'], res['code']), ('QUARANTINED', code.strip()), res)
        self.assertEqual(Return.objects.count(), 0)

    def test_a_refund_the_server_calculates_differently_is_flagged(self):
        res = self.one(self.return_op(1, refund_cents=900))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertIn('refund_differs', self.codes(res))
        self.assertEqual(Return.objects.get().refund_amount, Decimal('10.50'))

    def test_a_cancelled_sale_cannot_be_returned(self):
        Sale.objects.filter(pk=self.sale.pk).update(status=Sale.CANCELLED)
        res = self.one(self.return_op(1))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'sale_state'))


class LaybyFeedTests(LaybyBase):
    def feed(self, cursor):
        with mock.patch('Sync.v2_views._oldest_open_txid', return_value=2 ** 62):
            return self.api().get(f'/api/sync/v2/changes/?cursor={cursor}').json()

    def begin(self):
        return self.client_for(self.cashier, self.dev['device_id'], self.dev['device_token']).get(
            '/api/sync/v2/snapshot/begin/').json()['cursor']

    def page(self, entity):
        return self.client_for(self.cashier, self.dev['device_id'], self.dev['device_token']).get(
            f'/api/sync/v2/snapshot/?entity={entity}').json()

    def test_snapshot_lists_the_branch_laybys_items_and_payments(self):
        lid = self.make_layby(qty=2, unit_cents=1000)
        self.one(self.pay_op(lid, 500))
        foreign = Layby.objects.create(
            customer_id=self.customer_pk, branch=self.other_branch, reference='LB-OTH-1',
            total_amount=Decimal('5.00'), due_date=date(2099, 1, 1), created_by=self.admin, updated_by=self.admin,
        )
        entities = self.client_for(self.cashier, self.dev['device_id'], self.dev['device_token']).get(
            '/api/sync/v2/snapshot/begin/').json()['entities']
        self.assertEqual(entities[entities.index('customers') + 1:entities.index('customers') + 4],
                         ['laybys', 'layby_items', 'layby_payments'])
        laybys = self.page('laybys')['rows']
        self.assertEqual([r['id'] for r in laybys], [lid])
        self.assertNotIn(str(foreign.client_id), [r['id'] for r in laybys])
        row = laybys[0]
        self.assertEqual((row['total_cents'], row['status'], row['due_date']), (2000, 'ACTIVE', '2099-01-01'))
        self.assertEqual(row['customer_id'], str(Customer.objects.get(pk=self.customer_pk).client_id))
        item = self.page('layby_items')['rows'][0]
        self.assertEqual((item['layby_id'], item['quantity'], item['unit_price_cents']), (lid, 2, 1000))
        self.assertEqual(item['product_id'], str(self.product.client_id))
        pay = self.page('layby_payments')['rows'][0]
        self.assertEqual((pay['layby_id'], pay['amount_cents'], pay['method']), (lid, 500, 'CASH'))

    def test_changes_reach_the_feed(self):
        lid = self.make_layby(qty=1, unit_cents=1000)
        cursor = self.begin()
        self.one(self.pay_op(lid, 1000))
        body = self.feed(cursor)
        by_entity = {}
        for change in body['changes']:
            by_entity.setdefault(change['entity'], []).append(change['row'])
        self.assertEqual(by_entity['layby_payments'][0]['amount_cents'], 1000)
        self.assertEqual(by_entity['laybys'][0]['status'], 'COMPLETED')
        names = [c['entity'] for c in body['changes']]
        self.assertLess(names.index('laybys'), names.index('layby_payments'))
