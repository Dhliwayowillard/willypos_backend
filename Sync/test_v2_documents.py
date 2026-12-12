"""Sync v2: offline quotations and invoices (Stage 5c)."""
import uuid
from datetime import date, timedelta
from decimal import Decimal

from Inventory.models import Stock, StockMovement
from Sales.models import Invoice, InvoiceStatusHistory, Quotation, QuotationItem, Sale
from Sync.models import StockConflict
from Sync.test_v2_upload import UploadBase

OCCURRED = '2026-06-01T08:30:00.000Z'


class DocsBase(UploadBase):
    def setUp(self):
        super().setUp()
        res = self.one(self.customer_op(email='docs@example.com'))
        self.customer_pk = res['result']['server_id']
        self.n = 0

    def one(self, op):
        r = self.upload(op)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()['results'][0]

    def _op(self, type_, payload, actor=None, op_id=None, depends_on=None):
        return {
            'op_id': op_id or str(uuid.uuid4()), 'type': type_, 'schema_version': 1,
            'actor_server_id': (actor or self.cashier).pk, 'depends_on_op_id': depends_on,
            'payload': payload,
        }

    def lines(self, qty, unit_cents, list_cents, product=None, items=None):
        if items is not None:
            return items
        return [{
            'id': str(uuid.uuid4()), 'product_server_id': (product or self.product).pk,
            'quantity': qty, 'unit_price_cents': unit_cents, 'list_price_cents': list_cents,
        }]

    def quote_op(self, *, qty=2, unit_cents=1050, list_cents=1050, qid=None, reference=None,
                 valid='2099-01-01', actor=None, items=None, customer='default', occurred=OCCURRED,
                 op_id=None):
        self.n += 1
        if customer == 'default':
            customer = {'local_id': 'x', 'server_id': self.customer_pk}
        return self._op('quotation.create', {
            'quotation': {
                'id': qid or str(uuid.uuid4()),
                'reference': reference or f'QUO-{self.code}-{self.n:08d}',
                'customer': customer, 'valid_until': valid, 'notes': 'n',
                'occurred_at': occurred, 'clock_suspect': False,
            },
            'items': self.lines(qty, unit_cents, list_cents, items=items),
        }, actor, op_id)

    def respond_op(self, qid, decision, actor=None, occurred=OCCURRED):
        return self._op('quotation.respond', {
            'quotation_id': qid, 'decision': decision, 'occurred_at': occurred,
        }, actor)

    def convert_op(self, qid, iid=None, reference=None, actor=None):
        self.n += 1
        return self._op('quotation.convert', {
            'quotation_id': qid,
            'invoice': {'id': iid or str(uuid.uuid4()), 'reference': reference or f'INV-{self.code}-{self.n:08d}'},
            'occurred_at': OCCURRED,
        }, actor)

    def invoice_op(self, *, qty=2, unit_cents=1050, list_cents=1050, iid=None, reference=None,
                   actor=None, items=None, customer='default', op_id=None):
        self.n += 1
        if customer == 'default':
            customer = {'local_id': 'x', 'server_id': self.customer_pk}
        return self._op('invoice.create', {
            'invoice': {
                'id': iid or str(uuid.uuid4()),
                'reference': reference or f'INV-{self.code}-{self.n:08d}',
                'customer': customer, 'notes': 'n', 'occurred_at': OCCURRED, 'clock_suspect': False,
            },
            'items': self.lines(qty, unit_cents, list_cents, items=items),
        }, actor, op_id)

    def approve_op(self, iid, actor=None, op_id=None):
        return self._op('invoice.approve', {'invoice_id': iid, 'occurred_at': OCCURRED}, actor or self.manager, op_id)

    def cancel_op(self, iid, actor=None, reason='changed mind'):
        return self._op('invoice.cancel', {'invoice_id': iid, 'reason': reason}, actor)

    def make_quote(self, **kw):
        qid = str(uuid.uuid4())
        res = self.one(self.quote_op(qid=qid, **kw))
        self.assertEqual(res['status'], 'ACKED', res)
        return qid

    def make_invoice(self, **kw):
        iid = str(uuid.uuid4())
        res = self.one(self.invoice_op(iid=iid, **kw))
        self.assertEqual(res['status'], 'ACKED', res)
        return iid


class QuotationCreateTests(DocsBase):
    def test_quotation_is_created_pending_with_items(self):
        res = self.one(self.quote_op(qty=3, unit_cents=900, list_cents=1050, actor=self.manager))
        self.assertEqual(res['status'], 'ACKED', res)
        q = Quotation.objects.get(pk=res['result']['server_id'])
        self.assertEqual(q.status, Quotation.PENDING)
        self.assertEqual((q.customer_id, q.branch, q.device_id), (self.customer_pk, self.branch, self.code))
        self.assertEqual(q.created_by, self.manager)
        self.assertEqual(q.valid_until, date(2099, 1, 1))
        self.assertEqual(q.created_at.isoformat()[:10], '2026-06-01')
        item = QuotationItem.objects.get(quotation=q)
        self.assertEqual((item.quantity, item.unit_price), (3, Decimal('9.00')))
        codes = [f['code'] for f in res['result']['flags']]
        self.assertIn('price_override', codes)
        self.assertNotIn('price_override_forbidden', codes)

    def test_cashier_price_change_is_flagged_as_forbidden(self):
        res = self.one(self.quote_op(unit_cents=900))
        codes = [f['code'] for f in res['result']['flags']]
        self.assertIn('price_override_forbidden', codes)
        self.assertEqual(Quotation.objects.count(), 1)

    def test_below_bundle_minimum_is_flagged(self):
        res = self.one(self.quote_op(unit_cents=500, actor=self.manager))
        self.assertIn('price_below_minimum', [f['code'] for f in res['result']['flags']])

    def test_repeats_do_not_create_a_second_quotation(self):
        op = self.quote_op()
        self.one(op)
        self.assertTrue(self.one(op)['duplicate'])
        qid = op['payload']['quotation']['id']
        again = self.one(self.quote_op(qid=qid, reference=op['payload']['quotation']['reference']))
        self.assertEqual(again['status'], 'ACKED')
        self.assertEqual(Quotation.objects.count(), 1)

    def test_bad_quotations_are_quarantined(self):
        cases = {
            'reference_mismatch': self.quote_op(reference='QUO-ZZZZ-00000001'),
            'malformed': self.quote_op(customer=None),
            'malformed ': self.quote_op(items=[]),
            'unknown_product': self.quote_op(items=[{
                'id': str(uuid.uuid4()), 'product_server_id': 99999, 'quantity': 1,
                'unit_price_cents': 1, 'list_price_cents': 1}]),
        }
        for code, op in cases.items():
            res = self.one(op)
            self.assertEqual((res['status'], res['code']), ('QUARANTINED', code.strip()), res)
        self.assertEqual(Quotation.objects.count(), 0)

    def test_valid_until_before_the_quotation_date_is_quarantined(self):
        res = self.one(self.quote_op(valid='2026-05-01'))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'malformed'))

    def test_existing_reference_is_quarantined(self):
        op = self.quote_op()
        self.one(op)
        res = self.one(self.quote_op(reference=op['payload']['quotation']['reference']))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'reference_clash'))

    def test_unsynced_customer_is_retried(self):
        res = self.one(self.quote_op(customer={'local_id': str(uuid.uuid4()), 'server_id': None}))
        self.assertEqual(res['status'], 'RETRY', res)
        self.assertEqual(Quotation.objects.count(), 0)

    def test_inactive_product_is_quarantined(self):
        self.product.is_active = False
        self.product.save()
        res = self.one(self.quote_op())
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'inactive_product'))


class QuotationFlowTests(DocsBase):
    def test_accept_and_reject(self):
        qid = self.make_quote()
        res = self.one(self.respond_op(qid, 'ACCEPTED'))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(Quotation.objects.get(client_id=qid).status, Quotation.ACCEPTED)
        self.assertEqual(self.one(self.respond_op(qid, 'ACCEPTED'))['status'], 'ACKED')
        res = self.one(self.respond_op(qid, 'REJECTED'))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'quotation_state'))
        self.assertEqual(Quotation.objects.get(client_id=qid).status, Quotation.ACCEPTED)

    def test_rejecting_a_pending_quotation(self):
        qid = self.make_quote()
        self.assertEqual(self.one(self.respond_op(qid, 'REJECTED'))['status'], 'ACKED')
        self.assertEqual(Quotation.objects.get(client_id=qid).status, Quotation.REJECTED)

    def test_bad_decision_unknown_quotation_and_other_device(self):
        qid = self.make_quote()
        self.assertEqual(self.one(self.respond_op(qid, 'MAYBE'))['code'], 'malformed')
        res = self.one(self.respond_op(str(uuid.uuid4()), 'ACCEPTED'))
        self.assertEqual((res['status'], res['code']), ('RETRY', 'quotation_not_synced'))
        Quotation.objects.filter(client_id=qid).update(device_id='ZZZZ')
        res = self.one(self.respond_op(qid, 'ACCEPTED'))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'quotation_not_owned'))

    def test_accepting_after_the_validity_date_is_flagged_but_kept(self):
        qid = self.make_quote(valid='2026-06-05')
        res = self.one(self.respond_op(qid, 'ACCEPTED', occurred='2026-06-10T08:00:00.000Z'))
        self.assertEqual(res['status'], 'ACKED')
        self.assertIn('quotation_expired', [f['code'] for f in res['result']['flags']])
        self.assertEqual(Quotation.objects.get(client_id=qid).status, Quotation.ACCEPTED)

    def test_convert_needs_an_accepted_quotation(self):
        qid = self.make_quote()
        res = self.one(self.convert_op(qid))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'quotation_state'))
        self.assertEqual(Invoice.objects.count(), 0)

    def test_convert_makes_a_pending_invoice_and_repeats_are_safe(self):
        qid = self.make_quote(qty=4)
        self.one(self.respond_op(qid, 'ACCEPTED'))
        op = self.convert_op(qid)
        res = self.one(op)
        self.assertEqual(res['status'], 'ACKED', res)
        invoice = Invoice.objects.get(pk=res['result']['server_id'])
        self.assertEqual(invoice.status, Invoice.PENDING_APPROVAL)
        self.assertEqual((invoice.device_id, invoice.created_by), (self.code, self.cashier))
        self.assertEqual(invoice.items.get().quantity, 4)
        quotation = Quotation.objects.get(client_id=qid)
        self.assertEqual((quotation.status, quotation.invoice_id, quotation.is_converted),
                         (Quotation.CONVERTED, invoice.pk, True))
        self.assertTrue(self.one(op)['duplicate'])
        again = self.one(self.convert_op(qid, iid=op['payload']['invoice']['id'],
                                          reference=op['payload']['invoice']['reference']))
        self.assertEqual(again['status'], 'ACKED')
        other = self.one(self.convert_op(qid))
        self.assertEqual((other['status'], other['code']), ('QUARANTINED', 'already_converted'))
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertEqual(Stock.objects.get(product=self.product, location=self.loc).quantity, 7)


class InvoiceCreateTests(DocsBase):
    def test_invoice_is_created_pending_without_touching_stock(self):
        res = self.one(self.invoice_op(qty=2, unit_cents=1050))
        self.assertEqual(res['status'], 'ACKED', res)
        invoice = Invoice.objects.get(pk=res['result']['server_id'])
        self.assertEqual(invoice.status, Invoice.PENDING_APPROVAL)
        self.assertEqual((invoice.branch, invoice.device_id, invoice.source_device),
                         (self.branch, self.code, 'mobile-pos'))
        self.assertEqual(invoice.created_at.isoformat()[:10], '2026-06-01')
        item = invoice.items.get()
        self.assertEqual((item.unit_price, item.list_price), (Decimal('10.50'), Decimal('10.50')))
        self.assertEqual(self.stock().quantity, 7)
        self.assertEqual(Sale.objects.count(), 0)
        self.assertTrue(InvoiceStatusHistory.objects.filter(invoice=invoice, action='CREATED').exists())

    def test_the_phone_list_price_is_kept_and_a_stale_one_flagged(self):
        res = self.one(self.invoice_op(unit_cents=900, list_cents=1000, actor=self.manager))
        item = Invoice.objects.get(pk=res['result']['server_id']).items.get()
        self.assertEqual((item.unit_price, item.list_price), (Decimal('9.00'), Decimal('10.00')))
        self.assertIn('list_price_stale', [f['code'] for f in res['result']['flags']])

    def test_repeat_and_reference_rules(self):
        op = self.invoice_op()
        self.one(op)
        self.assertTrue(self.one(op)['duplicate'])
        again = self.one(self.invoice_op(iid=op['payload']['invoice']['id'],
                                         reference=op['payload']['invoice']['reference']))
        self.assertEqual(again['status'], 'ACKED')
        clash = self.one(self.invoice_op(reference=op['payload']['invoice']['reference']))
        self.assertEqual(clash['code'], 'reference_clash')
        wrong = self.one(self.invoice_op(reference='INV-ZZZZ-00000001'))
        self.assertEqual(wrong['code'], 'reference_mismatch')
        self.assertEqual(Invoice.objects.count(), 1)

    def test_web_invoices_still_get_their_own_reference(self):
        from Sales.invoicing import create_invoice
        from Sales.models import Customer
        customer = Customer.objects.get(pk=self.customer_pk)
        invoice = create_invoice(
            customer=customer, items=[{'product': self.product, 'quantity': 1, 'unit_price': Decimal('10.50')}],
            user=self.manager, branch=self.branch,
        )
        self.assertTrue(invoice.reference.startswith('INV-'))
        self.assertIsNotNone(invoice.client_id)
        self.assertEqual(invoice.items.get().list_price, Decimal('10.50'))


class InvoiceApproveTests(DocsBase):
    def test_approval_creates_the_sale_and_takes_stock(self):
        iid = self.make_invoice(qty=2)
        res = self.one(self.approve_op(iid))
        self.assertEqual(res['status'], 'ACKED', res)
        invoice = Invoice.objects.get(client_id=iid)
        self.assertEqual(invoice.status, Invoice.APPROVED)
        self.assertEqual((invoice.approved_by, invoice.sale_id), (self.manager, res['result']['sale_server_id']))
        sale = invoice.sale
        self.assertEqual((sale.status, sale.payment_status, sale.device_id), ('COMPLETED', 'UNPAID', self.code))
        self.assertEqual(sale.total_amount, Decimal('21.00'))
        self.assertEqual(sale.created_at.isoformat()[:10], '2026-06-01')
        self.assertEqual(self.stock().quantity, 5)
        self.assertEqual(res['result']['stock_after'][0]['quantity'], 5)
        move = StockMovement.objects.get(movement_type='SALE', reference_id=str(sale.client_id))
        self.assertEqual((move.quantity_before, move.quantity_delta), (7, -2))
        history = InvoiceStatusHistory.objects.get(invoice=invoice, action='APPROVED')
        self.assertTrue(history.detail['offline'])
        self.assertEqual(res['result']['flags'], [])

    def test_approving_more_than_the_stock_is_allowed_and_flagged(self):
        iid = self.make_invoice(qty=9)
        res = self.one(self.approve_op(iid))
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertIn('stock_shortfall', [f['code'] for f in res['result']['flags']])
        self.assertEqual(self.stock().quantity, -2)
        self.assertTrue(self.stock().is_oversold)
        self.assertEqual(StockConflict.objects.count(), 1)
        self.assertEqual(Invoice.objects.get(client_id=iid).status, Invoice.APPROVED)

    def test_only_an_approver_may_approve(self):
        iid = self.make_invoice()
        res = self.one(self.approve_op(iid, actor=self.cashier))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'permission'))
        self.assertEqual(Invoice.objects.get(client_id=iid).status, Invoice.PENDING_APPROVAL)
        self.assertEqual(self.stock().quantity, 7)

    def test_repeats_never_take_stock_twice(self):
        iid = self.make_invoice(qty=2)
        op = self.approve_op(iid)
        self.one(op)
        self.assertTrue(self.one(op)['duplicate'])
        again = self.one(self.approve_op(iid))
        self.assertEqual(again['status'], 'ACKED')
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(self.stock().quantity, 5)

    def test_approving_an_unknown_invoice_waits(self):
        res = self.one(self.approve_op(str(uuid.uuid4())))
        self.assertEqual((res['status'], res['code']), ('RETRY', 'invoice_not_synced'))

    def test_create_and_approve_in_one_batch(self):
        iid = str(uuid.uuid4())
        create = self.invoice_op(iid=iid, qty=1)
        r = self.upload(create, self.approve_op(iid))
        results = r.json()['results']
        self.assertEqual([x['status'] for x in results], ['ACKED', 'ACKED'], results)
        self.assertEqual(self.stock().quantity, 6)

    def test_cancelled_invoice_cannot_be_approved_and_an_approved_one_cannot_be_cancelled(self):
        iid = self.make_invoice()
        self.assertEqual(self.one(self.cancel_op(iid))['status'], 'ACKED')
        res = self.one(self.approve_op(iid))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'invoice_state'))
        self.assertEqual(self.stock().quantity, 7)
        iid2 = self.make_invoice()
        self.one(self.approve_op(iid2))
        res = self.one(self.cancel_op(iid2))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'invoice_state'))

    def test_invoice_of_another_device_is_refused(self):
        iid = self.make_invoice()
        Invoice.objects.filter(client_id=iid).update(device_id='ZZZZ')
        res = self.one(self.approve_op(iid))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'invoice_not_owned'))


class InvoiceCancelTests(DocsBase):
    def test_creator_cancels_and_repeats_are_safe(self):
        iid = self.make_invoice()
        op = self.cancel_op(iid, reason='wrong customer')
        self.assertEqual(self.one(op)['status'], 'ACKED')
        invoice = Invoice.objects.get(client_id=iid)
        self.assertEqual((invoice.status, invoice.cancellation_reason, invoice.cancelled_by),
                         (Invoice.CANCELLED, 'wrong customer', self.cashier))
        self.assertTrue(self.one(op)['duplicate'])
        self.assertEqual(self.one(self.cancel_op(iid))['status'], 'ACKED')

    def test_someone_else_without_approval_rights_cannot_cancel(self):
        iid = self.make_invoice(actor=self.manager)
        res = self.one(self.cancel_op(iid, actor=self.cashier))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'permission'))
        self.assertEqual(Invoice.objects.get(client_id=iid).status, Invoice.PENDING_APPROVAL)
