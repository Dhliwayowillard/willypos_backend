"""
Business (tenant) ownership for every business-data table.

Phase 2, expand stage
---------------------
Every tenant and branch table gets a nullable ``business`` column (see
docs/PHASE2_MIGRATION_PLAN.md, section 1). A ``pre_save`` handler fills it
in when a row is saved without one, and refuses a row whose parents belong to
a different business.

How the business is resolved for a new row, in order:

1. The business of a required parent (``TENANT_PARENTS``): a sale item gets
   its sale's business, a location its branch's, and so on.
2. The single-business fallback: when exactly one business exists, that
   business; when none exists yet, the original business is created exactly
   as ``CompanyProfile.load()`` always has. With two or more businesses this
   fallback never applies: a row with no parent path is refused
   (``BusinessNotDetermined``). This fallback is removed when request
   scoping lands (Release B).

``bulk_create`` does not send ``pre_save``. Callers that bulk-create tenant
rows set ``business`` themselves (``inherit_business``).
"""
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import pre_save
from django.dispatch import receiver


def business_fk(related_name='+', null=False):
    """
    The ``business`` column of every tenant table. Required since step 5;
    only the audit log keeps it nullable (platform events have no business).
    """
    return models.ForeignKey(
        'Core.CompanyProfile',
        on_delete=models.PROTECT,
        null=null,
        blank=null,
        related_name=related_name,
        db_index=True,
        help_text='Business that owns this row',
    )


# Model label -> attributes whose business the row must share, in the order
# they are tried when the row has none. Empty tuple: tenant root (no parent).
TENANT_PARENTS = {
    'Core.Branch': (),
    'Core.POSTerminal': ('branch',),
    'Core.AuditLog': ('branch',),
    'Licensing.License': (),
    'Licensing.LicenseRenewalRequest': ('license',),
    'Inventory.Category': (),
    'Inventory.Product': ('category',),
    'Inventory.Supplier': (),
    'Inventory.Location': ('branch',),
    'Inventory.Stock': ('location', 'product'),
    'Inventory.StockTransaction': ('branch', 'location', 'product'),
    'Inventory.StockAdjustment': ('branch', 'location', 'product'),
    'Inventory.StockMovement': ('branch', 'location', 'product'),
    'Inventory.Purchase': ('branch', 'supplier'),
    'Inventory.PurchaseItem': ('purchase', 'product'),
    'Sales.Customer': (),
    'Sales.Quotation': ('branch', 'customer'),
    'Sales.QuotationItem': ('quotation', 'product'),
    'Sales.Sale': ('branch', 'customer'),
    'Sales.SaleItem': ('sale', 'product'),
    'Sales.Invoice': ('branch', 'customer'),
    'Sales.InvoiceItem': ('invoice', 'product'),
    'Sales.Layby': ('branch', 'customer'),
    'Sales.LaybyItem': ('layby', 'product'),
    'Sales.LaybyPayment': ('layby', 'branch'),
    'Sales.LaybyRefund': ('layby',),
    'Sales.Return': ('branch', 'sale', 'purchase', 'customer', 'supplier'),
    'Sales.ReturnItem': ('return_record', 'product'),
    'Sales.DailyReconciliation': (),
    'Expenses.ExpenseCategory': (),
    'Expenses.Expense': ('category',),
    'Notifications.Notification': (),
    'Notifications.NotificationPreference': (),
    'Sync.Device': ('branch',),
    'Sync.SyncOperation': ('sync_device',),
    'Sync.StockConflict': ('location', 'product', 'operation'),
    'Core.PaymentMethod': (),
    'Sync.DeviceActivationCode': ('branch',),
    'Accounts.DeviceSession': ('device',),
    'Accounts.SignInRequest': ('device',),
    # Sync.ChangeLog is written by a database trigger, never through the ORM.
}


class CrossBusinessReference(ValidationError):
    """A row refers to a parent that belongs to another business."""


class BusinessNotDetermined(ValidationError):
    """A row has no business and none can be derived without guessing."""


# Tables whose business may stay empty (platform-level rows).
NULLABLE_BUSINESS = {'Core.AuditLog'}

# Rows that belong to a user within a business.
USER_OWNED = {'Notifications.Notification', 'Notifications.NotificationPreference'}


def sole_membership_business_id(user_id):
    if user_id is None:
        return None
    from Core.models import BusinessMembership
    ids = list(
        BusinessMembership.objects.filter(user_id=user_id, is_active=True)
        .order_by().values_list('business_id', flat=True)[:2]
    )
    return ids[0] if len(ids) == 1 else None


def _parent_business_id(instance, attr):
    field = instance._meta.get_field(attr)
    parent_id = getattr(instance, field.attname)
    if parent_id is None:
        return None
    cached = instance._state.fields_cache.get(attr) if hasattr(instance._state, 'fields_cache') else None
    if cached is not None and hasattr(cached, 'business_id'):
        return cached.business_id
    # _base_manager is never business-filtered: a parent in another business
    # must be seen (and refused), not silently treated as missing.
    return (
        field.related_model._base_manager
        .filter(pk=parent_id)
        .values_list('business_id', flat=True)
        .first()
    )


def fallback_business_id(create=True):
    """
    Transitional single-install fallback (see module docstring). With
    ``create=False`` no business is created when none exists.
    """
    from Core.models import CompanyProfile
    ids = list(CompanyProfile.objects.order_by().values_list('pk', flat=True)[:2])
    if len(ids) == 1:
        return ids[0]
    if not ids and create:
        return CompanyProfile.load().pk
    return None


def resolve_business(instance):
    """Fill ``instance.business_id`` if empty, and check it against every parent."""
    parents = TENANT_PARENTS.get(instance._meta.label)
    if parents is None:
        return
    seen = {}
    for attr in parents:
        business_id = _parent_business_id(instance, attr)
        if business_id is not None:
            seen[attr] = business_id
    distinct = set(seen.values())
    if instance.business_id is not None:
        distinct.add(instance.business_id)
    request_business = current_business_id()
    if request_business is not None and not distinct and instance.business_id is None:
        distinct.add(request_business)
    if request_business is not None and distinct and distinct != {request_business}:
        raise CrossBusinessReference(
            f'{instance._meta.label} belongs to another business than the current request.'
        )
    if len(distinct) > 1:
        raise CrossBusinessReference(
            f'{instance._meta.label} refers to rows in another business ({", ".join(sorted(seen))}).'
        )
    if instance.business_id is None and not distinct and instance._meta.label in USER_OWNED:
        # A user's own rows (notifications, preferences) outside a request:
        # the business of the user's only membership, if there is exactly one.
        user_business = sole_membership_business_id(getattr(instance, 'user_id', None))
        if user_business is not None:
            distinct.add(user_business)
    if instance.business_id is None:
        nullable = instance._meta.label in NULLABLE_BUSINESS
        instance.business_id = next(iter(distinct), None) or fallback_business_id(create=not nullable)
    if instance.business_id is None and instance._meta.label not in NULLABLE_BUSINESS:
        raise BusinessNotDetermined(
            f'{instance._meta.label}: the business could not be determined. '
            'Set it explicitly; it is never guessed when several businesses exist.'
        )


def inherit_business(parent, rows):
    """Set ``business`` on rows about to be bulk-created under ``parent``."""
    for row in rows:
        if getattr(row, 'business_id', None) is None:
            row.business_id = parent.business_id
    return rows


@receiver(pre_save, dispatch_uid='Core.tenancy.resolve_business')
def _resolve_business_on_save(sender, instance, raw=False, **kwargs):
    if raw:  # fixture loading: take the stored value as it is
        return
    if sender._meta.label in TENANT_PARENTS:
        resolve_business(instance)


def serializer_business_id(serializer, attrs=None, parent_fields=()):
    """
    The business a serializer's row belongs (or will belong) to, for
    per-business uniqueness checks: the instance's business, else a parent's
    in ``attrs``, else the single business. ``None`` when it cannot be known
    yet (no business exists, or several and no parent given); the database
    constraint then remains the final check.
    """
    instance = getattr(serializer, 'instance', None)
    if instance is not None and getattr(instance, 'business_id', None):
        return instance.business_id
    if current_business_id() is not None:
        return current_business_id()
    for name in parent_fields:
        parent = (attrs or {}).get(name)
        if parent is None and instance is not None:
            parent = getattr(instance, name, None)
        if getattr(parent, 'business_id', None):
            return parent.business_id
    from Core.models import CompanyProfile
    ids = list(CompanyProfile.objects.order_by().values_list('pk', flat=True)[:2])
    return ids[0] if len(ids) == 1 else None


def exists_in_business(model, business_id, exclude=None, **lookup):
    """True if another row of ``model`` in the business matches ``lookup``."""
    if business_id is None:
        return False
    query = model._default_manager.filter(business_id=business_id, **lookup)
    if exclude is not None and exclude.pk is not None:
        query = query.exclude(pk=exclude.pk)
    return query.exists()


# --- Request scoping (Phase 2, Release B) ---------------------------------
#
# Every API request starts with NO_BUSINESS (middleware), so it sees no
# business data. Authentication then sets the caller's business: a user's
# membership (``install_drf_hook``, after DRF authenticates by any method)
# or a device's business (``Sync.v2_auth.authenticate_device``). Every tenant
# model's default manager (``TenantManager``) filters to it. ``unscoped``
# bypasses that for the few deliberate platform-level lookups.
#
# Outside requests (management commands, Celery, migrations, Django admin) the
# context is UNSET and nothing is filtered; writes are still checked by
# ``resolve_business``.
import contextlib
import contextvars

UNSET = object()
NO_BUSINESS = object()
_current_business = contextvars.ContextVar('willypos_current_business', default=UNSET)


def current_business_id():
    """The business id of the current request, or None (no business / not in a request)."""
    value = _current_business.get()
    return value if isinstance(value, int) else None


def business_context_state():
    return _current_business.get()


def set_current_business(value):
    """Set the request's business (an int, NO_BUSINESS or UNSET). Returns a reset token."""
    if value is None:
        value = NO_BUSINESS
    return _current_business.set(value)


def reset_current_business(token):
    _current_business.reset(token)


@contextlib.contextmanager
def business_context(value):
    """Run a block (task, command, test) as one business; ``None`` means no business."""
    token = set_current_business(value)
    try:
        yield
    finally:
        reset_current_business(token)


class TenantQuerySet(models.QuerySet):
    pass


class TenantManager(models.Manager.from_queryset(TenantQuerySet)):
    """Default manager of every tenant model: rows of the current business only."""

    def get_queryset(self):
        queryset = super().get_queryset()
        state = _current_business.get()
        if state is UNSET:
            return queryset
        if state is NO_BUSINESS:
            return queryset.none()
        return queryset.filter(business_id=state)


def resolve_user_business(user, requested_public_id=None):
    """
    The business a signed-in user acts for, or None.

    * Platform administrators: None (D3, D16: no business data without a grant).
    * One active membership: that business.
    * Several: the one named by the ``X-Business-Id`` header (its public id).
    * None: during the transition, when exactly one business exists, the user's
      membership is created from ``role``/``branch`` and used. With several
      businesses nothing is guessed.
    """
    if user is None or not getattr(user, 'is_authenticated', False) or not user.is_active:
        return None
    if getattr(user, 'is_platform_admin', False):
        return None
    from Core.models import BusinessMembership, CompanyProfile
    memberships = list(
        BusinessMembership.objects.filter(user=user, is_active=True)
        .exclude(business__status=CompanyProfile.CLOSED)
        .values_list('business_id', 'business__public_id')
    )
    if len(memberships) == 1 and not requested_public_id:
        return memberships[0][0]
    if requested_public_id:
        for business_id, public_id in memberships:
            if str(public_id) == str(requested_public_id):
                return business_id
        return None
    if memberships:
        return None  # several businesses and none chosen
    if BusinessMembership.objects.filter(user=user).exists():
        return None  # only inactive memberships
    from Core.memberships import sync_membership
    if not CompanyProfile.objects.exists():
        # Transition: a single install that has never stored its business
        # creates it, exactly as CompanyProfile.load() always has.
        CompanyProfile.load()
    membership = sync_membership(user)
    return membership.business_id if membership is not None and membership.is_active else None


def activate_user_business(request, user):
    """Called by authentication: set the request's business from the user."""
    from Accounts.models import DeviceSession  # lazily: Accounts.models imports this module
    session = getattr(request, 'auth', None) if request is not None else None
    if isinstance(session, DeviceSession):
        # A device-bound session fixes the business (D5): X-Business-Id cannot switch it.
        # Authentication has already checked the membership is active.
        business_id = session.business_id
    else:
        requested = request.META.get('HTTP_X_BUSINESS_ID') if request is not None else None
        business_id = resolve_user_business(user, requested)
    set_current_business(business_id)
    if request is not None:
        request.business_id = business_id
    return business_id


def current_business():
    """The CompanyProfile of the current request (None without one)."""
    business_id = current_business_id()
    if business_id is None:
        return None
    from Core.models import CompanyProfile
    return CompanyProfile.objects.filter(pk=business_id).first()


def install_drf_hook():
    """
    After DRF authenticates a request (token, session or a test's forced
    authentication), set the user's business. Installed once from
    ``CoreConfig.ready``. It acts only inside a request started by
    ``TenantContextMiddleware`` (state NO_BUSINESS), which also resets it.
    """
    from rest_framework.views import APIView

    if getattr(APIView, '_willypos_tenant_hook', False):
        return
    original = APIView.perform_authentication

    def perform_authentication(self, request):
        original(self, request)
        user = getattr(request, 'user', None)
        if _current_business.get() is NO_BUSINESS and getattr(user, 'is_authenticated', False):
            activate_user_business(request, user)

    APIView.perform_authentication = perform_authentication
    APIView._willypos_tenant_hook = True

    # Querysets declared at import time (``queryset = Model.objects.all()`` on
    # a view, ``PrimaryKeyRelatedField(queryset=...)`` on a serializer) were
    # built before any request business existed. Re-scope them whenever DRF
    # uses them, so lists, detail lookups and submitted ids are all limited
    # to the caller's business.
    from rest_framework.generics import GenericAPIView
    from rest_framework.relations import RelatedField

    original_get_queryset = GenericAPIView.get_queryset

    def get_queryset(self):
        return scope_queryset(original_get_queryset(self))

    GenericAPIView.get_queryset = get_queryset

    original_related = RelatedField.get_queryset

    def related_get_queryset(self):
        return scope_queryset(original_related(self))

    RelatedField.get_queryset = related_get_queryset


def scope_queryset(queryset):
    """Limit a queryset of a tenant model to the current business (no-op otherwise)."""
    model = getattr(queryset, 'model', None)
    if model is None or not isinstance(getattr(model, '_default_manager', None), TenantManager):
        return queryset
    state = _current_business.get()
    if state is UNSET:
        return queryset
    if state is NO_BUSINESS:
        return queryset.none()
    return queryset.filter(business_id=state)


# --- Background tasks ------------------------------------------------------

def _merge_results(results):
    if len(results) == 1:
        return results[0]
    merged = {}
    for result in results:
        if not isinstance(result, dict):
            continue
        for key, value in result.items():
            if isinstance(value, bool):
                merged[key] = merged.get(key, True) and value
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                merged[key] = merged.get(key, 0) + value
            else:
                merged.setdefault(key, []).append(value)
    merged['businesses'] = len(results)
    return merged


def per_business(task_body):
    """
    Run a scheduled task body once per active business, each time scoped to
    that business, so totals, alerts and recipients never mix businesses.
    If the caller already acts for a business (a request), run only for it.
    """
    import functools

    @functools.wraps(task_body)
    def wrapper(*args, **kwargs):
        state = _current_business.get()
        if isinstance(state, int):
            return task_body(*args, **kwargs)
        from Core.models import CompanyProfile
        ids = list(
            CompanyProfile.objects.filter(status=CompanyProfile.ACTIVE).order_by('pk').values_list('pk', flat=True)
        )
        if not ids:
            return task_body(*args, **kwargs)
        results = []
        for business_id in ids:
            with business_context(business_id):
                results.append(task_body(*args, **kwargs))
        return _merge_results(results)

    return wrapper


def in_business_of(model_label, arg_index=0, kwarg=None):
    """
    Run a per-record task body scoped to the business of that record
    (looked up unscoped by the id passed at ``arg_index`` after ``self``).
    """
    import functools

    def decorate(task_body):
        @functools.wraps(task_body)
        def wrapper(self, *args, **kwargs):
            from django.apps import apps
            object_id = kwargs.get(kwarg) if kwarg and kwarg in kwargs else (args[arg_index] if len(args) > arg_index else None)
            model = apps.get_model(model_label)
            business_id = model.unscoped.filter(pk=object_id).values_list('business_id', flat=True).first()
            with business_context(business_id if business_id is not None else UNSET):
                return task_body(self, *args, **kwargs)
        return wrapper

    return decorate


def business_managers(user_model):
    """Active MANAGER users of the current business (all managers outside a business context)."""
    business_id = current_business_id()
    managers = user_model.objects.filter(is_active=True)
    if business_id is None:
        return managers.filter(role=user_model.MANAGER)
    return managers.filter(
        memberships__business_id=business_id, memberships__is_active=True, memberships__role='MANAGER',
    ).distinct()
