"""Sync v2: applying operations uploaded by a shop device.

Every operation is applied in its own transaction and is idempotent on its
``op_id``. A repeat of an applied operation returns the stored answer and
changes nothing. Money arrives as integer cents; the server never trusts a
client-supplied cost, and recomputes totals itself.

Offline sales follow the approved rules: price-rule violations and stock
shortfalls are accepted and *flagged* (they already happened at the counter);
only malformed or unattributable operations are quarantined.
"""
import hashlib
import json
import logging
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone

from Accounts.models import User
from Core.models import AuditLog
from Inventory.models import (
    Product, Purchase, PurchaseItem, Stock, StockAdjustment, StockMovement, StockTransaction, Supplier,
)
from Sales.models import Customer, Sale, SaleItem
from Sales.pricing import (
    bundle_unit_floor, can_approve_discounts, can_override_selling_price, needs_approval,
    record_price_override,
)
from Sales.signals import _get_or_create_location

from .models import Device, StockConflict, SyncOperation

logger = logging.getLogger(__name__)

SUPPORTED_SCHEMA = 1
MAX_CENTS = 99_999_999_999  # fits Decimal(12, 2)
MAX_QTY = 1_000_000
MAX_LINES = 200
CLOCK_FUTURE_TOLERANCE = timedelta(minutes=10)
# A phone is blocked after 30 days offline, so a sale older than this was
# dated by a wrong clock. It is kept (the sale happened) and flagged.
CLOCK_PAST_LIMIT = timedelta(days=31)
# 'OTHER' is mobile money (EcoCash and the like), as online sales record it (phone testing, 10 Dec).
OFFLINE_PAYMENT_METHODS = ('CASH', 'CARD', 'OTHER')

ACKED = 'ACKED'
QUARANTINED = 'QUARANTINED'
RETRY = 'RETRY'


class OpRejected(Exception):
    """The operation cannot be applied as sent. ``retry`` means try again later."""

    def __init__(self, code, message, retry=False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry = retry


# --- small validators -------------------------------------------------------

def _obj(value, name):
    if not isinstance(value, dict):
        raise OpRejected('malformed', f'{name} must be an object.')
    return value


def _int(value, name, lo=0, hi=MAX_CENTS):
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise OpRejected('malformed', f'{name} must be a whole number between {lo} and {hi}.')
    return value


def _text(value, name, max_len, allow_blank=False):
    if not isinstance(value, str):
        raise OpRejected('malformed', f'{name} must be text.')
    value = value.strip()
    if not value and not allow_blank:
        raise OpRejected('malformed', f'{name} is required.')
    if len(value) > max_len:
        raise OpRejected('malformed', f'{name} is too long (maximum {max_len}).')
    return value


def _uuid(value, name):
    if not isinstance(value, str):
        raise OpRejected('malformed', f'{name} must be a UUID.')
    try:
        return uuid.UUID(value)
    except ValueError:
        raise OpRejected('malformed', f'{name} must be a UUID.')


def _money(cents) -> Decimal:
    return (Decimal(cents) / Decimal(100)).quantize(Decimal('0.01'))


def _parse_time(value, name):
    if not isinstance(value, str):
        raise OpRejected('malformed', f'{name} must be a timestamp.')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise OpRejected('malformed', f'{name} must be an ISO timestamp.')
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    return parsed


def payload_hash(payload) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


# --- shared lookups ---------------------------------------------------------

def _resolve_actor(device, server_id):
    if isinstance(server_id, bool) or not isinstance(server_id, int):
        raise OpRejected('unknown_actor', 'The operation does not say which user performed it.')
    from Core.models import BusinessMembership
    actor = User.objects.filter(pk=server_id).first()
    # The actor must be a member of the device's business. A user of another
    # business gets the same answer as a user who does not exist (no leak).
    # Inactive memberships still count: a sale made offline before the person
    # was deactivated must not be lost.
    membership = (
        BusinessMembership.objects.filter(user=actor, business_id=device.business_id).first()
        if actor is not None else None
    )
    if actor is None or membership is None:
        raise OpRejected('unknown_actor', 'The user who performed this operation does not exist on the server.')
    branch_ok = (
        actor.branch_id == device.branch_id
        or membership.role in BusinessMembership.BUSINESS_WIDE_ROLES
        or membership.branches.filter(pk=device.branch_id).exists()
    )
    if not branch_ok:
        raise OpRejected('actor_wrong_branch', 'This user does not belong to the device\'s branch.')
    return actor


def _find_customer(device, ref):
    """Server customer for a ``{local_id, server_id}`` reference, or None."""
    if ref is None:
        return None
    ref = _obj(ref, 'customer')
    server_id = ref.get('server_id')
    if server_id is not None:
        customer = Customer.objects.filter(pk=_int(server_id, 'customer.server_id', 1)).first()
        if customer is None:
            raise OpRejected('unknown_customer', 'The customer no longer exists on the server.')
        return customer
    local_id = _uuid(ref.get('local_id'), 'customer.local_id')
    customer = Customer.objects.filter(client_id=local_id).first()
    if customer is not None:
        return customer
    # The customer may have been linked to an existing record with another id.
    done = (
        SyncOperation.objects.filter(
            sync_device=device, op_type='customer.create', status='SUCCESS',
            payload__customer__id=str(local_id),
        ).order_by('-id').first()
    )
    if done and done.result_json and done.result_json.get('server_id'):
        customer = Customer.objects.filter(pk=done.result_json['server_id']).first()
        if customer:
            return customer
    raise OpRejected('customer_not_synced', 'The customer has not reached the server yet.', retry=True)


# --- customer.create --------------------------------------------------------

def apply_customer_create(device, op, actor):
    if not actor.has_permission_for('sales', 'write'):
        raise OpRejected('permission', 'This user may not add customers.')
    c = _obj(_obj(op.payload, 'payload').get('customer'), 'customer')
    client_id = _uuid(c.get('id'), 'customer.id')
    name = _text(c.get('name'), 'name', 255)
    email = _text(c.get('email'), 'email', 254).lower()
    phone = _text(c.get('phone'), 'phone', 20)
    address = _text(c.get('address'), 'address', 5000)
    city = _text(c.get('city', ''), 'city', 100, allow_blank=True)
    tax_id = _text(c.get('tax_id', ''), 'tax_id', 50, allow_blank=True)
    credit_cents = _int(c.get('credit_limit_cents', 0), 'credit_limit_cents')
    try:
        validate_email(email)
    except ValidationError:
        raise OpRejected('malformed', 'The e-mail address is not valid.')

    # Per business (V8): a phone never links to, or learns of, another
    # business's customer.
    existing = Customer.objects.filter(client_id=client_id, business_id=device.business_id).first()
    linked = False
    if existing is None:
        existing = Customer.objects.filter(
            email__iexact=email, business_id=device.business_id
        ).order_by('pk').first()
        linked = existing is not None
    if existing is not None:
        return {
            'server_id': existing.pk,
            'client_id': str(existing.client_id),
            'linked_existing': linked,
            'flags': ['customer_linked_to_existing'] if linked else [],
        }

    customer = Customer.objects.create(
        business_id=device.business_id,
        client_id=client_id, name=name, email=email, phone=phone, address=address,
        city=city, tax_id=tax_id, credit_limit=_money(credit_cents),
        device_id=device.device_code, source_device='mobile-pos',
        created_by=actor, updated_by=actor,
    )
    return {
        'server_id': customer.pk, 'client_id': str(customer.client_id),
        'linked_existing': False, 'flags': [],
    }


# --- sale.create ------------------------------------------------------------

def apply_sale_create(device, op, actor):
    body = _obj(op.payload, 'payload')
    s = _obj(body.get('sale'), 'sale')
    raw_items = body.get('items')
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_LINES:
        raise OpRejected('malformed', f'A sale needs between 1 and {MAX_LINES} items.')

    sale_client_id = _uuid(s.get('id'), 'sale.id')
    receipt_no = _text(s.get('receipt_no'), 'receipt_no', 100)
    device_seq = _int(s.get('device_seq'), 'device_seq', 1, 2_000_000_000)
    if s.get('device_code') != device.device_code:
        raise OpRejected('device_mismatch', 'The sale was made on a different device.')
    occurred_at = _parse_time(s.get('occurred_at'), 'occurred_at')
    method = s.get('payment_method')
    if method not in OFFLINE_PAYMENT_METHODS:
        raise OpRejected('malformed', 'Offline sales support cash, card and mobile money only.')
    claimed_total = _int(s.get('total_cents'), 'total_cents')
    received = s.get('amount_received_cents')
    if method == 'CASH':
        received = _int(received, 'amount_received_cents')
    change = _int(s.get('change_cents', 0), 'change_cents')
    # A discount beyond the limit approved on the till by a manager, admin or
    # the owner (PIN checked on the phone; decision 2026-12-11).
    approved_by = s.get('discount_approved_by')
    if approved_by is not None and (isinstance(approved_by, bool) or not isinstance(approved_by, int)):
        raise OpRejected('malformed', 'discount_approved_by must be a user id.')

    # Receipt numbers carry the device code, so a device can never take a
    # number that belongs to another device's range.
    if not receipt_no.startswith(f'SALE-{device.device_code}-'):
        raise OpRejected('receipt_mismatch', 'The receipt number does not belong to this device.')

    existing = Sale.objects.filter(client_id=sale_client_id).first()
    if existing is not None:
        # A repeat of this device's own sale is acknowledged again. A sale id
        # that belongs to another device is never answered: that would show
        # one device another device's sale.
        if existing.device_id != device.device_code:
            raise OpRejected('sale_id_clash', 'This sale id is already used by another device.')
        return _sale_result(existing, [], [])
    if Sale.objects.filter(reference=receipt_no).exists():
        raise OpRejected('receipt_clash', f'Receipt {receipt_no} already exists with different contents.')

    cashier = _obj(s.get('cashier') or {}, 'cashier')
    if cashier.get('server_id') is not None and cashier.get('server_id') != actor.pk:
        raise OpRejected('actor_mismatch', 'The sale cashier does not match the operation owner.')

    customer = _find_customer(device, s.get('customer'))

    flags = []
    approver = None
    if approved_by is not None:
        from Core.models import BusinessMembership
        member = BusinessMembership.objects.filter(
            user_id=approved_by, business_id=device.business_id,
        ).select_related('user').first()
        approver = member.user if member else None
        if approver is None or not can_approve_discounts(approver, device.business_id):
            flags.append({
                'code': 'discount_approver_invalid',
                'detail': 'The person named as approving the discount may not approve discounts.',
            })
            approver = None
    now = timezone.now()
    if occurred_at > now + CLOCK_FUTURE_TOLERANCE:
        flags.append({'code': 'clock_in_future', 'detail': 'The phone clock was ahead; the upload time was used.'})
        occurred_at = now
    elif occurred_at < now - CLOCK_PAST_LIMIT:
        days = (now - occurred_at).days
        flags.append({
            'code': 'clock_in_past',
            'detail': f'The sale is dated {days} days before it arrived. The phone clock was probably behind.',
        })
    if s.get('clock_suspect') is True:
        flags.append({'code': 'clock_suspect', 'detail': 'The phone clock looked wrong when this sale was made.'})
    if not actor.is_active:
        flags.append({'code': 'inactive_actor', 'detail': 'The cashier is deactivated on the server.'})
    # The sale already happened and money changed hands, so it is recorded and
    # flagged for review rather than thrown away.
    if not actor.has_permission_for('sales', 'write'):
        flags.append({
            'code': 'actor_cannot_sell',
            'detail': f'{actor.full_name or actor.username} does not have permission to make sales.',
        })

    # Resolve lines.
    lines = []
    for index, raw in enumerate(raw_items):
        raw = _obj(raw, f'items[{index}]')
        product_id = _int(raw.get('product_server_id'), f'items[{index}].product_server_id', 1)
        product = Product.objects.filter(pk=product_id).first()
        if product is None:
            raise OpRejected('unknown_product', f'Item {index + 1}: the product does not exist on the server.')
        lines.append({
            'item_client_id': _uuid(raw.get('id'), f'items[{index}].id'),
            'product': product,
            'quantity': _int(raw.get('quantity'), f'items[{index}].quantity', 1, MAX_QTY),
            'unit_cents': _int(raw.get('unit_price_cents'), f'items[{index}].unit_price_cents'),
            'list_cents': _int(raw.get('list_price_cents'), f'items[{index}].list_price_cents'),
            'bundle_quantity': raw.get('bundle_quantity'),
            'bundle_cents': raw.get('bundle_price_cents'),
        })
        if (lines[-1]['bundle_quantity'] is None) != (lines[-1]['bundle_cents'] is None):
            raise OpRejected('malformed', f'Item {index + 1}: bundle quantity and price must both be set.')
        if lines[-1]['bundle_quantity'] is not None:
            _int(lines[-1]['bundle_quantity'], 'bundle_quantity', 2, MAX_QTY)
            _int(lines[-1]['bundle_cents'], 'bundle_price_cents')

    # Create the sale. Stock is deducted inline below, so the background
    # inventory task must never run for it.
    sale = Sale.objects.create(
        reference=receipt_no, client_id=sale_client_id, customer=customer, sold_by=actor,
        branch=device.branch, pos_terminal=device.terminal,
        status=Sale.COMPLETED, payment_status=Sale.PAID, payment_method=method,
        amount_received=_money(received) if method == 'CASH' else None,
        change_amount=_money(change),
        inventory_completed=True, inventory_sync_status='SUCCESS',
        notes='', device_id=device.device_code, source_device='mobile-pos',
        created_by=actor, updated_by=actor,
    )
    items = []
    for line in lines:
        product = line['product']
        item = SaleItem.objects.create(
            client_id=line['item_client_id'], sale=sale, product=product, quantity=line['quantity'],
            unit_price=_money(line['unit_cents']), list_price=_money(line['list_cents']),
            bundle_quantity=line['bundle_quantity'],
            bundle_price=_money(line['bundle_cents']) if line['bundle_cents'] is not None else None,
        )
        items.append(item)

        if line['unit_cents'] != line['list_cents']:
            flags.append({
                'code': 'price_override', 'product_id': product.pk,
                'detail': f'{product.name} was sold at a price different from the list price.',
            })
            record_price_override(sale, item, item.list_price, actor, approver)
            raised = item.unit_price > item.list_price
            if raised and not can_override_selling_price(actor):
                flags.append({
                    'code': 'price_override_forbidden', 'product_id': product.pk,
                    'detail': f'{actor.full_name or actor.username} may not raise prices.',
                })
            big_discount = not raised and needs_approval(product, item.unit_price, item.list_price)
            approved = can_override_selling_price(actor) or approver is not None
            if big_discount and not approved:
                flags.append({
                    'code': 'discount_not_approved', 'product_id': product.pk,
                    'detail': f'{product.name} was discounted beyond the limit without a manager\'s approval.',
                })
            floor = bundle_unit_floor(product)
            if floor is not None and item.unit_price < floor and not approved:
                flags.append({
                    'code': 'price_below_minimum', 'product_id': product.pk,
                    'detail': f'{product.name} was sold below the bundle minimum of {floor} per unit.',
                })
        if item.list_price != product.selling_price:
            flags.append({
                'code': 'list_price_stale', 'product_id': product.pk,
                'detail': f'{product.name} changed price on the server since the phone last synced.',
            })
        if not product.is_active:
            flags.append({
                'code': 'inactive_product', 'product_id': product.pk,
                'detail': f'{product.name} is no longer active.',
            })

    server_total = sum((i.line_total for i in items), Decimal('0.00'))
    if _money(claimed_total) != server_total.quantize(Decimal('0.01')):
        flags.append({
            'code': 'total_mismatch',
            'detail': f'The phone calculated {_money(claimed_total)}, the server calculated {server_total}.',
        })

    conflicts, stock_after = _deduct_stock(device, op, sale, items, actor, occurred_at)
    for conflict in conflicts:
        flags.append({
            'code': 'stock_shortfall', 'product_id': conflict['product_server_id'],
            'detail': f"Only {conflict['available']} in stock; {conflict['requested']} sold.",
        })

    # Keep reports honest: the sale belongs to the day it happened.
    Sale.objects.filter(pk=sale.pk).update(created_at=occurred_at)
    sale.created_at = occurred_at

    Device.objects.filter(pk=device.pk).update(
        last_receipt_seq=max(device.last_receipt_seq, device_seq), last_sync_at=now,
    )
    if flags:
        AuditLog.objects.create(
            action=AuditLog.CREATE, model_label=Sale._meta.label, object_pk=str(sale.pk),
            object_repr=f'Offline sale {sale.reference} accepted with flags',
            changes={'flags': flags, 'device': device.device_code}, actor=actor, branch=device.branch,
        )
    return _sale_result(sale, flags, conflicts, stock_after)


def _deduct_stock(device, op, sale, items, actor, occurred_at):
    """Deduct stock at the branch location. Overselling is allowed and recorded."""
    location = _get_or_create_location(branch=device.branch)
    if location is None:
        raise OpRejected('no_location', 'The branch has no stock location.', retry=True)

    wanted = OrderedDict()
    for item in items:
        entry = wanted.setdefault(item.product_id, {'product': item.product, 'quantity': 0})
        entry['quantity'] += item.quantity

    conflicts = []
    stock_after = []
    for product_id in sorted(wanted):  # fixed order avoids deadlocks between devices
        product, quantity = wanted[product_id]['product'], wanted[product_id]['quantity']
        stock, _ = Stock.objects.select_for_update().get_or_create(
            product=product, location=location, defaults={'quantity': 0, 'reserved_quantity': 0},
        )
        before = stock.quantity
        after = before - quantity
        update_fields = ['quantity']
        stock.quantity = after
        if after < 0:
            shortfall = quantity - max(before, 0)
            stock.is_oversold = True
            update_fields.append('is_oversold')
            StockConflict.objects.create(
                operation=op, product=product, location=location,
                quantity_before=before, quantity_requested=quantity, shortfall=shortfall,
            )
            conflicts.append({
                'product_server_id': product.pk, 'product_name': product.name,
                'requested': quantity, 'available': max(before, 0), 'shortfall': shortfall,
            })
        stock.save(update_fields=update_fields)

        movement = StockMovement.objects.create(
            product=product, location=location, branch=device.branch,
            quantity_before=before, quantity_delta=-quantity, quantity_after=after,
            movement_type='SALE', reference_type='Sale', reference_id=str(sale.client_id),
            device_id=device.device_code, source_device='mobile-pos',
            created_by=actor, updated_by=actor,
        )
        txn = StockTransaction.objects.create(
            product=product, location=location, branch=device.branch, pos_terminal=device.terminal,
            transaction_type=StockTransaction.OUT, quantity=-quantity, reference=sale.reference,
            notes=f'Offline sale {sale.reference} from device {device.device_code}',
            created_by=actor, updated_by=actor,
        )
        StockMovement.objects.filter(pk=movement.pk).update(created_at=occurred_at)
        StockTransaction.objects.filter(pk=txn.pk).update(created_at=occurred_at)
        stock_after.append({
            'product_server_id': product.pk, 'location_server_id': location.pk, 'quantity': after,
        })
    return conflicts, stock_after


def _sale_result(sale, flags, conflicts, stock_after=()):
    return {
        'server_id': sale.pk,
        'client_id': str(sale.client_id),
        'reference': sale.reference,
        'flags': flags,
        'stock_conflicts': conflicts,
        'stock_after': list(stock_after),
    }


# --- purchase.create / stock_adjustment.create -------------------------------

def _event_clock(occurred_at, now, claimed_suspect, what):
    """Clock flags shared by operations other than sales. Returns (time, flags)."""
    flags = []
    if occurred_at > now + CLOCK_FUTURE_TOLERANCE:
        flags.append({'code': 'clock_in_future', 'detail': 'The phone clock was ahead; the upload time was used.'})
        occurred_at = now
    elif occurred_at < now - CLOCK_PAST_LIMIT:
        flags.append({
            'code': 'clock_in_past',
            'detail': f'The {what} is dated {(now - occurred_at).days} days before it arrived. '
                      'The phone clock was probably behind.',
        })
    if claimed_suspect is True:
        flags.append({'code': 'clock_suspect', 'detail': f'The phone clock looked wrong when this {what} was made.'})
    return occurred_at, flags


def _apply_stock_change(device, op, actor, product, location, delta, movement_type, reference_type,
                        reference_id, txn_type, txn_reference, notes, occurred_at):
    """Change one stock row by ``delta`` and record the movement and transaction.

    Returns (before, after, conflict). A decrease that leaves the stock below
    zero is allowed (the work already happened): the row is marked oversold and
    a conflict is kept for the owner.
    """
    stock, _ = Stock.objects.select_for_update().get_or_create(
        product=product, location=location, defaults={'quantity': 0, 'reserved_quantity': 0},
    )
    before = stock.quantity
    after = before + delta
    conflict = None
    update_fields = ['quantity']
    stock.quantity = after
    if after < 0:
        stock.is_oversold = True
        update_fields.append('is_oversold')
    if after < 0 and delta < 0:
        requested = -delta
        conflict = StockConflict.objects.create(
            operation=op, product=product, location=location, quantity_before=before,
            quantity_requested=requested, shortfall=requested - max(before, 0),
        )
    stock.save(update_fields=update_fields)
    movement = StockMovement.objects.create(
        product=product, location=location, branch=device.branch,
        quantity_before=before, quantity_delta=delta, quantity_after=after,
        movement_type=movement_type, reference_type=reference_type, reference_id=str(reference_id),
        device_id=device.device_code, source_device='mobile-pos', created_by=actor, updated_by=actor,
    )
    txn = StockTransaction.objects.create(
        product=product, location=location, branch=device.branch, pos_terminal=device.terminal,
        transaction_type=txn_type, quantity=delta, reference=txn_reference, notes=notes,
        created_by=actor, updated_by=actor,
    )
    StockMovement.objects.filter(pk=movement.pk).update(created_at=occurred_at)
    StockTransaction.objects.filter(pk=txn.pk).update(created_at=occurred_at)
    return before, after, conflict


def apply_purchase_create(device, op, actor):
    body = _obj(op.payload, 'payload')
    p = _obj(body.get('purchase'), 'purchase')
    raw_items = body.get('items')
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_LINES:
        raise OpRejected('malformed', f'A purchase needs between 1 and {MAX_LINES} items.')

    client_id = _uuid(p.get('id'), 'purchase.id')
    reference = _text(p.get('reference'), 'reference', 100)
    if not reference.startswith(f'PO-{device.device_code}-'):
        raise OpRejected('reference_mismatch', 'The purchase reference does not belong to this device.')
    occurred_at = _parse_time(p.get('occurred_at'), 'occurred_at')
    notes = _text(p.get('notes', ''), 'notes', 5000, allow_blank=True)
    delivery = p.get('delivery_date')
    delivery_date = None
    if delivery not in (None, ''):
        try:
            delivery_date = datetime.strptime(_text(delivery, 'delivery_date', 10), '%Y-%m-%d').date()
        except ValueError:
            raise OpRejected('malformed', 'delivery_date must be YYYY-MM-DD.')

    existing = Purchase.objects.filter(client_id=client_id).first()
    if existing is not None:
        if existing.device_id != device.device_code:
            raise OpRejected('purchase_id_clash', 'This purchase id is already used by another device.')
        return {'server_id': existing.pk, 'client_id': str(existing.client_id),
                'reference': existing.reference, 'flags': [], 'stock_after': []}
    if Purchase.objects.filter(reference=reference).exists():
        raise OpRejected('reference_clash', f'Purchase {reference} already exists with different contents.')

    supplier_ref = _obj(p.get('supplier'), 'supplier')
    supplier = Supplier.objects.filter(pk=_int(supplier_ref.get('server_id'), 'supplier.server_id', 1)).first()
    if supplier is None:
        raise OpRejected('unknown_supplier', 'The supplier does not exist on the server.')

    lines, seen = [], set()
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
        lines.append({
            'client_id': _uuid(raw.get('id'), f'items[{index}].id'),
            'product': product,
            'quantity': _int(raw.get('quantity'), f'items[{index}].quantity', 1, MAX_QTY),
            'cost_cents': _int(raw.get('cost_cents'), f'items[{index}].cost_cents'),
        })

    now = timezone.now()
    occurred_at, flags = _event_clock(occurred_at, now, p.get('clock_suspect'), 'purchase')
    if not actor.is_active:
        flags.append({'code': 'inactive_actor', 'detail': 'The user is deactivated on the server.'})
    if not actor.has_permission_for('purchases', 'write'):
        flags.append({
            'code': 'actor_cannot_purchase',
            'detail': f'{actor.full_name or actor.username} does not have permission to record purchases.',
        })
    if not supplier.is_active:
        flags.append({'code': 'inactive_supplier', 'detail': f'{supplier.name} is deactivated on the server.'})
    for line in lines:
        if not line['product'].is_active:
            flags.append({
                'code': 'inactive_product', 'product_id': line['product'].pk,
                'detail': f"{line['product'].name} is no longer active.",
            })

    # The goods are already on the shelf, so the purchase is received at once
    # (the same as a purchase entered on the web). Product cost is not changed.
    purchase = Purchase.objects.create(
        client_id=client_id, branch=device.branch, supplier=supplier, reference=reference,
        status=Purchase.RECEIVED, delivery_date=delivery_date, notes=notes,
        device_id=device.device_code, source_device='mobile-pos', created_by=actor, updated_by=actor,
    )
    location = _get_or_create_location(branch=device.branch)
    if location is None:
        raise OpRejected('no_location', 'The branch has no stock location.', retry=True)
    stock_after = []
    for line in sorted(lines, key=lambda l: l['product'].pk):  # fixed order avoids deadlocks
        PurchaseItem.objects.create(
            client_id=line['client_id'], purchase=purchase, product=line['product'],
            quantity=line['quantity'], cost_price=_money(line['cost_cents']),
            received_quantity=line['quantity'],
        )
        _, after, _ = _apply_stock_change(
            device, op, actor, line['product'], location, line['quantity'],
            'PURCHASE', 'Purchase', client_id, StockTransaction.IN, reference,
            f'Purchase from {supplier.name} (device {device.device_code})', occurred_at,
        )
        stock_after.append({
            'product_server_id': line['product'].pk, 'location_server_id': location.pk, 'quantity': after,
        })
    Purchase.objects.filter(pk=purchase.pk).update(created_at=occurred_at)
    Device.objects.filter(pk=device.pk).update(last_sync_at=now)
    if flags:
        AuditLog.objects.create(
            action=AuditLog.CREATE, model_label=Purchase._meta.label, object_pk=str(purchase.pk),
            object_repr=f'Offline purchase {purchase.reference} accepted with flags',
            changes={'flags': flags, 'device': device.device_code}, actor=actor, branch=device.branch,
        )
    return {
        'server_id': purchase.pk, 'client_id': str(purchase.client_id), 'reference': purchase.reference,
        'flags': flags, 'stock_after': stock_after,
    }


def apply_stock_adjustment_create(device, op, actor):
    body = _obj(op.payload, 'payload')
    a = _obj(body.get('adjustment'), 'adjustment')
    client_id = _uuid(a.get('id'), 'adjustment.id')
    reference = _text(a.get('reference', ''), 'reference', 100, allow_blank=True)
    if reference and not reference.startswith(f'ADJ-{device.device_code}-'):
        raise OpRejected('reference_mismatch', 'The adjustment reference does not belong to this device.')
    reason = _text(a.get('reason'), 'reason', 255)
    notes = _text(a.get('notes', ''), 'notes', 5000, allow_blank=True)
    delta = _int(a.get('delta'), 'delta', -MAX_QTY, MAX_QTY)
    if delta == 0:
        raise OpRejected('malformed', 'An adjustment must change the quantity.')
    phone_before = _int(a.get('quantity_before'), 'quantity_before', -MAX_QTY, MAX_QTY)
    occurred_at = _parse_time(a.get('occurred_at'), 'occurred_at')

    existing = StockAdjustment.objects.filter(client_id=client_id).first()
    if existing is not None:
        if existing.device_id != device.device_code:
            raise OpRejected('adjustment_id_clash', 'This adjustment id is already used by another device.')
        return {'server_id': existing.pk, 'client_id': str(existing.client_id), 'flags': [], 'stock_after': []}

    product = Product.objects.filter(pk=_int(a.get('product_server_id'), 'product_server_id', 1)).first()
    if product is None:
        raise OpRejected('unknown_product', 'The product does not exist on the server.')

    now = timezone.now()
    occurred_at, flags = _event_clock(occurred_at, now, a.get('clock_suspect'), 'adjustment')
    if not actor.is_active:
        flags.append({'code': 'inactive_actor', 'detail': 'The user is deactivated on the server.'})
    if not actor.has_permission_for('stock_adjustments', 'write'):
        flags.append({
            'code': 'actor_cannot_adjust',
            'detail': f'{actor.full_name or actor.username} does not have permission to adjust stock.',
        })
    if not product.is_active:
        flags.append({
            'code': 'inactive_product', 'product_id': product.pk,
            'detail': f'{product.name} is no longer active.',
        })

    location = _get_or_create_location(branch=device.branch)
    if location is None:
        raise OpRejected('no_location', 'The branch has no stock location.', retry=True)
    # The change is applied as a difference, not as "set to N": other sales may
    # have reached the server since the phone counted.
    before, after, conflict = _apply_stock_change(
        device, op, actor, product, location, delta, 'ADJUSTMENT', 'StockAdjustment', client_id,
        StockTransaction.ADJUSTMENT, reference or f'ADJ-{device.device_code}-{str(client_id)[:8].upper()}',
        reason if not notes else f'{reason}\n{notes}', occurred_at,
    )
    if before != phone_before:
        flags.append({
            'code': 'stock_differs', 'product_id': product.pk,
            'detail': f'{product.name}: the phone expected {phone_before} but the server had {before}. '
                      f'The change of {delta:+d} was applied, giving {after}.',
        })
    if conflict is not None:
        flags.append({
            'code': 'stock_shortfall', 'product_id': product.pk,
            'detail': f'{product.name}: the adjustment leaves the server stock below zero ({after}).',
        })
    adjustment = StockAdjustment.objects.create(
        client_id=client_id, product=product, location=location, branch=device.branch,
        pos_terminal=device.terminal, quantity_before=before, quantity_after=after, quantity_delta=delta,
        reason=reason, reference=reference, notes=notes,
        device_id=device.device_code, source_device='mobile-pos', created_by=actor, updated_by=actor,
    )
    StockAdjustment.objects.filter(pk=adjustment.pk).update(created_at=occurred_at)
    Device.objects.filter(pk=device.pk).update(last_sync_at=now)
    if flags:
        AuditLog.objects.create(
            action=AuditLog.CREATE, model_label=StockAdjustment._meta.label, object_pk=str(adjustment.pk),
            object_repr=f'Offline stock adjustment for {product.name} accepted with flags',
            changes={'flags': flags, 'device': device.device_code}, actor=actor, branch=device.branch,
        )
    return {
        'server_id': adjustment.pk, 'client_id': str(adjustment.client_id), 'flags': flags,
        'stock_after': [{'product_server_id': product.pk, 'location_server_id': location.pk, 'quantity': after}],
    }


HANDLERS = {
    'customer.create': apply_customer_create,
    'sale.create': apply_sale_create,
    'purchase.create': apply_purchase_create,
    'stock_adjustment.create': apply_stock_adjustment_create,
}

# Quotations and invoices live in their own module. Imported here, after the
# helpers above exist, because that module imports them back.
from .v2_documents import DOCUMENT_HANDLERS  # noqa: E402

HANDLERS.update(DOCUMENT_HANDLERS)

from .v2_laybys import LAYBY_HANDLERS  # noqa: E402

HANDLERS.update(LAYBY_HANDLERS)

from .v2_reference import REFERENCE_HANDLERS  # noqa: E402

HANDLERS.update(REFERENCE_HANDLERS)


# --- the batch entry point --------------------------------------------------

# D21 (Phase 7): new business transactions are blocked after the licence's
# grace period or on suspension. Customers, suppliers, categories, places,
# quotations and cancellations are not blocked.
LICENSED_OPERATIONS = frozenset({
    'sale.create', 'sales_return.create', 'purchase.create', 'stock_adjustment.create',
    'invoice.create', 'invoice.approve', 'quotation.convert', 'layby.create', 'layby.payment',
})


def _operation_time(payload):
    """The phone's (server-corrected) time of the operation, if it sent one."""
    candidates = [payload.get('occurred_at')]
    candidates += [v.get('occurred_at') for v in payload.values() if isinstance(v, dict)]
    for value in candidates:
        if isinstance(value, str):
            try:
                return _parse_time(value, 'occurred_at')
            except OpRejected:
                return None
    return None


def _check_licence(device, op_type, payload):
    if op_type not in LICENSED_OPERATIONS:
        return
    from Licensing.android import LicenceBlocked, assert_can_transact
    try:
        assert_can_transact(device.business_id, occurred_at=_operation_time(payload))
    except LicenceBlocked as exc:
        # Kept on the phone and retried: it is accepted once the licence is renewed.
        raise OpRejected('licence_blocked', str(exc), retry=True)


def process_operation(device, raw):
    """Apply one uploaded operation. Always returns a result dict, never raises."""
    op_id = None
    try:
        raw = _obj(raw, 'operation')
        op_id = _uuid(raw.get('op_id'), 'op_id')
        op_type = raw.get('type')
        handler = HANDLERS.get(op_type)
        if handler is None:
            raise OpRejected('unknown_type', f'Operation type {op_type!r} is not supported.')
        schema = raw.get('schema_version', SUPPORTED_SCHEMA)
        if schema != SUPPORTED_SCHEMA:
            raise OpRejected('unsupported_schema', 'This app version is not supported. Update the app.')
        payload = raw.get('payload')
        _obj(payload, 'payload')
    except OpRejected as exc:
        return _answer(op_id, QUARANTINED, exc.code, exc.message)

    try:
        if not SyncOperation.objects.filter(operation_id=op_id, status='SUCCESS').exists():
            _check_licence(device, op_type, payload)
    except OpRejected as exc:
        return _answer(op_id, RETRY, exc.code, exc.message)

    digest = payload_hash(payload)
    try:
        with transaction.atomic():
            # One device's operations are applied one at a time.
            locked = Device.objects.select_for_update().get(pk=device.pk)
            if locked.status != 'ACTIVE':
                raise OpRejected('device_not_active', 'This device is no longer registered.')

            op = SyncOperation.objects.filter(operation_id=op_id).first()
            if op is not None:
                if op.sync_device_id != locked.pk or op.payload_hash != digest:
                    raise OpRejected('op_id_reused', 'This operation id was used for different data.')
                if op.status == 'SUCCESS':
                    return _answer(op_id, ACKED, None, None, op.result_json, duplicate=True)
            else:
                op = SyncOperation(operation_id=op_id, sync_device=locked)
            op.device_id = locked.device_code
            op.entity_type = op_type.split('.')[0]
            op.action = op_type.split('.')[1]
            op.op_type = op_type
            op.payload = payload
            op.payload_hash = digest
            op.schema_version = raw.get('schema_version', SUPPORTED_SCHEMA)
            op.status = 'PROCESSING'
            op.attempt_count = (op.attempt_count or 0) + 1
            op.last_attempt_at = timezone.now()
            op.actor = _resolve_actor(locked, raw.get('actor_server_id'))
            op.save()

            result = handler(locked, op, op.actor)
            op.status = 'SUCCESS'
            op.result_json = result
            op.applied_at = op.synced_at = timezone.now()
            op.error_message = None
            op.save()
            return _answer(op_id, ACKED, None, None, result)
    except OpRejected as exc:
        if not exc.retry and exc.code not in ('op_id_reused', 'device_not_active'):
            _remember_failure(device, op_id, op_type, payload, digest, exc)
        return _answer(op_id, RETRY if exc.retry else QUARANTINED, exc.code, exc.message)
    except IntegrityError as exc:
        logger.warning('Integrity error applying %s: %s', op_id, exc)
        return _answer(op_id, RETRY, 'conflict_retry', 'The server was busy with a conflicting change. Try again.')
    except Exception:
        logger.exception('Unexpected error applying sync operation %s', op_id)
        return _answer(op_id, RETRY, 'server_error', 'The server could not process this operation. Try again later.')


def _remember_failure(device, op_id, op_type, payload, digest, exc):
    """Keep a record of a rejected operation (the failed attempt itself was rolled back)."""
    try:
        with transaction.atomic():
            SyncOperation.objects.update_or_create(
                operation_id=op_id,
                defaults={
                    'sync_device': device, 'device_id': device.device_code,
                    'entity_type': op_type.split('.')[0], 'action': op_type.split('.')[1],
                    'op_type': op_type, 'payload': payload, 'payload_hash': digest,
                    'status': 'FAILED', 'error_message': f'{exc.code}: {exc.message}'[:2000],
                    'last_attempt_at': timezone.now(),
                },
            )
    except Exception:
        logger.exception('Could not record rejected sync operation %s', op_id)


def _answer(op_id, status, code, message, result=None, duplicate=False):
    answer = {'op_id': str(op_id) if op_id else None, 'status': status, 'duplicate': duplicate}
    if code:
        answer['code'] = code
        answer['message'] = message
    if result is not None:
        answer['result'] = result
    return answer
