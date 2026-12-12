"""Device-bound sessions (Phase 5, D4/D5).

A session key looks like ``wds_<random>`` and is sent in the usual
``Authorization: Token <key>`` header, so the app needs no new header. Only a
SHA-256 hash is stored: the key has 256 bits of entropy, so a fast hash is
appropriate (as for device credentials).

Legacy DRF tokens (one per user) keep working beside these until Release D.
"""
import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from rest_framework import exceptions

from .models import DeviceSession, SignInRequest
from Core.rls import platform_function

# Why a session ended when the same person signed in on another phone.
SIGNED_IN_ELSEWHERE = 'signed_in_elsewhere'

# Avoid a database write on every request.
TOUCH_INTERVAL = timedelta(seconds=30)


def session_days():
    return int(getattr(settings, 'DEVICE_SESSION_DAYS', 30))


def is_session_key(key) -> bool:
    return isinstance(key, str) and key.startswith(DeviceSession.KEY_PREFIX)


def hash_session_key(key: str) -> str:
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


def create_session(user, device):
    """Start a session for ``user`` on ``device``; return (session, key). The key is shown once."""
    key = DeviceSession.KEY_PREFIX + secrets.token_urlsafe(32)
    now = timezone.now()
    session = DeviceSession.unscoped.create(
        key_hash=hash_session_key(key), user=user, device=device, business_id=device.business_id,
        last_used_at=now, expires_at=now + timedelta(days=session_days()),
    )
    return session, key


# How long a waiting sign-in waits for the other phone's answer.
SIGN_IN_APPROVAL_SECONDS = 120


def create_sign_in_request(user, device):
    """A sign-in on ``device`` waiting for the person's other phone; return (row, key). Key shown once."""
    key = 'wsr_' + secrets.token_urlsafe(32)
    # Only the newest request of a person waits: an older one is answered no.
    SignInRequest.unscoped.filter(user=user, status=SignInRequest.PENDING).update(
        status=SignInRequest.DENIED, decided_at=timezone.now())
    row = SignInRequest.unscoped.create(
        key_hash=hash_session_key(key), user=user, device=device, business_id=device.business_id,
        expires_at=timezone.now() + timedelta(seconds=SIGN_IN_APPROVAL_SECONDS),
    )
    return row, key


@platform_function  # D13: finds a row by its secret
def find_sign_in_request(key, device):
    if not isinstance(key, str) or not key.startswith('wsr_'):
        return None
    return SignInRequest.unscoped.select_related('user').filter(
        key_hash=hash_session_key(key), device=device,
    ).first()


def revoke_sessions(queryset, by=None, reason=''):
    """End every open session in ``queryset``; return how many were ended."""
    return queryset.filter(revoked_at__isnull=True).update(
        revoked_at=timezone.now(), revoked_by=by, revoke_reason=reason[:40],
    )


def _fail(message, code, **extra):
    raise exceptions.AuthenticationFailed({'detail': message, 'code': code, **extra})


def _where_signed_in(session):
    """The phone of the sign-in that ended ``session`` (the person's newest session)."""
    newer = (
        DeviceSession.unscoped.select_related('device', 'device__branch')
        .filter(user_id=session.user_id, created_at__gt=session.created_at, created_at__lte=session.revoked_at)
        .exclude(pk=session.pk).order_by('-created_at').first()
    )
    if newer is None:
        return None
    device = newer.device
    return {
        'device_code': device.device_code,
        'kind': device.kind,
        'branch': device.branch.name if device.branch_id else '',
        'at': newer.created_at.isoformat(),
    }


@platform_function  # D13: finds a row by its secret across businesses
def authenticate_session_key(key):
    """
    Return ``(user, session)`` for a valid key, or raise 401.

    Refused at once when the session is ended or expired, the user is
    deactivated, the membership is inactive, the device is no longer active,
    the business is closed, or the user may no longer use the device's branch.
    """
    from Core.models import BusinessMembership, CompanyProfile
    from Sync.v2_views import _device_branch_matches

    session = (
        DeviceSession.unscoped.select_related('user', 'device', 'business')
        .filter(key_hash=hash_session_key(key)).first()
    )
    if session is None:
        _fail('Invalid session.', 'session_invalid')
    now = timezone.now()
    if session.revoked_at is not None:
        if session.revoke_reason == SIGNED_IN_ELSEWHERE:
            _fail('You signed in on another phone, so you were signed out here.', SIGNED_IN_ELSEWHERE,
                  elsewhere=_where_signed_in(session))
        _fail('This session has been ended. Sign in again.', 'session_revoked')
    if session.expires_at <= now:
        _fail('This session has expired. Sign in again.', 'session_expired')
    user, device = session.user, session.device
    if not user.is_active:
        _fail('User account is disabled.', 'user_inactive')
    if device.status != 'ACTIVE' or device.business_id != session.business_id:
        _fail('This device is no longer registered.', 'device_not_active')
    if session.business.status == CompanyProfile.CLOSED:
        _fail('This business is closed.', 'business_closed')
    if not BusinessMembership.objects.filter(
        user=user, business_id=session.business_id, is_active=True
    ).exists():
        _fail('You no longer have access to this business.', 'membership_inactive')
    if not _device_branch_matches(user, device):
        _fail('You no longer have access to this device\'s branch.', 'branch_access_removed')

    from .models import UserSecurity
    security = UserSecurity.objects.filter(user=user).first()
    if security is not None and security.session_timeout_minutes is not None:
        if now - session.last_used_at > timedelta(minutes=security.session_timeout_minutes):
            revoke_sessions(DeviceSession.unscoped.filter(pk=session.pk), reason='idle_timeout')
            _fail('Session expired due to inactivity.', 'session_idle')

    if now - session.last_used_at > TOUCH_INTERVAL:
        # Sliding expiry: a session in use stays alive.
        DeviceSession.unscoped.filter(pk=session.pk).update(
            last_used_at=now, expires_at=now + timedelta(days=session_days()),
        )
    return user, session


def session_row(session, current=None):
    return {
        'id': session.pk,
        'user': {'id': session.user_id, 'name': session.user.get_full_name(), 'email': session.user.email},
        'device': {'id': session.device_id, 'code': session.device.device_code, 'kind': session.device.kind,
                   'branch_id': session.device.branch_id},
        'created_at': session.created_at.isoformat(),
        'last_used_at': session.last_used_at.isoformat(),
        'expires_at': session.expires_at.isoformat(),
        'current': current is not None and session.pk == current.pk,
    }
