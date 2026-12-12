"""Sync v2: offline purchases and stock adjustments (Stage 5b)."""
import uuid
from decimal import Decimal

from Core.models import AuditLog
from Inventory.models import Purchase, PurchaseItem, Product, Stock, StockAdjustment, StockMovement, Supplier
from Sync.models import StockConflict, SyncOperation
from Sync.test_v2_upload import UploadBase


class StockOpsBase(UploadBase):
    def setUp(self):
        super().setUp()
        self.supplier = Supplier.objects.create(
            name='Acme', email='acme@example.com', phone='0771', address='Harare',
            created_by=self.admin, updated_by=self.admin,
        )
        self.p_seq = 0

    def purchase_op(self, *, qty=5, cost_cents=300, op_id=None, purchase_id=None, actor=None,
                    reference=None, supplier=None, product=None, items=None, occurred='2026-06-01T08:30:00.000Z',
                    delivery=None, suspect=False):
        self.p_seq += 1
        actor = actor or self.manager
        product = product or self.product
        return {
            'op_id': op_id or str(uuid.uuid4()),
            'type': 'purchase.create',
            'schema_version': 1,
            'actor_server_id': actor.pk,
            'payload': {
                'purchase': {
                    'id': purchase_id or str(uuid.uuid4()),
                    'reference': reference or f'PO-{self.code}-{self.p_seq:08d}',
                    'supplier': {'server_id': (supplier or self.supplier).pk},
                    'delivery_date': delivery,
                    'notes': 'from the phone',
                    'occurred_at': occurred,
                    'clock_suspect': suspect,
                },
                'items': items if items is not None else [{
                    'id': str(uuid.uuid4()), 'product_server_id': product.pk,
                    'quantity': qty, 'cost_cents': cost_cents,
                }],
            },
        }

    def adjust_op(self, *, delta=-2, before=7, op_id=None, adj_id=None, actor=None, product=None,
                  reason='Stock count', occurred='2026-06-01T08:30:00.000Z', suspect=False):
        actor = actor or self.manager
        product = product or self.product
        return {
            'op_id': op_id or str(uuid.uuid4()),
            'type': 'stock_adjustment.create',
            'schema_version': 1,
            'actor_server_id': actor.pk,
            'payload': {'adjustment': {
                'id': adj_id or str(uuid.uuid4()),
                'reference': '',
                'product_server_id': product.pk,
                'reason': reason, 'notes': '',
                'quantity_before': before, 'quantity_after': before + delta, 'delta': delta,
                'occurred_at': occurred, 'clock_suspect': suspect,
            }},
        }

    def one(self, op):
        r = self.upload(op)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()['results'][0]


class PurchaseTests(StockOpsBase):
    def test_purchase_is_applied_with_items_stock_and_movement(self):
        res = self.one(self.purchase_op(qty=5, cost_cents=300, delivery='2026-05-30'))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(res['result']['flags'], [])
        purchase = Purchase.objects.get(pk=res['result']['server_id'])
        self.assertEqual(purchase.status, Purchase.RECEIVED)
        self.assertEqual(purchase.supplier, self.supplier)
        self.assertEqual(purchase.branch, self.branch)
        self.assertEqual(purchase.created_by, self.manager)
        self.assertEqual(purchase.device_id, self.code)
        self.assertEqual(purchase.created_at.isoformat()[:10], '2026-06-01')
        item = PurchaseItem.objects.get(purchase=purchase)
        self.assertEqual((item.quantity, item.received_quantity, item.cost_price), (5, 5, Decimal('3.00')))
        self.assertEqual(self.stock().quantity, 12)
        move = StockMovement.objects.get(movement_type='PURCHASE', reference_id=str(purchase.client_id))
        self.assertEqual((move.quantity_before, move.quantity_delta, move.quantity_after), (7, 5, 12))
        self.assertEqual(res['result']['stock_after'][0]['quantity'], 12)

    def test_product_cost_is_not_changed_by_the_phone(self):
        self.one(self.purchase_op(cost_cents=999))
        self.product.refresh_from_db()
        self.assertEqual(self.product.cost_price, Decimal('4.00'))

    def test_repeat_of_the_same_operation_changes_nothing(self):
        op = self.purchase_op(qty=5)
        self.one(op)
        again = self.one(op)
        self.assertTrue(again['duplicate'])
        self.assertEqual(Purchase.objects.count(), 1)
        self.assertEqual(self.stock().quantity, 12)

    def test_same_purchase_id_under_a_new_operation_is_not_applied_twice(self):
        pid = str(uuid.uuid4())
        first = self.purchase_op(purchase_id=pid, reference=f'PO-{self.code}-AAAA')
        self.one(first)
        second = self.purchase_op(purchase_id=pid, reference=f'PO-{self.code}-AAAA')
        res = self.one(second)
        self.assertEqual(res['status'], 'ACKED')
        self.assertEqual(Purchase.objects.count(), 1)
        self.assertEqual(self.stock().quantity, 12)

    def test_reference_of_another_device_is_quarantined(self):
        res = self.one(self.purchase_op(reference='PO-ZZZZ-00000001'))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'reference_mismatch'))
        self.assertEqual(self.stock().quantity, 7)

    def test_existing_reference_is_quarantined(self):
        ref = f'PO-{self.code}-00000009'
        Purchase.objects.create(
            supplier=self.supplier, branch=self.branch, reference=ref,
            created_by=self.admin, updated_by=self.admin,
        )
        res = self.one(self.purchase_op(reference=ref))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'reference_clash'))

    def test_unknown_supplier_and_product_are_quarantined(self):
        op = self.purchase_op()
        op['payload']['purchase']['supplier'] = {'server_id': 999999}
        self.assertEqual(self.one(op)['code'], 'unknown_supplier')
        op = self.purchase_op()
        op['payload']['items'][0]['product_server_id'] = 999999
        self.assertEqual(self.one(op)['code'], 'unknown_product')
        self.assertEqual(self.stock().quantity, 7)

    def test_malformed_input_is_quarantined_not_applied(self):
        bad_items = [
            [],
            [{'id': str(uuid.uuid4()), 'product_server_id': self.product.pk, 'quantity': 0, 'cost_cents': 1}],
            [{'id': str(uuid.uuid4()), 'product_server_id': self.product.pk, 'quantity': 1, 'cost_cents': -5}],
            [{'id': 'nope', 'product_server_id': self.product.pk, 'quantity': 1, 'cost_cents': 5}],
            [{'id': str(uuid.uuid4()), 'product_server_id': self.product.pk, 'quantity': 1, 'cost_cents': 5},
             {'id': str(uuid.uuid4()), 'product_server_id': self.product.pk, 'quantity': 1, 'cost_cents': 5}],
        ]
        for items in bad_items:
            res = self.one(self.purchase_op(items=items))
            self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'malformed'), items)
        self.assertEqual(Purchase.objects.count(), 0)
        self.assertEqual(self.stock().quantity, 7)

    def test_user_without_purchase_permission_is_flagged_but_kept(self):
        res = self.one(self.purchase_op(actor=self.cashier))
        self.assertEqual(res['status'], 'ACKED')
        self.assertIn('actor_cannot_purchase', [f['code'] for f in res['result']['flags']])
        self.assertEqual(self.stock().quantity, 12)
        self.assertTrue(AuditLog.objects.filter(object_repr__contains='accepted with flags').exists())

    def test_inactive_supplier_and_product_are_flagged(self):
        self.supplier.is_active = False
        self.supplier.save()
        Product.objects.filter(pk=self.product.pk).update(is_active=False)
        codes = [f['code'] for f in self.one(self.purchase_op())['result']['flags']]
        self.assertIn('inactive_supplier', codes)
        self.assertIn('inactive_product', codes)

    def test_actor_from_another_branch_is_quarantined(self):
        res = self.one(self.purchase_op(actor=self.foreign_cashier))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'actor_wrong_branch'))

    def test_clock_flags(self):
        res = self.one(self.purchase_op(occurred='2999-01-01T00:00:00.000Z', suspect=True))
        codes = [f['code'] for f in res['result']['flags']]
        self.assertIn('clock_in_future', codes)
        self.assertIn('clock_suspect', codes)
        purchase = Purchase.objects.get(pk=res['result']['server_id'])
        self.assertLess(purchase.created_at.year, 2999)

    def test_operation_is_recorded(self):
        op = self.purchase_op()
        self.one(op)
        rec = SyncOperation.objects.get(operation_id=op['op_id'])
        self.assertEqual((rec.op_type, rec.status), ('purchase.create', 'SUCCESS'))

    def test_two_items_book_two_movements(self):
        other = Product.objects.create(
            name='Soda', category=self.product.category, cost_price=Decimal('1.00'),
            selling_price=Decimal('2.00'), created_by=self.admin, updated_by=self.admin,
        )
        items = [
            {'id': str(uuid.uuid4()), 'product_server_id': self.product.pk, 'quantity': 3, 'cost_cents': 100},
            {'id': str(uuid.uuid4()), 'product_server_id': other.pk, 'quantity': 4, 'cost_cents': 50},
        ]
        res = self.one(self.purchase_op(items=items))
        self.assertEqual(len(res['result']['stock_after']), 2)
        self.assertEqual(Stock.objects.get(product=other, location=self.loc).quantity, 4)
        self.assertEqual(StockMovement.objects.filter(movement_type='PURCHASE').count(), 2)

    def test_purchase_into_oversold_stock_does_not_raise_a_conflict(self):
        Stock.objects.filter(product=self.product, location=self.loc).update(quantity=-3, is_oversold=True)
        res = self.one(self.purchase_op(qty=1))
        self.assertEqual(res['status'], 'ACKED')
        self.assertEqual(self.stock().quantity, -2)
        self.assertEqual(StockConflict.objects.count(), 0)


class StockAdjustmentTests(StockOpsBase):
    def test_adjustment_is_applied_as_a_difference(self):
        res = self.one(self.adjust_op(delta=-2, before=7))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(res['result']['flags'], [])
        adj = StockAdjustment.objects.get(pk=res['result']['server_id'])
        self.assertEqual((adj.quantity_before, adj.quantity_after, adj.quantity_delta), (7, 5, -2))
        self.assertEqual(adj.reason, 'Stock count')
        self.assertEqual(adj.created_by, self.manager)
        self.assertEqual(adj.created_at.isoformat()[:10], '2026-06-01')
        self.assertEqual(self.stock().quantity, 5)
        move = StockMovement.objects.get(movement_type='ADJUSTMENT')
        self.assertEqual((move.quantity_before, move.quantity_delta, move.quantity_after), (7, -2, 5))

    def test_server_stock_that_moved_is_flagged_but_the_difference_is_kept(self):
        Stock.objects.filter(product=self.product, location=self.loc).update(quantity=10)
        res = self.one(self.adjust_op(delta=3, before=7))
        flags = res['result']['flags']
        self.assertEqual([f['code'] for f in flags], ['stock_differs'])
        self.assertEqual(self.stock().quantity, 13)

    def test_adjustment_below_zero_is_kept_and_recorded_as_a_conflict(self):
        res = self.one(self.adjust_op(delta=-9, before=7))
        self.assertEqual(res['status'], 'ACKED')
        self.assertIn('stock_shortfall', [f['code'] for f in res['result']['flags']])
        stock = self.stock()
        self.assertEqual(stock.quantity, -2)
        self.assertTrue(stock.is_oversold)
        self.assertEqual(StockConflict.objects.count(), 1)

    def test_repeat_changes_nothing(self):
        op = self.adjust_op(delta=-2)
        self.one(op)
        self.assertTrue(self.one(op)['duplicate'])
        self.assertEqual(StockAdjustment.objects.count(), 1)
        self.assertEqual(self.stock().quantity, 5)

    def test_same_adjustment_id_under_a_new_operation_is_not_applied_twice(self):
        aid = str(uuid.uuid4())
        self.one(self.adjust_op(adj_id=aid, delta=-2))
        res = self.one(self.adjust_op(adj_id=aid, delta=-2))
        self.assertEqual(res['status'], 'ACKED')
        self.assertEqual(StockAdjustment.objects.count(), 1)
        self.assertEqual(self.stock().quantity, 5)

    def test_zero_or_malformed_changes_are_quarantined(self):
        for bad in (0, 1.5, '3', None, 10 ** 9):
            op = self.adjust_op()
            op['payload']['adjustment']['delta'] = bad
            res = self.one(op)
            self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'malformed'), bad)
        op = self.adjust_op()
        op['payload']['adjustment']['reason'] = '  '
        self.assertEqual(self.one(op)['code'], 'malformed')
        self.assertEqual(self.stock().quantity, 7)

    def test_unknown_product_is_quarantined(self):
        op = self.adjust_op()
        op['payload']['adjustment']['product_server_id'] = 999999
        self.assertEqual(self.one(op)['code'], 'unknown_product')

    def test_user_without_permission_is_flagged_but_kept(self):
        res = self.one(self.adjust_op(actor=self.cashier, delta=-1))
        self.assertIn('actor_cannot_adjust', [f['code'] for f in res['result']['flags']])
        self.assertEqual(self.stock().quantity, 6)

    def test_reference_of_another_device_is_quarantined(self):
        op = self.adjust_op()
        op['payload']['adjustment']['reference'] = 'ADJ-ZZZZ-1'
        self.assertEqual(self.one(op)['code'], 'reference_mismatch')

    def test_other_branch_stock_is_never_touched(self):
        self.one(self.adjust_op(delta=-2))
        self.assertEqual(Stock.objects.get(product=self.product, location=self.other_loc).quantity, 99)

    def test_clock_in_past_is_flagged(self):
        from unittest import mock
        from datetime import timedelta
        with mock.patch('Sync.v2_ingest.CLOCK_PAST_LIMIT', timedelta(days=31)):
            res = self.one(self.adjust_op(occurred='2020-01-20T08:30:00.000Z'))
        self.assertIn('clock_in_past', [f['code'] for f in res['result']['flags']])
        self.assertEqual(self.stock().quantity, 5)
