"""Sync v2 operations for quotations and invoices made on a phone.

Imported only by ``v2_ingest`` (which registers ``DOCUMENT_HANDLERS``).

Rules shared with the other offline operations:

* every operation is idempotent (the record is found again by ``client_id``);
* work that already happened is accepted and flagged, never thrown away;
* a document, or a step on it, that can never be valid is quarantined.

Documents that were made on the phone are the only ones it can act on, so the
follow-up operations look the document up by the phone's ``client_id`` and
refuse one that belongs to another device.
"""
from datetime import datetime

from django.utils import timezone

from Core.models import AuditLog
from Inventory.models import Product
from Sales.invoicing import (
    InvoiceWorkflowError, _create_sale, can_approve_invoices, cancel_invoice, create_invoice, record_history,
)
from Sales.models import Invoice, InvoiceStatusHistory, Quotation, QuotationItem, Sale
from Sales.pricing import bundle_unit_floor, can_override_selling_price

from .models import Device
from .v2_ingest import (
    MAX_LINES, MAX_QTY, OpRejected, _deduct_stock, _event_clock, _find_customer, _int, _money, _obj,
    _parse_time, _text, _uuid,
)


# --- helpers ----------------------------------------------------------------

def _parse_lines(raw_items, actor, flags):
    """Validate document lines. Price breaks are flagged, bad data is rejected."""
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_LINES:
        raise OpRejected('malformed', f'A document needs between 1 and {MAX_LINES} items.')
    lines, seen = [], set()
    may_override = can_override_selling_price(actor)
    for index, raw in enumerate(raw_items):
        raw = _obj(raw, f'items[{index}]')
        product = Product.objects.filter(
            pk=_int(raw.get('product_server_id'), f'items[{index}].product_server_id', 1),
        ).first()
        if product is None:
            raise OpRejected('unknown_product', f'Item {index + 1}: the product does not exist on the server.')
        if product.pk in seen:
            raise OpRejected('malformed', f'Item {index + 1}: the same product appears twice.')
        seen.add(product.pk)
        if not product.is_active:
            raise OpRejected('inactive_product', f'{product.name} is no longer active.')
        line = {
            'client_id': _uuid(raw.get('id'), f'items[{index}].id'),
            'product': product,
            'quantity': _int(raw.get('quantity'), f'items[{index}].quantity', 1, MAX_QTY),
            'unit_cents': _int(raw.get('unit_price_cents'), f'items[{index}].unit_price_cents'),
            'list_cents': _int(raw.get('list_price_cents'), f'items[{index}].list_price_cents'),
        }
        lines.append(line)
        if line['unit_cents'] != line['list_cents']:
            flags.append({
                'code': 'price_override', 'product_id': product.pk,
                'detail': f'{product.name} was priced differently from the list price.',
            })
            if not may_override:
                flags.append({
                    'code': 'price_override_forbidden', 'product_id': product.pk,
                    'detail': f'{actor.full_name or actor.username} may not change prices.',
                })
            floor = bundle_unit_floor(product)
            if floor is not None and _money(line['unit_cents']) < floor:
                flags.append({
                    'code': 'price_below_minimum', 'product_id': product.pk,
                    'detail': f'{product.name} was priced below the bundle minimum of {floor} per unit.',
                })
        if _money(line['list_cents']) != product.selling_price:
            flags.append({
                'code': 'list_price_stale', 'product_id': product.pk,
                'detail': f'{product.name} changed price on the server since the phone last synced.',
            })
    return lines


def _actor_flags(actor, flags, scope='sales'):
    if not actor.is_active:
        flags.append({'code': 'inactive_actor', 'detail': 'The user is deactivated on the server.'})
    if not actor.has_permission_for(scope, 'write'):
        flags.append({
            'code': 'actor_cannot_sell',
            'detail': f'{actor.full_name or actor.username} does not have permission to make sales documents.',
        })


def _audit(model, obj, text, flags, device, actor):
    if flags:
        AuditLog.objects.create(
            action=AuditLog.CREATE, model_label=model._meta.label, object_pk=str(obj.pk),
            object_repr=text, changes={'flags': flags, 'device': device.device_code},
            actor=actor, branch=device.branch,
        )


def _own_quotation(device, raw_id):
    client_id = _uuid(raw_id, 'quotation_id')
    quotation = Quotation.objects.select_for_update().filter(client_id=client_id).first()
    if quotation is None:
        raise OpRejected('quotation_not_synced', 'The quotation has not reached the server yet.', retry=True)
    if quotation.device_id != device.device_code:
        raise OpRejected('quotation_not_owned', 'This quotation was not made on this device.')
    return quotation


def _own_invoice(device, raw_id):
    client_id = _uuid(raw_id, 'invoice_id')
    invoice = Invoice.objects.select_for_update().filter(client_id=client_id).first()
    if invoice is None:
        raise OpRejected('invoice_not_synced', 'The invoice has not reached the server yet.', retry=True)
    if invoice.device_id != device.device_code:
        raise OpRejected('invoice_not_owned', 'This invoice was not made on this device.')
    return invoice


def _date(value, name):
    try:
        return datetime.strptime(_text(value, name, 10), '%Y-%m-%d').date()
    except ValueError:
        raise OpRejected('malformed', f'{name} must be YYYY-MM-DD.')


def _require_customer(device, ref):
    if ref is None:
        raise OpRejected('malformed', 'A customer is required.')
    return _find_customer(device, ref)


def _require_sales_write(actor):
    if not actor.has_permission_for('sales', 'write'):
        raise OpRejected('permission', 'This user may not work with quotations and invoices.')


# --- quotation.create -------------------------------------------------------

def apply_quotation_create(device, op, actor):
    body = _obj(op.payload, 'payload')
    q = _obj(body.get('quotation'), 'quotation')
    client_id = _uuid(q.get('id'), 'quotation.id')
    reference = _text(q.get('reference'), 'reference', 100)
    if not reference.startswith(f'QUO-{device.device_code}-'):
        raise OpRejected('reference_mismatch', 'The quotation reference does not belong to this device.')
    occurred_at = _parse_time(q.get('occurred_at'), 'occurred_at')
    notes = _text(q.get('notes', ''), 'notes', 5000, allow_blank=True)
    valid_until = _date(q.get('valid_until'), 'valid_until')

    existing = Quotation.objects.filter(client_id=client_id).first()
    if existing is not None:
        if existing.device_id != device.device_code:
            raise OpRejected('quotation_id_clash', 'This quotation id is already used by another device.')
        return {'server_id': existing.pk, 'client_id': str(existing.client_id),
                'reference': existing.reference, 'flags': [], 'stock_after': []}
    if Quotation.objects.filter(reference=reference).exists():
        raise OpRejected('reference_clash', f'Quotation {reference} already exists with different contents.')

    customer = _require_customer(device, q.get('customer'))
    if not customer.is_active:
        raise OpRejected('inactive_customer', f'Customer "{customer.name}" is deactivated on the server.')
    flags = []
    lines = _parse_lines(body.get('items'), actor, flags)
    now = timezone.now()
    occurred_at, clock_flags = _event_clock(occurred_at, now, q.get('clock_suspect'), 'quotation')
    flags.extend(clock_flags)
    _actor_flags(actor, flags)
    if valid_until < occurred_at.date():
        raise OpRejected('malformed', 'The quotation is valid until a date before it was made.')

    quotation = Quotation.objects.create(
        client_id=client_id, customer=customer, branch=device.branch, pos_terminal=device.terminal,
        created_by=actor, updated_by=actor, reference=reference, status=Quotation.PENDING,
        valid_until=valid_until, notes=notes, device_id=device.device_code, source_device='mobile-pos',
    )
    for line in lines:
        QuotationItem.objects.create(
            client_id=line['client_id'], quotation=quotation, product=line['product'],
            quantity=line['quantity'], unit_price=_money(line['unit_cents']),
        )
    Quotation.objects.filter(pk=quotation.pk).update(created_at=occurred_at)
    Device.objects.filter(pk=device.pk).update(last_sync_at=now)
    _audit(Quotation, quotation, f'Offline quotation {reference} accepted with flags', flags, device, actor)
    return {'server_id': quotation.pk, 'client_id': str(client_id), 'reference': reference,
            'flags': flags, 'stock_after': []}


# --- quotation.respond ------------------------------------------------------

def apply_quotation_respond(device, op, actor):
    body = _obj(op.payload, 'payload')
    decision = body.get('decision')
    if decision not in (Quotation.ACCEPTED, Quotation.REJECTED):
        raise OpRejected('malformed', 'decision must be ACCEPTED or REJECTED.')
    occurred_at = _parse_time(body.get('occurred_at'), 'occurred_at')
    _require_sales_write(actor)
    quotation = _own_quotation(device, body.get('quotation_id'))

    result = {'server_id': quotation.pk, 'client_id': str(quotation.client_id), 'flags': [], 'stock_after': []}
    if quotation.status == decision:
        return result
    if quotation.status != Quotation.PENDING:
        raise OpRejected(
            'quotation_state',
            f'The quotation is already {quotation.get_status_display().lower()} on the server.',
        )
    occurred_at, flags = _event_clock(occurred_at, timezone.now(), None, 'answer')
    if decision == Quotation.ACCEPTED and occurred_at.date() > quotation.valid_until:
        flags.append({'code': 'quotation_expired', 'detail': 'The quotation had expired when it was accepted.'})
    quotation.status = decision
    quotation.updated_by = actor
    quotation.save(update_fields=['status', 'updated_by', 'updated_at'])
    result['flags'] = flags
    return result


# --- quotation.convert ------------------------------------------------------

def apply_quotation_convert(device, op, actor):
    body = _obj(op.payload, 'payload')
    inv = _obj(body.get('invoice'), 'invoice')
    invoice_client_id = _uuid(inv.get('id'), 'invoice.id')
    reference = _text(inv.get('reference'), 'invoice.reference', 100)
    if not reference.startswith(f'INV-{device.device_code}-'):
        raise OpRejected('reference_mismatch', 'The invoice reference does not belong to this device.')
    occurred_at = _parse_time(body.get('occurred_at'), 'occurred_at')
    _require_sales_write(actor)
    quotation = _own_quotation(device, body.get('quotation_id'))

    existing = Invoice.objects.filter(client_id=invoice_client_id).first()
    if existing is not None:
        if existing.device_id != device.device_code or quotation.invoice_id != existing.pk:
            raise OpRejected('invoice_id_clash', 'This invoice id is already used.')
        return {'server_id': existing.pk, 'client_id': str(existing.client_id),
                'reference': existing.reference, 'flags': [], 'stock_after': []}
    if quotation.invoice_id or quotation.is_converted:
        raise OpRejected('already_converted', 'The quotation was already converted to an invoice.')
    if quotation.status != Quotation.ACCEPTED:
        raise OpRejected(
            'quotation_state',
            f'The quotation is {quotation.get_status_display().lower()}, so it cannot be converted.',
        )
    if Invoice.objects.filter(reference=reference).exists():
        raise OpRejected('reference_clash', f'Invoice {reference} already exists with different contents.')

    now = timezone.now()
    occurred_at, flags = _event_clock(occurred_at, now, None, 'invoice')
    if occurred_at.date() > quotation.valid_until:
        flags.append({'code': 'quotation_expired', 'detail': 'The quotation had expired when it was converted.'})
    items = list(quotation.items.select_related('product').order_by('id'))
    try:
        invoice = create_invoice(
            customer=quotation.customer,
            items=[{'product': i.product, 'quantity': i.quantity, 'unit_price': i.unit_price} for i in items],
            user=actor, branch=quotation.branch, pos_terminal=quotation.pos_terminal, notes=quotation.notes,
            quotation=quotation, submit=True, client_id=invoice_client_id, reference=reference,
            device_id=device.device_code, source_device='mobile-pos',
        )
    except InvoiceWorkflowError as exc:
        raise OpRejected(exc.code, str(exc.detail))
    Invoice.objects.filter(pk=invoice.pk).update(created_at=occurred_at)
    quotation.invoice = invoice
    quotation.is_converted = True
    quotation.status = Quotation.CONVERTED
    quotation.converted_at = occurred_at
    quotation.converted_by = actor
    quotation.updated_by = actor
    quotation.save()
    _audit(Invoice, invoice, f'Offline conversion to invoice {reference} accepted with flags', flags, device, actor)
    return {'server_id': invoice.pk, 'client_id': str(invoice_client_id), 'reference': reference,
            'flags': flags, 'stock_after': []}


# --- invoice.create ---------------------------------------------------------

def apply_invoice_create(device, op, actor):
    body = _obj(op.payload, 'payload')
    i = _obj(body.get('invoice'), 'invoice')
    client_id = _uuid(i.get('id'), 'invoice.id')
    reference = _text(i.get('reference'), 'reference', 100)
    if not reference.startswith(f'INV-{device.device_code}-'):
        raise OpRejected('reference_mismatch', 'The invoice reference does not belong to this device.')
    occurred_at = _parse_time(i.get('occurred_at'), 'occurred_at')
    notes = _text(i.get('notes', ''), 'notes', 5000, allow_blank=True)

    existing = Invoice.objects.filter(client_id=client_id).first()
    if existing is not None:
        if existing.device_id != device.device_code:
            raise OpRejected('invoice_id_clash', 'This invoice id is already used by another device.')
        return {'server_id': existing.pk, 'client_id': str(existing.client_id),
                'reference': existing.reference, 'flags': [], 'stock_after': []}
    if Invoice.objects.filter(reference=reference).exists():
        raise OpRejected('reference_clash', f'Invoice {reference} already exists with different contents.')

    customer = _require_customer(device, i.get('customer'))
    flags = []
    lines = _parse_lines(body.get('items'), actor, flags)
    now = timezone.now()
    occurred_at, clock_flags = _event_clock(occurred_at, now, i.get('clock_suspect'), 'invoice')
    flags.extend(clock_flags)
    _actor_flags(actor, flags)
    try:
        invoice = create_invoice(
            customer=customer,
            items=[{
                'product': l['product'], 'quantity': l['quantity'],
                'unit_price': _money(l['unit_cents']), 'list_price': _money(l['list_cents']),
            } for l in lines],
            user=actor, branch=device.branch, pos_terminal=device.terminal, notes=notes, submit=True,
            client_id=client_id, reference=reference,
            device_id=device.device_code, source_device='mobile-pos',
        )
    except InvoiceWorkflowError as exc:
        raise OpRejected(exc.code, str(exc.detail))
    Invoice.objects.filter(pk=invoice.pk).update(created_at=occurred_at)
    Device.objects.filter(pk=device.pk).update(last_sync_at=now)
    _audit(Invoice, invoice, f'Offline invoice {reference} accepted with flags', flags, device, actor)
    return {'server_id': invoice.pk, 'client_id': str(client_id), 'reference': reference,
            'flags': flags, 'stock_after': []}


# --- invoice.approve --------------------------------------------------------

def apply_invoice_approve(device, op, actor):
    body = _obj(op.payload, 'payload')
    occurred_at = _parse_time(body.get('occurred_at'), 'occurred_at')
    if not can_approve_invoices(actor):
        raise OpRejected('permission', 'This user may not approve invoices.')
    invoice = _own_invoice(device, body.get('invoice_id'))

    if invoice.status == Invoice.APPROVED:
        return {'server_id': invoice.pk, 'client_id': str(invoice.client_id),
                'sale_server_id': invoice.sale_id, 'flags': [], 'stock_after': []}
    if invoice.status != Invoice.PENDING_APPROVAL:
        raise OpRejected(
            'invoice_state',
            f'The invoice is {invoice.get_status_display().lower()} on the server, so it cannot be approved.',
        )

    now = timezone.now()
    occurred_at, flags = _event_clock(occurred_at, now, body.get('clock_suspect'), 'approval')
    if not invoice.customer.is_active:
        flags.append({'code': 'inactive_customer', 'detail': f'{invoice.customer.name} is deactivated.'})

    sale = _create_sale(invoice, actor, now)
    sale.client_id = invoice.client_id
    sale.device_id = device.device_code
    # Not 'mobile-pos': the phone's sales report compares only sales rung up on the phone.
    sale.source_device = 'mobile-invoice'
    sale.save(update_fields=['client_id', 'device_id', 'source_device'])
    items = list(sale.items.select_related('product'))
    conflicts, stock_after = _deduct_stock(device, op, sale, items, actor, occurred_at)
    for conflict in conflicts:
        flags.append({
            'code': 'stock_shortfall', 'product_id': conflict['product_server_id'],
            'detail': f"Only {conflict['available']} in stock; {conflict['requested']} invoiced.",
        })
    Sale.objects.filter(pk=sale.pk).update(created_at=occurred_at)

    previous = invoice.status
    invoice.status = Invoice.APPROVED
    invoice.sale = sale
    invoice.approved_by = actor
    invoice.approved_at = occurred_at
    invoice.updated_by = actor
    invoice.save()
    record_history(
        invoice, InvoiceStatusHistory.APPROVED, actor, from_status=previous, to_status=invoice.status,
        sale=sale, detail={'sale_reference': sale.reference, 'offline': True, 'device': device.device_code,
                           'stock_conflicts': conflicts},
    )
    Device.objects.filter(pk=device.pk).update(last_sync_at=now)
    _audit(Invoice, invoice, f'Offline approval of {invoice.reference} accepted with flags', flags, device, actor)
    return {'server_id': invoice.pk, 'client_id': str(invoice.client_id), 'sale_server_id': sale.pk,
            'sale_reference': sale.reference, 'flags': flags, 'stock_after': stock_after}


# --- invoice.cancel ---------------------------------------------------------

def apply_invoice_cancel(device, op, actor):
    body = _obj(op.payload, 'payload')
    reason = _text(body.get('reason', ''), 'reason', 1000, allow_blank=True)
    invoice = _own_invoice(device, body.get('invoice_id'))
    result = {'server_id': invoice.pk, 'client_id': str(invoice.client_id), 'flags': [], 'stock_after': []}
    if invoice.status == Invoice.CANCELLED:
        return result
    if invoice.status not in (Invoice.PENDING_APPROVAL, Invoice.DRAFT):
        raise OpRejected(
            'invoice_state',
            f'The invoice is {invoice.get_status_display().lower()} on the server, so it cannot be cancelled.',
        )
    try:
        cancel_invoice(invoice.pk, actor, reason)
    except InvoiceWorkflowError as exc:
        raise OpRejected('permission' if exc.code == 'permission_denied' else exc.code, str(exc.detail))
    return result


DOCUMENT_HANDLERS = {
    'quotation.create': apply_quotation_create,
    'quotation.respond': apply_quotation_respond,
    'quotation.convert': apply_quotation_convert,
    'invoice.create': apply_invoice_create,
    'invoice.approve': apply_invoice_approve,
    'invoice.cancel': apply_invoice_cancel,
}
