"""Sync v2: device registration and the initial snapshot download.

Stage 4 scope only. Upload, change download and status endpoints are added in
later stages.
"""
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from Accounts.models import User
from Core.models import CompanyProfile
from Core.tenancy import current_business_id
from Inventory.models import Category, Location, Product, Stock, Supplier
from Sales.models import Customer, Layby, LaybyItem, LaybyPayment, Sale

from .models import ChangeLog, Device, StockConflict
from .v2_auth import (
    authenticate_device,
    hash_device_token,
    new_device_code,
    new_device_token,
)
from .v2_ingest import process_operation

SCHEMA_VERSION = 1
FINGERPRINT_RE = re.compile(r'^[0-9a-f]{64}$')
PAGE_MAX = 500
PAGE_DEFAULT = 300
MAX_BIG = 9223372036854775807

# Stable namespace so a user's local id is the same on every download.
USER_NAMESPACE = uuid.UUID('6f0d2f4e-0b7a-4c52-9a53-3f1b6a2f7d10')


def cents(value) -> int:
    return int((Decimal(value) * 100).quantize(Decimal('1')))


def iso(value):
    return value.isoformat() if value else None


def _oldest_open_txid() -> int:
    with connection.cursor() as cur:
        cur.execute('SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint')
        return cur.fetchone()[0]


def _safe_cursor() -> str:
    """Download cursor that is complete for everything committed so far.

    Rows are served in (txid, seq) order and only when txid is below the oldest
    open transaction, so a slow commit can never be skipped. A snapshot taken
    after this call reflects every row below the cursor, and the later change
    feed replays anything newer (upserts are idempotent).
    """
    xmin = _oldest_open_txid()
    return f'{xmin - 1}:{MAX_BIG}'


def _device_branch_matches(user, device: Device) -> bool:
    """
    The user may use this device: a member of its business (checked by
    ``activate_device_business``) who either works at its branch or has
    is the business's OWNER or ADMIN, or has been given that branch explicitly.
    (An all-branches MANAGER does not use other branches' devices, as before.)
    """
    from Core.models import BusinessMembership
    if user.branch_id == device.branch_id:
        return True
    membership = BusinessMembership.objects.filter(
        user=user, business_id=device.business_id, is_active=True
    ).first()
    if membership is None:
        return False
    return membership.role in BusinessMembership.BUSINESS_WIDE_ROLES or membership.branches.filter(
        pk=device.branch_id
    ).exists()


class DeviceRegisterView(APIView):
    """Register (or re-issue credentials for) this shop's single device."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'

    def post(self, request):
        user = request.user
        if not user.has_permission_for('branches', 'write'):
            raise PermissionDenied('Only a manager can register a device.')
        if user.branch_id is None:
            return Response(
                {'error': 'Your account has no branch. Assign a branch before registering a device.',
                 'code': 'no_branch'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        fingerprint = str(request.data.get('install_fingerprint_hash', '')).lower()
        if not FINGERPRINT_RE.match(fingerprint):
            return Response(
                {'error': 'install_fingerprint_hash must be a 64-character hex digest.',
                 'code': 'bad_fingerprint'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        replace = request.data.get('replace') is True
        app_version = str(request.data.get('app_version', ''))[:32]
        try:
            schema_version = int(request.data.get('schema_version', 0))
        except (TypeError, ValueError):
            schema_version = 0

        token = new_device_token()
        try:
            with transaction.atomic():
                active = (
                    Device.objects.select_for_update()
                    .filter(branch_id=user.branch_id, status='ACTIVE', kind=Device.POS)
                    .first()
                )
                if active and active.install_fingerprint_hash == fingerprint:
                    # Same installation signing in again: rotate its credential.
                    device = active
                    device.token_hash = hash_device_token(token)
                    device.app_version = app_version
                    device.schema_version = schema_version
                    device.save(update_fields=['token_hash', 'app_version', 'schema_version', 'updated_at'])
                else:
                    if active and not replace:
                        return Response(
                            {'error': 'This branch already has a registered device. '
                                      'Replace it only if the old phone is lost or retired.',
                             'code': 'device_already_registered'},
                            status=status.HTTP_409_CONFLICT,
                        )
                    if not active:
                        from .activation import _check_pos_licence
                        _check_pos_licence(user.branch.business_id)  # D21: a new till counts
                    if active:
                        active.status = 'REPLACED'
                        active.revoked_at = timezone.now()
                        active.revoked_by = user
                        active.save(update_fields=['status', 'revoked_at', 'revoked_by', 'updated_at'])
                    device = Device.objects.create(
                        branch=user.branch,
                        install_fingerprint_hash=fingerprint,
                        device_code=new_device_code(),
                        status='ACTIVE',
                        token_hash=hash_device_token(token),
                        app_version=app_version,
                        schema_version=schema_version,
                        registered_by=user,
                    )
        except IntegrityError:
            return Response(
                {'error': 'Another registration for this branch is in progress. Try again.',
                 'code': 'registration_race'},
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {
                'device_id': device.pk,
                'device_code': device.device_code,
                'device_token': token,  # returned once; only its hash is stored
                'branch': {
                    'id': device.branch_id,
                    'name': device.branch.name,
                    'code': device.branch.code,
                },
                'next_receipt_seq': device.last_receipt_seq + 1,
                'schema_version': SCHEMA_VERSION,
                'server_time': timezone.now().isoformat(),
                'binding': _binding(device),
            },
            status=status.HTTP_201_CREATED,
        )


def _binding(device):
    """Phase 6: whose data this phone holds. The phone records it and locks on a mismatch."""
    business = CompanyProfile.objects.get(pk=device.business_id)
    return {
        'business': {'id': business.pk, 'public_id': str(business.public_id), 'name': business.name},
        'branch_id': device.branch_id,
        'device_id': device.pk,
    }


def _pin_off_users(device):
    """
    Staff whose PIN must not work on this phone: their latest online sign-in
    was on another phone (one phone at a time, phone testing 10 Dec). Only the
    business's owner is never listed (11 Dec). The phone turns these PINs
    off until the person signs in online on it again.
    """
    from Accounts.models import DeviceSession
    from Core.models import BusinessMembership

    exempt = set(
        BusinessMembership.objects.filter(
            business_id=device.business_id, is_active=True, role=BusinessMembership.OWNER,
        ).values_list('user_id', flat=True)
    )
    latest = (
        DeviceSession.unscoped.filter(business_id=device.business_id)
        .order_by('user_id', '-created_at').distinct('user_id').values('user_id', 'device_id')
    )
    return sorted(r['user_id'] for r in latest if r['device_id'] != device.pk and r['user_id'] not in exempt)


def _licence(device):
    """Phase 7 (P7-2): the signed licence statement the phone applies offline."""
    from Licensing.android import statement_or_none
    return statement_or_none(CompanyProfile.objects.get(pk=device.business_id))


class _DeviceUserView(APIView):
    """Requests that need an authenticated user and the branch's own device."""

    permission_classes = [permissions.IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.device = authenticate_device(request)
        from Accounts.models import DeviceSession
        if isinstance(request.auth, DeviceSession) and request.auth.device_id != self.device.pk:
            raise PermissionDenied('This session was started on a different device.')
        if not _device_branch_matches(request.user, self.device):
            raise PermissionDenied('This device belongs to a different branch.')
        if not request.user.has_permission_for('pos', 'read') and not request.user.has_permission_for('sales', 'read'):
            raise PermissionDenied('You do not have access to POS data.')


class SnapshotBeginView(_DeviceUserView):
    """Returns the cursor to store BEFORE downloading snapshot pages."""

    def get(self, request):
        return Response(
            {
                'cursor': _safe_cursor(),
                'schema_version': SCHEMA_VERSION,
                'entities': list(ENTITY_ORDER),
                'server_time': timezone.now().isoformat(),
                'binding': _binding(self.device),
                'licence': _licence(self.device),
            }
        )


# --- row builders: one dict per entity, matching the local SQLite columns ---

def _category_rows(qs, ctx):
    for c in qs:
        yield {
            'id': str(c.client_id), 'server_id': c.pk, 'name': c.name,
            'description': c.description, 'is_active': c.is_active,
            'created_at': iso(c.created_at), 'updated_at': iso(c.updated_at),
        }


def _supplier_rows(qs, ctx):
    for s in qs:
        yield {
            'id': str(s.client_id), 'server_id': s.pk, 'name': s.name, 'phone': s.phone,
            'email': s.email, 'address': s.address, 'contact_person': s.contact_person,
            'is_active': s.is_active,
            'created_at': iso(s.created_at), 'updated_at': iso(s.updated_at),
        }


def _location_rows(qs, ctx):
    for loc in qs:
        yield {
            'id': str(loc.client_id), 'server_id': loc.pk, 'name': loc.name,
            'is_active': loc.is_active,
            'created_at': iso(loc.created_at), 'updated_at': iso(loc.updated_at),
        }


def _product_rows(qs, ctx):
    for p in qs.select_related('category'):
        row = {
            'id': str(p.client_id), 'server_id': p.pk, 'sku': p.sku, 'barcode': p.barcode,
            'name': p.name, 'name_key': p.name_key, 'description': p.description,
            'category_id': str(p.category.client_id),
            'price_cents': cents(p.selling_price),
            'bundle_quantity': p.bundle_quantity,
            'bundle_price_cents': cents(p.bundle_price) if p.bundle_price is not None else None,
            'reorder_level': p.reorder_level, 'is_active': p.is_active,
            'created_at': iso(p.created_at), 'updated_at': iso(p.updated_at),
        }
        # Cost is sent only to users allowed to see it; omitted means "keep what you have".
        if ctx['show_cost']:
            row['cost_cents'] = cents(p.cost_price)
        yield row


def _stock_rows(qs, ctx):
    now = timezone.now().isoformat()
    for s in qs.select_related('product', 'location'):
        yield {
            'id': s.pk, 'product_id': str(s.product.client_id),
            'location_id': str(s.location.client_id),
            'server_qty': s.quantity, 'server_reserved': s.reserved_quantity,
            'updated_at': now,
        }


def _customer_rows(qs, ctx):
    for c in qs:
        yield {
            'id': str(c.client_id), 'server_id': c.pk, 'name': c.name, 'email': c.email,
            'phone': c.phone, 'address': c.address, 'city': c.city, 'tax_id': c.tax_id,
            'credit_limit_cents': cents(c.credit_limit), 'is_active': c.is_active,
            'created_at': iso(c.created_at), 'updated_at': iso(c.updated_at),
        }


def _layby_rows(qs, ctx):
    for lb in qs.select_related('customer'):
        yield {
            'id': str(lb.client_id), 'server_id': lb.pk, 'reference': lb.reference,
            'customer_id': str(lb.customer.client_id), 'status': lb.status,
            'total_cents': cents(lb.total_amount), 'due_date': lb.due_date.isoformat(),
            'notes': lb.notes, 'device_code': lb.device_id,
            'created_at': iso(lb.created_at), 'updated_at': iso(lb.updated_at),
        }


def _layby_item_rows(qs, ctx):
    for item in qs.select_related('layby', 'product'):
        # Rows made before client ids existed get a stable derived one.
        item_id = item.client_id or uuid.uuid5(USER_NAMESPACE, f'laybyitem:{item.pk}')
        yield {
            'id': str(item_id), 'server_id': item.pk, 'layby_id': str(item.layby.client_id),
            'product_id': str(item.product.client_id), 'quantity': item.quantity,
            'unit_price_cents': cents(item.unit_price),
        }


def _layby_payment_rows(qs, ctx):
    for pay in qs.select_related('layby'):
        yield {
            'id': str(pay.client_id), 'server_id': pay.pk, 'layby_id': str(pay.layby.client_id),
            'amount_cents': cents(pay.amount), 'method': pay.payment_method, 'reference': pay.reference,
            'created_at': iso(pay.created_at), 'updated_at': iso(pay.updated_at),
        }


def _user_rows(qs, ctx):
    now = timezone.now().isoformat()
    for u in qs:
        yield {
            'id': str(uuid.uuid5(USER_NAMESPACE, f'user:{u.pk}')), 'server_id': u.pk,
            'username': u.email, 'full_name': u.full_name or u.username,
            'role': u.role,
            'scopes': {'*': 'write'} if u.is_superuser else u.permission_matrix,
            'can_view_cost': u.can_view_cost_data(),
            'is_active': u.is_active,
            'created_at': iso(u.date_joined), 'updated_at': now,
        }


def _company_rows(qs, ctx):
    # The device's own business, never another one.
    c = CompanyProfile.objects.get(pk=current_business_id())
    yield {
        'id': c.pk, 'name': c.name, 'tagline': c.tagline, 'terms': c.terms,
        'address': c.address, 'city': c.city, 'phone': c.phone, 'email': c.email,
    }


def _device_users(device):
    from django.db.models import Q
    from Core.models import BusinessMembership
    members = BusinessMembership.objects.filter(business_id=device.business_id, is_active=True)
    wide = members.filter(role__in=BusinessMembership.BUSINESS_WIDE_ROLES)
    at_branch = members.filter(Q(branches=device.branch_id) | Q(user__branch_id=device.branch_id))
    ids = set(wide.values_list('user_id', flat=True)) | set(at_branch.values_list('user_id', flat=True))
    return User.objects.filter(pk__in=ids)


# entity -> (queryset factory(device, user), row builder). Order matters: parents first.
ENTITIES = {
    'categories': (lambda d, u: Category.objects.all(), _category_rows),
    'suppliers': (lambda d, u: Supplier.objects.all(), _supplier_rows),
    'locations': (lambda d, u: Location.objects.filter(branch_id=d.branch_id), _location_rows),
    'products': (lambda d, u: Product.objects.all(), _product_rows),
    'stock': (lambda d, u: Stock.objects.filter(location__branch_id=d.branch_id), _stock_rows),
    'customers': (lambda d, u: Customer.objects.all(), _customer_rows),
    'laybys': (lambda d, u: Layby.objects.filter(branch_id=d.branch_id), _layby_rows),
    'layby_items': (lambda d, u: LaybyItem.objects.filter(layby__branch_id=d.branch_id), _layby_item_rows),
    'layby_payments': (
        lambda d, u: LaybyPayment.objects.filter(layby__branch_id=d.branch_id), _layby_payment_rows,
    ),
    # Active members of the device's business who work at its branch, plus
    # business-wide members (so an owner can unlock any of their shops offline).
    'users': (lambda d, u: _device_users(d), _user_rows),
    'company': (lambda d, u: CompanyProfile.objects.none(), _company_rows),
}
ENTITY_ORDER = tuple(ENTITIES)


class SnapshotPageView(_DeviceUserView):
    """GET ?entity=products&after=<last pk>&limit=300 -> one page of rows."""

    def get(self, request):
        entity = request.query_params.get('entity', '')
        if entity not in ENTITIES:
            return Response({'error': 'Unknown entity.', 'code': 'bad_entity', 'entities': list(ENTITY_ORDER)},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            after = int(request.query_params.get('after', 0))
            limit = min(max(int(request.query_params.get('limit', PAGE_DEFAULT)), 1), PAGE_MAX)
        except ValueError:
            return Response({'error': 'after and limit must be integers.', 'code': 'bad_paging'},
                            status=status.HTTP_400_BAD_REQUEST)

        make_qs, build = ENTITIES[entity]
        ctx = {'show_cost': request.user.can_view_cost_data()}

        if entity == 'company':
            rows = list(build(None, ctx))
            return Response({'entity': entity, 'rows': rows, 'next_after': None, 'done': True})

        # Fetch one extra row to know whether another page exists.
        pks = list(
            make_qs(self.device, request.user)
            .filter(pk__gt=after).order_by('pk').values_list('pk', flat=True)[: limit + 1]
        )
        has_more = len(pks) > limit
        pks = pks[:limit]
        qs = make_qs(self.device, request.user).filter(pk__in=pks).order_by('pk')
        rows = list(build(qs, ctx))
        return Response(
            {
                'entity': entity,
                'rows': rows,
                'next_after': pks[-1] if has_more and pks else None,
                'done': not has_more,
            }
        )


# --- upload, change feed and status: authenticated by the device alone ------
#
# A cashier who signed in offline has no fresh login token, and a sale must
# still reach the server days later. The device credential is a 256-bit secret
# bound to one branch, and each operation names the user who performed it; the
# server checks that user belongs to the device's branch.

MAX_OPERATIONS_PER_BATCH = 25
CHANGE_PAGE_MAX = 500
CHANGE_PAGE_DEFAULT = 300

# Trigger entity name -> snapshot entity name. Anything else is not mirrored on the phone.
FEED_ENTITIES = {
    'category': 'categories',
    'supplier': 'suppliers',
    'location': 'locations',
    'product': 'products',
    'stock': 'stock',
    'customer': 'customers',
    'layby': 'laybys',
    'laybyitem': 'layby_items',
    'laybypayment': 'layby_payments',
}


class _DeviceOnlyView(APIView):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get_authenticate_header(self, request):
        return 'Device'

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.device = authenticate_device(request)


class UploadView(_DeviceOnlyView):
    """POST {"operations": [...]} -> one result per operation, in order."""

    def post(self, request):
        operations = request.data.get('operations') if isinstance(request.data, dict) else None
        if not isinstance(operations, list) or not 1 <= len(operations) <= MAX_OPERATIONS_PER_BATCH:
            return Response(
                {'error': f'Send between 1 and {MAX_OPERATIONS_PER_BATCH} operations.', 'code': 'bad_batch'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        results = [process_operation(self.device, raw) for raw in operations]
        Device.objects.filter(pk=self.device.pk).update(last_sync_at=timezone.now())
        return Response({'results': results, 'server_time': timezone.now().isoformat()})


def _parse_cursor(raw):
    try:
        txid, seq = raw.split(':')
        return int(txid), int(seq)
    except (AttributeError, ValueError):
        return None


class ChangesView(_DeviceOnlyView):
    """GET ?cursor=<txid:seq>&limit=300 -> changed rows since the cursor."""

    def get(self, request):
        cursor = _parse_cursor(request.query_params.get('cursor'))
        if cursor is None:
            return Response({'error': 'cursor must look like 123:456.', 'code': 'bad_cursor'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            limit = min(max(int(request.query_params.get('limit', CHANGE_PAGE_DEFAULT)), 1), CHANGE_PAGE_MAX)
        except ValueError:
            return Response({'error': 'limit must be an integer.', 'code': 'bad_paging'},
                            status=status.HTTP_400_BAD_REQUEST)
        after_txid, after_seq = cursor

        xmin = _oldest_open_txid()

        # Only transactions older than every open one are served, in (txid, seq)
        # order, so a slow commit can never be skipped.
        log = list(
            ChangeLog.objects.filter(txid__lt=xmin, entity__in=list(FEED_ENTITIES))
            .filter(Q(txid__gt=after_txid) | Q(txid=after_txid, seq__gt=after_seq))
            .order_by('txid', 'seq')[: limit + 1]
        )
        has_more = len(log) > limit
        log = log[:limit]
        if has_more:
            next_cursor = f'{log[-1].txid}:{log[-1].seq}'
        else:
            # Everything below xmin has been read, including rows of other entities.
            next_cursor = f'{max(xmin - 1, after_txid)}:{MAX_BIG}'

        # The latest log entry per row decides what to send.
        latest = {}
        for entry in log:
            latest[(entry.entity, entry.entity_id)] = entry.action
        upserts = {}
        deletes = []
        for (entity, entity_id), action in latest.items():
            name = FEED_ENTITIES[entity]
            if action == 'DELETE':
                deletes.append({'entity': name, 'action': 'DELETE', 'server_id': entity_id})
            else:
                upserts.setdefault(name, []).append(entity_id)

        changes = []
        ctx = {'show_cost': False}  # cost changes reach the phone through a manager's snapshot
        for name in ENTITY_ORDER:
            ids = upserts.get(name)
            if not ids:
                continue
            make_qs, build = ENTITIES[name]
            qs = make_qs(self.device, None).filter(pk__in=ids).order_by('pk')
            for row in build(qs, ctx):
                changes.append({'entity': name, 'action': 'UPSERT', 'row': row})
        changes.extend(deletes)

        return Response({
            'changes': changes,
            'cursor': next_cursor,
            'done': not has_more,
            'server_time': timezone.now().isoformat(),
            'binding': _binding(self.device),
            'licence': _licence(self.device),
            'pin_off_users': _pin_off_users(self.device),
        })


class StatusView(_DeviceOnlyView):
    """GET -> what the phone needs to show about this device and the server."""

    def get(self, request):
        device = self.device
        return Response({
            'server_time': timezone.now().isoformat(),
            'schema_version': SCHEMA_VERSION,
            'device': {
                'id': device.pk,
                'code': device.device_code,
                'status': device.status,
                'branch': {'id': device.branch_id, 'name': device.branch.name},
                'last_sync_at': iso(device.last_sync_at),
                'last_receipt_seq': device.last_receipt_seq,
            },
            'open_stock_conflicts': StockConflict.objects.filter(
                status='OPEN', location__branch_id=device.branch_id,
            ).count(),
            'cursor': _safe_cursor(),
            'binding': _binding(device),
            'licence': _licence(device),
            'pin_off_users': _pin_off_users(device),
        })


RECONCILE_MAX_DAYS = 31
RECONCILE_MAX_ROWS = 2000


def _reconcile_date(raw, name):
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        raise ValueError(f'{name} must look like YYYY-MM-DD.')


class ReconcileView(_DeviceOnlyView):
    """GET ?date=YYYY-MM-DD (or start_date & end_date) -> the sales this device
    has on the server for those days.

    Read-only. The phone compares the answer with its own records to prove that
    every sale it believes was uploaded is really on the server, with the same
    total. Days are calendar days in the server's time zone, the same days the
    server's sales reports use, and a sale is dated by when it was made on the
    phone.
    """

    def get(self, request):
        params = request.query_params
        try:
            start = _reconcile_date(params.get('start_date'), 'start_date')
            end = _reconcile_date(params.get('end_date'), 'end_date')
            single = _reconcile_date(params.get('date'), 'date')
        except ValueError as exc:
            return Response({'error': str(exc), 'code': 'bad_date'}, status=status.HTTP_400_BAD_REQUEST)
        if start or end:
            start = start or end
            end = end or start
        else:
            start = end = single or timezone.localdate()
        if start > end:
            return Response({'error': 'start_date cannot be after end_date.', 'code': 'bad_date'},
                            status=status.HTTP_400_BAD_REQUEST)
        if (end - start) > timedelta(days=RECONCILE_MAX_DAYS - 1):
            return Response({'error': f'Choose at most {RECONCILE_MAX_DAYS} days.', 'code': 'bad_date'},
                            status=status.HTTP_400_BAD_REQUEST)

        sales = list(
            Sale.objects.filter(
                device_id=self.device.device_code, source_device='mobile-pos',
                created_at__date__gte=start, created_at__date__lte=end,
            )
            .prefetch_related('items')
            .order_by('created_at', 'pk')[: RECONCILE_MAX_ROWS + 1]
        )
        truncated = len(sales) > RECONCILE_MAX_ROWS
        sales = sales[:RECONCILE_MAX_ROWS]
        rows = []
        completed_total = 0
        completed_count = 0
        for sale in sales:
            total = cents(sale.total_amount)
            if sale.status == Sale.COMPLETED:
                completed_count += 1
                completed_total += total
            rows.append({
                'receipt_no': sale.reference,
                'server_id': sale.pk,
                'client_id': str(sale.client_id),
                'status': sale.status,
                'payment_method': sale.payment_method or '',
                'total_cents': total,
                'occurred_at': iso(sale.created_at),
            })
        return Response({
            'device_code': self.device.device_code,
            'start_date': start.isoformat(),
            'end_date': end.isoformat(),
            'timezone': timezone.get_current_timezone_name(),
            'count': completed_count,
            'total_cents': completed_total,
            'sales': rows,
            'truncated': truncated,
            'server_time': timezone.now().isoformat(),
        })
