"""Sync v2 operations for lay-bys and sales returns made on a phone.

Imported only by ``v2_ingest`` (which registers ``LAYBY_HANDLERS``).

Lay-bys reserve no stock, on the phone or on the server (approved decision):
a lay-by is a payment plan, and the goods leave stock only when they are sold.

Same rules as the other offline operations: idempotent on the record's
``client_id``, work that already happened is accepted and flagged, and an
operation that can never be valid is quarantined. Payments are the one
exception to "accept": a payment on a lay-by that is already closed is
quarantined, because recording it would reopen the lay-by.
"""
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from Inventory.models import StockTransaction
from Sales.models import Layby, LaybyItem, LaybyPayment, Return, ReturnItem, Sale, SaleItem
from Sales.signals import _get_or_create_location

from .models import Device
from .v2_documents import (
    _actor_flags, _audit, _date, _parse_lines, _require_customer, _require_sales_write,
)
from .v2_ingest import (
    MAX_CENTS, OpRejected, _apply_stock_change, _event_clock, _int, _money, _obj, _parse_time, _text, _uuid,
)

PAYMENT_METHODS = ('CASH', 'CARD')
REFUND_METHODS = ('CASH', 'CARD')


def _branch_layby(device, raw_id, lock=True):
    """A lay-by of this device's branch, found by the id the phone knows it by."""
    client_id = _uuid(raw_id, 'layby_id')
    qs = Layby.objects.select_for_update() if lock else Layby.objects
    layby = qs.filter(client_id=client_id).first()
    if layby is None:
        raise OpRejected('layby_not_synced', 'The lay-by has not reached the server yet.', retry=True)
    if layby.branch_id not in (None, device.branch_id):
        raise OpRejected('layby_wrong_branch', 'This lay-by belongs to a different branch.')
    return layby


# --- layby.create -----------------------------------------------------------

def apply_layby_create(device, op, actor):
    body = _obj(op.payload, 'payload')
    lb = _obj(body.get('layby'), 'layby')
    client_id = _uuid(lb.get('id'), 'layby.id')
    reference = _text(lb.get('reference'), 'reference', 100)
    if not reference.startswith(f'LB-{device.device_code}-'):
        raise OpRejected('reference_mismatch', 'The lay-by reference does not belong to this device.')
    occurred_at = _parse_time(lb.get('occurred_at'), 'occurred_at')
    notes = _text(lb.get('notes', ''), 'notes', 5000, allow_blank=True)
    due_date = _date(lb.get('due_date'), 'due_date')

    existing = Layby.objects.filter(client_id=client_id).first()
    if existing is not None:
        if existing.device_id != device.device_code:
            raise OpRejected('layby_id_clash', 'This lay-by id is already used by another device.')
        return {'server_id': existing.pk, 'client_id': str(existing.client_id),
                'reference': existing.reference, 'flags': [], 'stock_after': []}
    if Layby.objects.filter(reference=reference).exists():
        raise OpRejected('reference_clash', f'Lay-by {reference} already exists with different contents.')

    customer = _require_customer(device, lb.get('customer'))
    if not customer.is_active:
        raise OpRejected('inactive_customer', f'Customer "{customer.name}" is deactivated on the server.')
    flags = []
    lines = _parse_lines(body.get('items'), actor, flags)
    now = timezone.now()
    occurred_at, clock_flags = _event_clock(occurred_at, now, lb.get('clock_suspect'), 'lay-by')
    flags.extend(clock_flags)
    _actor_flags(actor, flags)
    if due_date <= occurred_at.date():
        raise OpRejected('malformed', 'The lay-by is due on or before the day it was made.')
    total = sum((l['quantity'] * _money(l['unit_cents']) for l in lines), Decimal('0.00'))
    if total <= 0:
        raise OpRejected('malformed', 'The lay-by total must be greater than 0.')
    if due_date < now.date():
        flags.append({'code': 'due_date_passed', 'detail': 'The lay-by was already overdue when it reached the server.'})

    layby = Layby.objects.create(
        client_id=client_id, customer=customer, branch=device.branch, pos_terminal=device.terminal,
        reference=reference, status=Layby.ACTIVE, total_amount=total, due_date=due_date, notes=notes,
        device_id=device.device_code, source_device='mobile-pos', created_by=actor, updated_by=actor,
    )
    for line in lines:
        LaybyItem.objects.create(
            client_id=line['client_id'], layby=layby, product=line['product'],
            quantity=line['quantity'], unit_price=_money(line['unit_cents']),
        )
    Layby.objects.filter(pk=layby.pk).update(created_at=occurred_at)
    Device.objects.filter(pk=device.pk).update(last_sync_at=now)
    _audit(Layby, layby, f'Offline lay-by {reference} accepted with flags', flags, device, actor)
    return {'server_id': layby.pk, 'client_id': str(client_id), 'reference': reference,
            'flags': flags, 'stock_after': []}


# --- layby.payment ----------------------------------------------------------

def apply_layby_payment(device, op, actor):
    body = _obj(op.payload, 'payload')
    p = _obj(body.get('payment'), 'payment')
    client_id = _uuid(p.get('id'), 'payment.id')
    method = p.get('method')
    if method not in PAYMENT_METHODS:
        raise OpRejected('malformed', 'Offline lay-by payments support cash and card only.')
    amount_cents = _int(p.get('amount_cents'), 'amount_cents', 1, MAX_CENTS)
    reference = _text(p.get('reference', ''), 'reference', 100, allow_blank=True)
    occurred_at = _parse_time(p.get('occurred_at'), 'occurred_at')
    _require_sales_write(actor)

    existing = LaybyPayment.objects.filter(client_id=client_id).first()
    if existing is not None:
        if existing.device_id != device.device_code:
            raise OpRejected('payment_id_clash', 'This payment id is already used by another device.')
        return {'server_id': existing.pk, 'client_id': str(existing.client_id), 'flags': [], 'stock_after': [],
                'layby_status': existing.layby.status}

    layby = _branch_layby(device, p.get('layby_id'))
    if layby.status != Layby.ACTIVE:
        raise OpRejected(
            'layby_closed',
            f'Lay-by {layby.reference} is {layby.get_status_display().lower()} on the server, so the '
            'payment could not be recorded. The money was taken at the counter and must be put right.',
        )

    now = timezone.now()
    occurred_at, flags = _event_clock(occurred_at, now, p.get('clock_suspect'), 'payment')
    if not actor.is_active:
        flags.append({'code': 'inactive_actor', 'detail': 'The user is deactivated on the server.'})
    amount = _money(amount_cents)
    balance = layby.balance
    if amount > balance:
        flags.append({
            'code': 'overpaid',
            'detail': f'{amount} was paid but only {balance} was owing on {layby.reference}. '
                      'The difference must be refunded.',
        })

    payment = LaybyPayment.objects.create(
        client_id=client_id, layby=layby, branch=device.branch, pos_terminal=device.terminal,
        amount=amount, reference=reference, payment_method=method,
        device_id=device.device_code, source_device='mobile-pos', created_by=actor, updated_by=actor,
    )
    LaybyPayment.objects.filter(pk=payment.pk).update(created_at=occurred_at)
    Device.objects.filter(pk=device.pk).update(last_sync_at=now)
    _audit(LaybyPayment, payment, f'Offline payment on {layby.reference} accepted with flags', flags, device, actor)
    layby.refresh_from_db()
    return {'server_id': payment.pk, 'client_id': str(client_id), 'flags': flags, 'stock_after': [],
            'layby_status': layby.status}


# --- layby.cancel -----------------------------------------------------------

def apply_layby_cancel(device, op, actor):
    body = _obj(op.payload, 'payload')
    reason = _text(body.get('reason', ''), 'reason', 1000, allow_blank=True)
    occurred_at = _parse_time(body.get('occurred_at'), 'occurred_at')
    _require_sales_write(actor)
    layby = _branch_layby(device, body.get('layby_id'))
    result = {'server_id': layby.pk, 'client_id': str(layby.client_id), 'flags': [], 'stock_after': []}
    if layby.status in (Layby.CANCELLED, Layby.REFUNDED):
        return result
    if layby.status != Layby.ACTIVE:
        raise OpRejected(
            'layby_state',
            f'Lay-by {layby.reference} is {layby.get_status_display().lower()} on the server, so it cannot be cancelled.',
        )
    now = timezone.now()
    occurred_at, flags = _event_clock(occurred_at, now, body.get('clock_suspect'), 'cancellation')
    paid = layby.total_paid
    if paid > 0:
        flags.append({
            'code': 'refund_due',
            'detail': f'The customer has paid {paid} on {layby.reference}. Any refund is handled in the office.',
        })
    layby.status = Layby.CANCELLED
    layby.updated_by = actor
    if reason:
        layby.notes = f'{layby.notes}\nCancelled on {device.device_code}: {reason}'.strip()
    layby.save(update_fields=['status', 'updated_by', 'notes', 'updated_at'])
    _audit(Layby, layby, f'Offline cancellation of {layby.reference} accepted with flags', flags, device, actor)
    result['flags'] = flags
    return result


# --- sales_return.create ----------------------------------------------------

def apply_sales_return_create(device, op, actor):
    body = _obj(op.payload, 'payload')
    r = _obj(body.get('return'), 'return')
    raw_items = body.get('items')
    client_id = _uuid(r.get('id'), 'return.id')
    reference = _text(r.get('reference'), 'reference', 100)
    if not reference.startswith(f'SR-{device.device_code}-'):
        raise OpRejected('reference_mismatch', 'The return reference does not belong to this device.')
    reason = _text(r.get('reason'), 'reason', 1000)
    notes = _text(r.get('notes', ''), 'notes', 5000, allow_blank=True)
    refund_method = r.get('refund_method')
    if refund_method not in REFUND_METHODS:
        raise OpRejected('malformed', 'Offline refunds support cash and card only.')
    occurred_at = _parse_time(r.get('occurred_at'), 'occurred_at')
    claimed_refund = _int(r.get('refund_cents'), 'refund_cents')
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 200:
        raise OpRejected('malformed', 'A return needs between 1 and 200 items.')
    _require_sales_write(actor)

    existing = Return.objects.filter(client_id=client_id).first()
    if existing is not None:
        if not existing.return_number.startswith(f'SR-{device.device_code}-'):
            raise OpRejected('return_id_clash', 'This return id is already used by another device.')
        return {'server_id': existing.pk, 'client_id': str(existing.client_id),
                'reference': existing.return_number, 'flags': [], 'stock_after': []}
    if Return.objects.filter(return_number=reference).exists():
        raise OpRejected('reference_clash', f'Return {reference} already exists with different contents.')

    sale_id = _uuid(r.get('sale_id'), 'return.sale_id')
    sale = Sale.objects.select_for_update().filter(client_id=sale_id).first()
    if sale is None:
        raise OpRejected('sale_not_synced', 'The sale has not reached the server yet.', retry=True)
    if sale.device_id != device.device_code or sale.source_device != 'mobile-pos':
        raise OpRejected('sale_not_owned', 'This sale was not made on this device.')
    if sale.status != Sale.COMPLETED:
        raise OpRejected('sale_state', f'The sale is {sale.status.lower()}, so it cannot be returned.')

    sold = {}
    for item in sale.items.select_related('product'):
        sold.setdefault(item.product_id, []).append(item)
    returned = dict(
        ReturnItem.objects.filter(
            return_record__sale=sale, return_record__return_type='SALES',
            return_record__status__in=('PENDING', 'APPROVED', 'COMPLETED'),
        ).values_list('product_id').annotate(total=Sum('quantity'))
    )

    lines, seen = [], set()
    for index, raw in enumerate(raw_items):
        raw = _obj(raw, f'items[{index}]')
        product_id = _int(raw.get('product_server_id'), f'items[{index}].product_server_id', 1)
        if product_id in seen:
            raise OpRejected('malformed', f'Item {index + 1}: the same product appears twice.')
        seen.add(product_id)
        if product_id not in sold:
            raise OpRejected('product_not_on_sale', f'Item {index + 1}: the product was not on this sale.')
        quantity = _int(raw.get('quantity'), f'items[{index}].quantity', 1, 1_000_000)
        bought = sum(i.quantity for i in sold[product_id])
        already = returned.get(product_id, 0)
        if quantity > bought - already:
            raise OpRejected(
                'return_exceeds_sale',
                f'Item {index + 1}: {sold[product_id][0].product.name} was sold {bought} time(s) and '
                f'{already} already returned; {quantity} cannot be returned.',
            )
        # The refund is what the customer actually paid per unit, bundle prices and discounts included.
        paid = sum(i.line_total for i in sold[product_id])
        unit = (paid / bought).quantize(Decimal('0.01'))
        lines.append({
            'client_id': _uuid(raw.get('id'), f'items[{index}].id'),
            'product': sold[product_id][0].product,
            'quantity': quantity,
            'unit_price': unit,
            'reason': _text(raw.get('reason', reason), f'items[{index}].reason', 100, allow_blank=True) or reason[:100],
        })

    now = timezone.now()
    occurred_at, flags = _event_clock(occurred_at, now, r.get('clock_suspect'), 'return')
    if not actor.is_active:
        flags.append({'code': 'inactive_actor', 'detail': 'The user is deactivated on the server.'})
    total = sum((l['quantity'] * l['unit_price'] for l in lines), Decimal('0.00'))
    if _money(claimed_refund) != total:
        flags.append({
            'code': 'refund_differs',
            'detail': f'The phone refunded {_money(claimed_refund)}, the server calculated {total}.',
        })
    location = _get_or_create_location(branch=device.branch)
    if location is None:
        raise OpRejected('no_location', 'The branch has no stock location.', retry=True)

    ret = Return.objects.create(
        client_id=client_id, return_number=reference, return_type='SALES', sale=sale, customer=sale.customer,
        branch=device.branch, pos_terminal=device.terminal, status='COMPLETED', reason=reason, notes=notes,
        total_amount=total, refund_amount=total, refund_method=refund_method,
        approved_by=actor, approved_at=occurred_at, created_by=actor, updated_by=actor,
    )
    stock_after = []
    for line in sorted(lines, key=lambda l: l['product'].pk):  # fixed order avoids deadlocks
        ReturnItem.objects.create(
            client_id=line['client_id'], return_record=ret, product=line['product'],
            quantity=line['quantity'], unit_price=line['unit_price'], reason=line['reason'],
        )
        _, after, _ = _apply_stock_change(
            device, op, actor, line['product'], location, line['quantity'], 'RETURN', 'Return', client_id,
            StockTransaction.RETURN, reference, f'Return {reference} of sale {sale.reference} (device {device.device_code})',
            occurred_at,
        )
        stock_after.append({
            'product_server_id': line['product'].pk, 'location_server_id': location.pk, 'quantity': after,
        })
    Return.objects.filter(pk=ret.pk).update(created_at=occurred_at)
    Device.objects.filter(pk=device.pk).update(last_sync_at=now)
    _audit(Return, ret, f'Offline return {reference} accepted with flags', flags, device, actor)
    return {'server_id': ret.pk, 'client_id': str(client_id), 'reference': reference,
            'flags': flags, 'stock_after': stock_after}


LAYBY_HANDLERS = {
    'layby.create': apply_layby_create,
    'layby.payment': apply_layby_payment,
    'layby.cancel': apply_layby_cancel,
    'sales_return.create': apply_sales_return_create,
}
