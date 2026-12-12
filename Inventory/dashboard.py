"""Dashboard figures, computed on the server (phone test 2026-12-10).

The app used to add up the first page of several lists on the phone: the
supplier card was a fixed "1", products with no stock record were never
"out of stock", inventory value used selling prices and the activity chart
was sample data. Everything here is scoped like the screens it summarises:
stock, sales and purchases to the user's branch (business-wide roles see
all), and each figure only for a user who may read that area. Cost figures
only for users allowed to see cost prices.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, IntegerField, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from Core.access import branch_scoped_queryset

MAX_DAYS = 92
ZERO = Decimal('0.00')


def _parse(value, name):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ValidationError({name: 'Use the date format YYYY-MM-DD.'})


def resolve_period(params):
    """(start, end): start/end dates, default today; at most MAX_DAYS days."""
    today = timezone.localdate()
    start = _parse(params.get('start'), 'start')
    end = _parse(params.get('end'), 'end')
    if start is None and end is None:
        start = end = today
    start = start or end
    end = end or start
    if start > end:
        raise ValidationError({'start': 'The start date cannot be after the end date.'})
    if (end - start).days + 1 > MAX_DAYS:
        raise ValidationError({'end': f'Choose a period of at most {MAX_DAYS} days.'})
    return start, end


def _money(value):
    return str(Decimal(value or 0).quantize(Decimal('0.01')))


def build_dashboard(user, params):
    from Inventory.models import Product, Purchase, Stock, Supplier
    from Sales.models import Customer, Sale

    start, end = resolve_period(params)
    can = user.has_permission_for
    result = {'start': start.isoformat(), 'end': end.isoformat()}

    # ── Stock (scoped to the user's branch locations) ───────────────────────
    if can('inventory', 'read'):
        stock = branch_scoped_queryset(Stock.objects.all(), user, 'location__branch')
        on_hand = {
            row['product_id']: row['available']
            for row in stock.values('product_id').annotate(
                available=Sum(F('quantity') - F('reserved_quantity'), output_field=IntegerField()),
            )
        }
        active_ids = list(Product.objects.filter(is_active=True).values_list('id', flat=True))
        # A product never stocked here has no stock row: it is out of stock too.
        result['out_of_stock'] = sum(1 for pid in active_ids if (on_hand.get(pid) or 0) <= 0)
        result['products'] = len(active_ids)
        if user.can_view_cost_data():
            value = stock.filter(product__is_active=True, quantity__gt=0).aggregate(
                total=Coalesce(
                    Sum(ExpressionWrapper(F('quantity') * F('product__cost_price'),
                                          output_field=DecimalField(max_digits=18, decimal_places=2))),
                    Value(ZERO), output_field=DecimalField(max_digits=18, decimal_places=2),
                ),
            )['total']
            result['inventory_value_cost'] = _money(value)
        else:
            result['inventory_value_cost'] = None
    else:
        result.update(out_of_stock=None, products=None, inventory_value_cost=None)

    result['suppliers'] = (
        Supplier.objects.filter(is_active=True).count() if can('purchases', 'read') or can('inventory', 'read')
        else None
    )
    result['customers'] = Customer.objects.filter(is_active=True).count() if can('sales', 'read') else None

    # ── Period activity: sales total vs purchases total, day by day ─────────
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    series = {d: {'sales': ZERO, 'purchases': ZERO} for d in days}

    if can('sales', 'read'):
        sales = (
            branch_scoped_queryset(Sale.objects.filter(status=Sale.COMPLETED), user)
            .filter(created_at__date__gte=start, created_at__date__lte=end)
            .prefetch_related('items')
        )
        count = 0
        for sale in sales:
            day = timezone.localtime(sale.created_at).date()
            if day in series:
                series[day]['sales'] += Decimal(str(sale.total_amount))
                count += 1
        result['sales_total'] = _money(sum((v['sales'] for v in series.values()), ZERO))
        result['sales_count'] = count
    else:
        result['sales_total'] = None
        result['sales_count'] = None

    if can('purchases', 'read'):
        purchases = (
            branch_scoped_queryset(Purchase.objects.exclude(status=Purchase.CANCELLED), user)
            .filter(created_at__date__gte=start, created_at__date__lte=end)
            .prefetch_related('items')
        )
        count = 0
        for purchase in purchases:
            day = timezone.localtime(purchase.created_at).date()
            if day in series:
                series[day]['purchases'] += Decimal(str(purchase.total_cost))
                count += 1
        result['purchases_total'] = _money(sum((v['purchases'] for v in series.values()), ZERO))
        result['purchases_count'] = count
    else:
        result['purchases_total'] = None
        result['purchases_count'] = None

    result['series'] = [
        {
            'date': d.isoformat(),
            'sales': _money(series[d]['sales']) if result['sales_total'] is not None else None,
            'purchases': _money(series[d]['purchases']) if result['purchases_total'] is not None else None,
        }
        for d in days
    ]
    return result
