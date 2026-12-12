"""
Inventory utilities for purchase reference generation, stock management, etc.
"""
from datetime import datetime
from django.db import transaction
from .models import Purchase


def generate_purchase_reference(business_id=None):
    """
    Generate the next purchase reference of a business.
    Format: PO-YYYY-MM-NNN (NNN restarts each month, per business).

    Numbers come from the business's own counter for the month
    (``BusinessSequence`` "purchase:YYYY-MM"), so two businesses can both
    have PO-2026-12-001 and concurrent requests never collide. A counter's
    first use continues after the business's highest existing number.
    """
    from Core.models import BusinessSequence
    from Core.tenancy import fallback_business_id

    if business_id is None:
        business_id = fallback_business_id()
    today = datetime.now().date()
    reference_prefix = f"PO-{today.year}-{today.month:02d}"

    def seed():
        highest = 0
        for ref in Purchase.objects.filter(
            business_id=business_id, reference__startswith=reference_prefix + '-'
        ).values_list('reference', flat=True):
            try:
                highest = max(highest, int(ref.rsplit('-', 1)[1]))
            except (ValueError, IndexError):
                continue
        return highest + 1

    with transaction.atomic():
        number = BusinessSequence.allocate(
            business_id, f"{BusinessSequence.PURCHASE}:{today.year}-{today.month:02d}", start=seed
        )
    return f"{reference_prefix}-{number:03d}"
