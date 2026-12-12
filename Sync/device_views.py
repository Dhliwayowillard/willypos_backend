"""Device management for owners and managers, and phone activation (Phase 5).

/api/devices/                          GET   the business's devices and who is signed in
/api/devices/<id>/revoke/              POST  owner/admin: retire a device and end its sessions
/api/devices/activation-codes/         GET   pending codes;  POST create one (shown once)
/api/devices/activation-codes/<id>/    DELETE cancel a code
/api/devices/activate/                 POST  anonymous: a new phone joins with a code
/api/devices/owner-join/               POST  anonymous: the owner signs in on the new phone and joins it
"""
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from Core.models import Branch, BusinessMembership, CompanyProfile
from Core.tenancy import current_business_id

from .activation import ActivationError, activate, create_code, display_code
from .models import Device, DeviceActivationCode
from .v2_views import FINGERPRINT_RE, SCHEMA_VERSION


def _access(user):
    """
    ('all', None) for the business's OWNER or ADMIN; ('branch', branch_id) for a
    manager (branch write access), limited to their own branch; else refused.
    """
    business_id = current_business_id()
    if business_id is None:
        raise NotFound('No business is associated with this account.')
    membership = BusinessMembership.objects.filter(user=user, business_id=business_id, is_active=True).first()
    if membership is not None and membership.is_owner_or_admin:
        return 'all', None
    if user.has_permission_for('branches', 'write') and user.branch_id:
        return 'branch', user.branch_id
    raise PermissionDenied('Only the owner, an admin or a branch manager can manage devices.')


def _limit(queryset, scope, branch_field='branch_id'):
    kind, branch_id = scope
    return queryset if kind == 'all' else queryset.filter(**{branch_field: branch_id})


def _user_brief(user):
    return {'id': user.pk, 'name': user.get_full_name(), 'role': user.role}


class DeviceListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        scope = _access(request.user)
        devices = _limit(Device.objects.select_related('branch').order_by('-status', 'branch__name', 'pk'), scope)
        if request.query_params.get('include_retired') != '1':
            devices = devices.filter(status='ACTIVE')
        from Accounts.models import DeviceSession
        now = timezone.now()
        sessions = {}
        for s in DeviceSession.objects.select_related('user').filter(
            device__in=devices, revoked_at__isnull=True, expires_at__gt=now,
        ):
            sessions.setdefault(s.device_id, []).append({
                'id': s.pk, 'user': _user_brief(s.user), 'last_used_at': s.last_used_at.isoformat(),
            })
        rows = [{
            'id': d.pk, 'code': d.device_code, 'kind': d.kind, 'status': d.status,
            'branch': {'id': d.branch_id, 'name': d.branch.name, 'code': d.branch.code},
            'app_version': d.app_version,
            'last_sync_at': d.last_sync_at.isoformat() if d.last_sync_at else None,
            'registered_at': d.created_at.isoformat(),
            'sessions': sessions.get(d.pk, []),
        } for d in devices]
        return Response({'results': rows})


class DeviceRevokeView(APIView):
    """Retire a lost or old phone. Its credential and every session on it stop working at once."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        if _access(request.user)[0] != 'all':
            raise PermissionDenied('Only the owner or an admin can retire a device.')
        device = Device.objects.filter(pk=pk).first()
        if device is None:
            raise NotFound()
        if device.status != 'ACTIVE':
            return Response({'error': 'This device is already retired.', 'code': 'device_not_active'},
                            status=status.HTTP_409_CONFLICT)
        from Accounts.device_sessions import revoke_sessions
        from Accounts.models import DeviceSession
        device.status, device.revoked_at, device.revoked_by = 'REVOKED', timezone.now(), request.user
        device.save(update_fields=['status', 'revoked_at', 'revoked_by', 'updated_at'])
        ended = revoke_sessions(DeviceSession.objects.filter(device=device), by=request.user, reason='device_revoked')
        # Unsynced sales on that phone stay on the phone: retiring never deletes data (D6).
        return Response({'id': device.pk, 'status': device.status, 'sessions_ended': ended})


def _code_row(row, code=None):
    body = {
        'id': row.pk, 'kind': row.kind, 'replace_existing': row.replace_existing,
        'branch': {'id': row.branch_id, 'name': row.branch.name},
        'hint': row.hint, 'expires_at': row.expires_at.isoformat(),
        'created_by': _user_brief(row.created_by),
    }
    if code is not None:
        body['code'] = display_code(code)  # shown once
    return body


class ActivationCodeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        scope = _access(request.user)
        rows = _limit(
            DeviceActivationCode.objects.select_related('branch', 'created_by').filter(
                used_at__isnull=True, cancelled_at__isnull=True, expires_at__gt=timezone.now(),
            ).order_by('-created_at'),
            scope,
        )
        return Response({'results': [_code_row(r) for r in rows]})

    def post(self, request):
        scope = _access(request.user)
        kind = str(request.data.get('kind') or Device.POS).upper()
        if kind not in (Device.POS, Device.MONITOR):
            raise ValidationError({'kind': 'Use POS or MONITOR.'})
        replace = request.data.get('replace_existing') is True
        if replace and scope[0] != 'all':
            raise PermissionDenied('Only the owner or an admin can replace a till.')
        branch_id = request.data.get('branch_id') or request.user.branch_id
        branch = Branch.objects.filter(pk=branch_id, is_active=True).first() if branch_id else None
        if branch is None:
            raise ValidationError({'branch_id': 'Choose an active branch of this business.'})
        if scope[0] == 'branch' and branch.pk != scope[1]:
            raise PermissionDenied('A manager can add devices to their own branch only.')
        row, code = create_code(request.user, branch, kind=kind, replace_existing=replace)
        return Response(_code_row(row, code), status=status.HTTP_201_CREATED)


class ActivationCodeCancelView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, pk):
        scope = _access(request.user)
        row = _limit(DeviceActivationCode.objects.filter(pk=pk, used_at__isnull=True), scope).first()
        if row is None:
            raise NotFound()
        row.cancelled_at = row.cancelled_at or timezone.now()
        row.save(update_fields=['cancelled_at'])
        return Response(status=status.HTTP_204_NO_CONTENT)


def _activation_body(device, token, row):
    business = row.business
    return {
        'device_id': device.pk,
        'device_code': device.device_code,
        'device_token': token,  # returned once; only its hash is stored
        'kind': device.kind,
        'business': {'id': business.pk, 'public_id': str(business.public_id), 'name': business.name},
        'branch': {'id': device.branch_id, 'name': row.branch.name, 'code': row.branch.code},
        'next_receipt_seq': device.last_receipt_seq + 1,
        'schema_version': SCHEMA_VERSION,
        'server_time': timezone.now().isoformat(),
    }


def _read_install(request):
    """(fingerprint, app_version, schema_version) or raise a 400 answer."""
    fingerprint = str(request.data.get('install_fingerprint_hash', '')).lower()
    if not FINGERPRINT_RE.match(fingerprint):
        raise ActivationError('bad_fingerprint', 'install_fingerprint_hash must be a 64-character hex digest.')
    try:
        schema_version = int(request.data.get('schema_version', 0))
    except (TypeError, ValueError):
        schema_version = 0
    return fingerprint, str(request.data.get('app_version', ''))[:32], schema_version


class ActivateView(APIView):
    """A new phone joins a branch with a one-time code. No sign-in needed; rate-limited."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'device_activation'

    def post(self, request):
        fingerprint, app_version, schema_version = _read_install(request)
        device, token, row = activate(request.data.get('code'), fingerprint,
                                      app_version=app_version, schema_version=schema_version)
        return Response(_activation_body(device, token, row), status=status.HTTP_201_CREATED)


class OwnerJoinView(APIView):
    """
    The owner (or an admin) signs in on the new phone itself and joins it in
    one step: for when no other phone can make a code, e.g. the only till was
    released. Same rules as making a code on another phone and typing it in:
    a till that would replace the branch's working till is refused unless
    ``replace_existing`` is true. The phone receives only its device
    credential, never an owner session. Throttled like sign-in.

    Body: email, password, [otp], install_fingerprint_hash, app_version,
    schema_version, kind (POS|MONITOR), [business_public_id], [branch_id],
    [replace_existing]. When the person has several businesses or the business
    several branches and none is named, the answer is 400 ``choose_branch``
    with the choices.
    """

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'

    def post(self, request):
        from Accounts.views import check_login_credentials
        from Core.tenancy import business_context

        fingerprint, app_version, schema_version = _read_install(request)
        kind = str(request.data.get('kind') or Device.POS).upper()
        if kind not in (Device.POS, Device.MONITOR):
            raise ValidationError({'kind': 'Use POS or MONITOR.'})
        user, refusal = check_login_credentials(request)
        if refusal is not None:
            return refusal

        memberships = [
            m for m in BusinessMembership.objects.select_related('business').filter(user=user, is_active=True)
            if m.is_owner_or_admin and m.business.status != CompanyProfile.CLOSED
        ]
        if not memberships:
            return Response({'error': 'Only the owner or an admin can add this phone here. '
                                      'Ask them, or ask for a code made on their phone.',
                             'code': 'not_owner_or_admin'}, status=status.HTTP_403_FORBIDDEN)
        wanted = str(request.data.get('business_public_id') or '')
        if wanted:
            memberships = [m for m in memberships if str(m.business.public_id) == wanted]
            if not memberships:
                raise ValidationError({'business_public_id': 'Choose one of your businesses.'})

        choices = []
        for m in memberships:
            with business_context(m.business_id):
                branches = list(Branch.objects.filter(is_active=True).order_by('name').values('id', 'name'))
            if branches:
                choices.append({'public_id': str(m.business.public_id), 'name': m.business.name,
                                'branches': branches})
        if not choices:
            return Response({'error': 'Your business has no active branch yet.', 'code': 'no_branch'},
                            status=status.HTTP_409_CONFLICT)

        try:
            branch_id = int(request.data.get('branch_id') or 0)
        except (TypeError, ValueError):
            branch_id = 0
        if branch_id:
            match = [(c, b) for c in choices for b in c['branches'] if b['id'] == branch_id]
            if not match:
                raise ValidationError({'branch_id': 'Choose an active branch of your business.'})
            choice = match[0][0]
        elif len(choices) == 1 and len(choices[0]['branches']) == 1:
            choice = choices[0]
            branch_id = choice['branches'][0]['id']
        else:
            return Response({'error': 'Choose the branch this phone works at.', 'code': 'choose_branch',
                             'businesses': choices}, status=status.HTTP_400_BAD_REQUEST)

        membership = next(m for m in memberships if str(m.business.public_id) == choice['public_id'])
        replace = kind == Device.POS and request.data.get('replace_existing') is True
        with business_context(membership.business_id):
            branch = Branch.objects.get(pk=branch_id)
            if kind == Device.POS and not replace:
                current = Device.objects.filter(branch=branch, kind=Device.POS, status='ACTIVE').first()
                if current is not None and current.install_fingerprint_hash != fingerprint:
                    return Response({
                        'error': f'{branch.name} already has a working till ({current.device_code}). '
                                 'Replace it with this phone?',
                        'code': 'device_already_registered',
                        'current_device': current.device_code,
                        'branch': {'id': branch.pk, 'name': branch.name},
                    }, status=status.HTTP_409_CONFLICT)
            _row, code = create_code(user, branch, kind=kind, replace_existing=replace)
        device, token, row = activate(code, fingerprint, app_version=app_version, schema_version=schema_version)
        return Response(_activation_body(device, token, row), status=status.HTTP_201_CREATED)


class DeviceReleaseView(APIView):
    """
    Phase 6 (P6-3): free this phone so it can join another business or branch.

    Sent by the phone itself (device headers) once its outbox is empty. An
    OWNER or ADMIN of the device's business confirms with their email and
    password. The device is retired and its sessions end; the phone then
    archives its database (never deletes it) and joins with a new code.
    """

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'

    def post(self, request):
        from Accounts.device_sessions import revoke_sessions
        from Accounts.models import DeviceSession
        from Accounts.views import check_login_credentials

        from .v2_auth import authenticate_device

        device = authenticate_device(request, allow_monitor=True)
        if request.data.get('outbox_empty') is not True:
            return Response({'error': 'Upload every waiting sale before moving this phone.',
                             'code': 'outbox_not_empty'}, status=status.HTTP_409_CONFLICT)
        user, refusal = check_login_credentials(request)
        if refusal is not None:
            return refusal
        membership = BusinessMembership.objects.filter(
            user=user, business_id=device.business_id, is_active=True,
        ).first()
        if membership is None or not membership.is_owner_or_admin:
            return Response({'error': 'Only the owner or an admin of this business can move this phone.',
                             'code': 'not_owner_or_admin'}, status=status.HTTP_403_FORBIDDEN)
        device.status, device.revoked_at, device.revoked_by = 'REVOKED', timezone.now(), user
        device.save(update_fields=['status', 'revoked_at', 'revoked_by', 'updated_at'])
        ended = revoke_sessions(DeviceSession.objects.filter(device=device), by=user, reason='device_released')
        return Response({'id': device.pk, 'status': device.status, 'sessions_ended': ended})
