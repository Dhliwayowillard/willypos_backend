"""
Selling-price rules for point-of-sale sale lines.

The backend is the authority for what a cashier may charge:

* A line priced at the product's catalogue ``selling_price`` is always allowed.
* A *higher* price is an override only users who may manage product prices
  (``inventory`` write: owner, Administrators, Managers, superusers) can make.
* A *lower* price (a discount) is allowed for anyone who may sell when it is at
  most ``DISCOUNT_LIMIT_PERCENT`` (20%) off and not below the bundle floor
  (decision 2026-12-11). A bigger discount, or one below the bundle floor,
  needs a manager, admin or owner: the seller themself, or an approver who
  confirmed it at the till (``discount_approval_token`` online, the approver's
  id on offline sales).
* The bundle floor is the product's bundle price **per unit**.
  ``Product.bundle_price`` is the total for ``Product.bundle_quantity`` units, so
  the per-unit floor is ``bundle_price / bundle_quantity`` rounded *up* to the
  cent. Rounding up makes the floor exact: ``p >= floor`` holds precisely when
  ``p >= bundle_price / bundle_quantity``. Products without a bundle have no
  floor beyond the existing "not negative" rule.

Violations are reported as one structured payload listing every bad line, so
the app can show them without parsing text.
"""

from decimal import Decimal, ROUND_CEILING

from django.core import signing

from rest_framework import serializers, status
from rest_framework.exceptions import APIException

from Core.models import AuditLog
from Inventory.models import Product

CENT = Decimal('0.01')

PRICE_INVALID = 'price_invalid'
PRICE_BELOW_MINIMUM = 'price_below_minimum'
PRICE_OVERRIDE_FORBIDDEN = 'price_override_forbidden'
DISCOUNT_NEEDS_APPROVAL = 'discount_needs_approval'

#: Biggest discount (percent off the list price) anyone who sells may give alone.
DISCOUNT_LIMIT_PERCENT = Decimal('20')
APPROVAL_SALT = 'willypos.discount-approval'
APPROVAL_MAX_AGE_SECONDS = 10 * 60

_price_field = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0)


def can_override_selling_price(user) -> bool:
    """Whether ``user`` may sell at a price other than the catalogue price."""
    return bool(user and user.is_authenticated and user.has_permission_for('inventory', 'write'))


def discount_floor(list_price) -> Decimal:
    """Lowest unit price within the discount limit (rounded up to the cent)."""
    factor = (Decimal('100') - DISCOUNT_LIMIT_PERCENT) / Decimal('100')
    return (Decimal(list_price) * factor).quantize(CENT, rounding=ROUND_CEILING)


def needs_approval(product, price, list_price=None) -> bool:
    """A lower price beyond what any seller may give alone."""
    base = Decimal(product.selling_price if list_price is None else list_price)
    price = Decimal(price)
    if price >= base:
        return False
    floor = bundle_unit_floor(product)
    return price < discount_floor(base) or (floor is not None and price < floor)


def can_approve_discounts(user, business_id=None) -> bool:
    """Managers, admins and the owner (inventory write) of the business."""
    if not can_override_selling_price(user):
        return False
    if business_id is None or user.is_superuser:
        return True
    from Core.models import BusinessMembership
    return BusinessMembership.objects.filter(user=user, business_id=business_id, is_active=True).exists()


def make_approval_token(approver, business_id) -> str:
    return signing.dumps({'a': approver.pk, 'b': business_id}, salt=APPROVAL_SALT)


def approver_from_token(token, business_id):
    """The approving user for a valid, unexpired token of this business, else None."""
    if not token:
        return None
    try:
        data = signing.loads(str(token), salt=APPROVAL_SALT, max_age=APPROVAL_MAX_AGE_SECONDS)
    except signing.BadSignature:
        return None
    # Strict: a token is only good in the business it was made for.
    if data.get('b') != business_id:
        return None
    from Accounts.models import User
    approver = User.objects.filter(pk=data.get('a'), is_active=True).first()
    return approver if approver and can_approve_discounts(approver, business_id) else None


def bundle_unit_floor(product) -> Decimal | None:
    """Lowest permitted unit price implied by the product's bundle, or None."""
    quantity = product.bundle_quantity
    price = product.bundle_price
    if not quantity or quantity <= 1 or price is None:
        return None
    floor = (Decimal(price) / Decimal(quantity)).quantize(CENT, rounding=ROUND_CEILING)
    return floor if floor > 0 else None


class PricingRuleError(APIException):
    """Rejected sale prices. ``detail`` is ``{code, detail, items: [...]}``."""

    default_code = PRICE_INVALID

    def __init__(self, violations, status_code):
        super().__init__()
        self.status_code = status_code
        message = violations[0]['detail']
        if len(violations) > 1:
            message += f' {len(violations) - 1} more item(s) also need attention.'
        # Keep the payload as plain JSON (DRF would stringify the numbers).
        self.detail = {
            'code': violations[0]['code'],
            'detail': message,
            'items': violations,
        }


def _money(value: Decimal) -> str:
    return f'{Decimal(value).quantize(CENT):,.2f}'


def _violation(index, product, code, message, submitted, floor=None):
    return {
        'index': index,
        'product_id': product.id if product else None,
        'product_name': product.name if product else None,
        'code': code,
        'detail': message,
        'submitted_price': submitted,
        'catalog_price': str(product.selling_price) if product else None,
        'minimum_price': str(floor) if floor is not None else None,
    }


def validate_sale_prices(raw_items, user, approver=None) -> None:
    """Reject the whole sale if any line breaks the price rules.

    ``approver`` is a manager/admin/owner who approved bigger discounts at the
    till (from ``discount_approval_token``). Lines that are not well-formed
    objects or reference unknown products are left to the regular item
    validation, which already reports them.
    """
    violations = []
    may_override = can_override_selling_price(user)
    approved = may_override or approver is not None

    for index, raw in enumerate(raw_items or []):
        if not isinstance(raw, dict):
            continue
        try:
            product = Product.objects.filter(pk=int(raw.get('product'))).first()
        except (TypeError, ValueError):
            product = None
        if product is None:
            continue

        submitted = raw.get('unit_price')
        try:
            price = _price_field.run_validation(submitted)
        except serializers.ValidationError as exc:
            reason = ' '.join(str(m) for m in exc.detail).rstrip('.')
            violations.append(_violation(
                index, product, PRICE_INVALID,
                f'Invalid selling price for {product.name}: {reason}.',
                None if submitted is None else str(submitted),
            ))
            continue

        if price == product.selling_price:
            continue  # catalogue price: not an override

        if price > product.selling_price:
            if not may_override:
                violations.append(_violation(
                    index, product, PRICE_OVERRIDE_FORBIDDEN,
                    f'You do not have permission to raise the selling price of {product.name}. '
                    f'Its current price is ${_money(product.selling_price)}.',
                    str(price),
                ))
            continue

        if needs_approval(product, price) and not approved:
            floor = bundle_unit_floor(product)
            lowest = discount_floor(product.selling_price)
            if floor is not None and floor > lowest:
                lowest = floor
            violations.append(_violation(
                index, product, DISCOUNT_NEEDS_APPROVAL,
                f'The discount on {product.name} needs a manager, admin or owner: '
                f'more than {DISCOUNT_LIMIT_PERCENT:.0f}% off or below the bundle price. '
                f'Lowest price without approval: ${_money(lowest)}.',
                str(price), lowest,
            ))

    if violations:
        forbidden = any(v['code'] in (PRICE_OVERRIDE_FORBIDDEN, DISCOUNT_NEEDS_APPROVAL) for v in violations)
        raise PricingRuleError(
            violations,
            status.HTTP_403_FORBIDDEN if forbidden else status.HTTP_400_BAD_REQUEST,
        )


def record_price_override(sale, sale_item, catalog_price, actor, approver=None) -> None:
    """Audit-trail entry for a line sold at a non-catalogue price."""
    floor = bundle_unit_floor(sale_item.product)
    changes = {
        'unit_price': {'from': str(catalog_price), 'to': str(sale_item.unit_price)},
        'sale_reference': {'from': None, 'to': sale.reference},
        'product': {'from': None, 'to': sale_item.product.name},
        'quantity': {'from': None, 'to': sale_item.quantity},
    }
    if floor is not None:
        changes['minimum_unit_price'] = {'from': None, 'to': str(floor)}
    if approver is not None and getattr(approver, 'pk', None) != getattr(actor, 'pk', None):
        changes['discount_approved_by'] = {
            'from': None, 'to': getattr(approver, 'full_name', '') or approver.email or str(approver.pk),
        }
        changes['discount_approved_by_id'] = {'from': None, 'to': approver.pk}
    AuditLog.objects.create(
        action=AuditLog.UPDATE,
        model_label=sale_item._meta.label,
        object_pk=str(sale_item.pk),
        object_repr=f'Price override: {sale_item.product.name} on {sale.reference}',
        changes=changes,
        actor=actor if getattr(actor, 'pk', None) else None,
        branch=sale.branch,
    )
