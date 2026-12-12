"""Sign-in on a registered device, and a user's own sessions (Phase 5, D4/D5).

/api/accounts/device-login/                POST  sign in on this device (device headers + email/password)
/api/accounts/device-login/complete/       POST  the new phone asks whether its waiting sign-in was allowed
/api/accounts/session-check/               GET   is this sign-in still valid; any sign-in waiting for my answer
/api/accounts/sign-in-requests/<id>/answer/ POST the current phone allows or refuses a waiting sign-in
/api/accounts/sessions/                    GET   my open sessions
/api/accounts/sessions/<id>/revoke/        POST  end one of my sessions; the owner/admin may end any in the business

Signing out of the current session uses the existing /api/accounts/logout/.
"""
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from Core.models import BusinessMembership
from Core.tenancy import resolve_user_business

from .device_sessions import (
    SIGNED_IN_ELSEWHERE, create_session, create_sign_in_request, find_sign_in_request, revoke_sessions,
    session_row,
)
from .models import DeviceSession, SignInRequest
from .serializers import UserSerializer
from .views import check_login_credentials


def _refuse(message, code, http_status=status.HTTP_403_FORBIDDEN):
    return Response({'error': message, 'code': code}, status=http_status)


class DeviceLoginView(APIView):
    """
    Sign in on this phone. Staff (managers, cashiers and other non-owner
    roles) are signed in on one phone at a time (phone testing, 10 Dec):

    * Signed in on no other phone: the sign-in goes ahead (an older sign-in of
      theirs on this same phone ends).
    * Signed in on another phone: nothing is signed in yet. The answer is 409
      ``approval_needed`` with a request key; the other phone is asked to
      allow it (it sees the request on its session check). This phone then
      asks /device-login/complete/ until the answer comes. With no answer in
      two minutes the request expires: the owner or an admin can end the old
      sign-in from People -> Devices, and the person signs in again.

    The business's OWNER and ADMINs may stay signed in on several phones.
    Other users' sessions on this phone are never touched: each cashier on a
    shared till has their own session.
    """

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'

    def post(self, request):
        from Sync.v2_auth import authenticate_device
        from Sync.v2_views import _device_branch_matches

        device = authenticate_device(request, allow_monitor=True)  # 401/403 if the device is not active
        user, refusal = check_login_credentials(request)
        if refusal is not None:
            return refusal

        member = BusinessMembership.objects.filter(
            user=user, business_id=device.business_id, is_active=True,
        ).exists() or resolve_user_business(user) == device.business_id  # transition: creates a missing membership
        if not member:
            return _refuse('This account does not belong to the business this phone is registered to.',
                           'device_business_mismatch')
        if not _device_branch_matches(user, device):
            return _refuse('This phone belongs to a branch you do not work at.', 'branch_mismatch')
        if device.kind == device.MONITOR and not user.has_permission_for('sales_reports', 'read'):
            return _refuse('Only the owner or a manager can use a monitoring phone.', 'monitor_not_allowed')

        if one_phone_only(user, device):
            elsewhere = open_sessions_elsewhere(user, device).first()
            if elsewhere is not None:
                request_row, request_key = create_sign_in_request(user, device)
                other = elsewhere.device
                return Response({
                    'error': 'You are signed in on another phone. Allow this sign-in on that phone.',
                    'code': 'approval_needed',
                    'request_key': request_key,  # returned once; only its hash is stored
                    'expires_at': request_row.expires_at.isoformat(),
                    'other_device': _device_brief(other),
                }, status=status.HTTP_409_CONFLICT)
        return _signed_in(user, device)


def one_phone_only(user, device):
    """
    True for everyone except the business's owner (phone testing 11 Dec: only
    the owner may be signed in on several phones at once; admins too are on
    one phone at a time).
    """
    membership = BusinessMembership.objects.filter(
        user=user, business_id=device.business_id, is_active=True,
    ).first()
    return membership is None or membership.role != BusinessMembership.OWNER


def open_sessions_elsewhere(user, device):
    return DeviceSession.unscoped.select_related('device', 'device__branch').filter(
        user=user, revoked_at__isnull=True, expires_at__gt=timezone.now(), device__status='ACTIVE',
    ).exclude(device=device).order_by('-last_used_at')


def _device_brief(device):
    return {'code': device.device_code, 'kind': device.kind,
            'branch': device.branch.name if device.branch_id else ''}


def _signed_in(user, device):
    """Start the session; for staff, end their other sessions. The 201 answer of a sign-in."""
    session, key = create_session(user, device)
    if one_phone_only(user, device):
        others = DeviceSession.unscoped.filter(user=user).exclude(pk=session.pk)
        # Elsewhere: that phone is told why. On this phone: just an older sign-in.
        revoke_sessions(others.exclude(device=device), by=user, reason=SIGNED_IN_ELSEWHERE)
        revoke_sessions(others.filter(device=device), by=user, reason='signed_in_again')
    business = device.business
    return Response({
        'token': key,  # returned once; send as "Authorization: Token <key>"
        'session_id': session.pk,
        'expires_at': session.expires_at.isoformat(),
        'user': UserSerializer(user).data,
        'business': {'public_id': str(business.public_id), 'name': business.name},
        'device': {'id': device.pk, 'code': device.device_code, 'kind': device.kind,
                   'branch_id': device.branch_id},
    }, status=status.HTTP_201_CREATED)


class DeviceLoginCompleteView(APIView):
    """
    The new phone asks (every few seconds, with its device headers and the
    request key) whether its waiting sign-in was allowed. 202 while waiting;
    201 with the session once allowed; 403 ``sign_in_denied``; 410
    ``approval_expired`` after two minutes without an answer.
    """

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []  # the request key is a 256-bit secret; this is polled

    def post(self, request):
        from Sync.v2_auth import authenticate_device
        from Sync.v2_views import _device_branch_matches

        device = authenticate_device(request, allow_monitor=True)
        row = find_sign_in_request(request.data.get('request_key'), device)
        if row is None:
            return _refuse('This sign-in request is not valid. Sign in again.', 'request_invalid',
                           status.HTTP_410_GONE)
        if row.status == SignInRequest.DENIED:
            return _refuse('Your other phone did not allow this sign-in.', 'sign_in_denied')
        if row.status == SignInRequest.USED:
            return _refuse('This sign-in request was already used. Sign in again.', 'request_invalid',
                           status.HTTP_410_GONE)
        if row.status == SignInRequest.PENDING:
            if row.expires_at <= timezone.now():
                return _refuse(
                    'Your other phone did not answer. Ask the owner or an admin to sign you out there '
                    '(People -> Devices), then sign in again.', 'approval_expired', status.HTTP_410_GONE)
            return Response({'status': 'pending', 'expires_at': row.expires_at.isoformat()},
                            status=status.HTTP_202_ACCEPTED)
        # Allowed: the same checks as a sign-in, as things may have changed meanwhile.
        user = row.user
        if not user.is_active:
            return _refuse('User account is disabled.', 'user_inactive', status.HTTP_401_UNAUTHORIZED)
        if not BusinessMembership.objects.filter(user=user, business_id=device.business_id,
                                                 is_active=True).exists():
            return _refuse('This account does not belong to the business this phone is registered to.',
                           'device_business_mismatch')
        if not _device_branch_matches(user, device):
            return _refuse('This phone belongs to a branch you do not work at.', 'branch_mismatch')
        updated = SignInRequest.unscoped.filter(pk=row.pk, status=SignInRequest.APPROVED).update(
            status=SignInRequest.USED)
        if not updated:  # two polls at once: only one may sign in
            return _refuse('This sign-in request was already used. Sign in again.', 'request_invalid',
                           status.HTTP_410_GONE)
        return _signed_in(user, device)


class SessionCheckView(APIView):
    """
    GET -> 200 while this sign-in is still valid, with any sign-in of the same
    person on another phone that waits for this phone's answer. Phones call it
    every few seconds while open, so a phone learns at once that its session
    ended (the 401 says why) or that it is asked to allow a sign-in.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        current = request.auth if isinstance(request.auth, DeviceSession) else None
        waiting = None
        if current is not None:
            row = SignInRequest.unscoped.select_related('device', 'device__branch').filter(
                user=request.user, status=SignInRequest.PENDING, expires_at__gt=timezone.now(),
            ).exclude(device_id=current.device_id).order_by('-created_at').first()
            if row is not None:
                waiting = {'id': row.pk, 'device': _device_brief(row.device),
                           'created_at': row.created_at.isoformat(), 'expires_at': row.expires_at.isoformat()}
        return Response({'ok': True, 'waiting_sign_in': waiting})


class SignInRequestAnswerView(APIView):
    """POST {allow: true|false}: the phone the person is signed in on answers a waiting sign-in."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        current = request.auth if isinstance(request.auth, DeviceSession) else None
        if current is None:
            raise NotFound()
        allow = request.data.get('allow') is True
        updated = SignInRequest.unscoped.filter(
            pk=pk, user=request.user, status=SignInRequest.PENDING, expires_at__gt=timezone.now(),
        ).exclude(device_id=current.device_id).update(
            status=SignInRequest.APPROVED if allow else SignInRequest.DENIED,
            decided_at=timezone.now(), decided_on_id=current.device_id,
        )
        if not updated:
            raise NotFound('This sign-in request is no longer waiting.')
        return Response({'id': pk, 'allowed': allow})


class SessionListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        current = request.auth if isinstance(request.auth, DeviceSession) else None
        rows = DeviceSession.objects.select_related('user', 'device').filter(
            user=request.user, revoked_at__isnull=True, expires_at__gt=timezone.now(),
        ).order_by('-last_used_at')
        return Response({'results': [session_row(s, current) for s in rows]})


class SessionRevokeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        # Scoped to the caller's business by the tenant manager.
        session = DeviceSession.objects.filter(pk=pk).first()
        if session is None:
            raise NotFound()
        if session.user_id != request.user.pk:
            membership = BusinessMembership.objects.filter(
                user=request.user, business_id=session.business_id, is_active=True,
            ).first()
            if membership is None or not membership.is_owner_or_admin:
                raise NotFound()  # do not reveal other people's sessions
        ended = revoke_sessions(DeviceSession.unscoped.filter(pk=session.pk), by=request.user,
                                reason='revoked_by_owner' if session.user_id != request.user.pk else 'revoked_by_user')
        return Response({'id': session.pk, 'ended': bool(ended)})
