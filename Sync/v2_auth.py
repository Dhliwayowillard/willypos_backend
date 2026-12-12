"""Device credentials for sync v2.

A registered shop device holds a long random secret. Only its SHA-256 hash is
stored, so a database leak does not reveal usable credentials. The secret is
high entropy (256 bits), so a fast hash is appropriate here.
"""
import hashlib
import hmac
import secrets

from rest_framework import exceptions

from .models import Device
from Core.rls import platform_function

DEVICE_TOKEN_HEADER = 'HTTP_X_DEVICE_TOKEN'
DEVICE_ID_HEADER = 'HTTP_X_DEVICE_ID'

# No 0/O/1/I/L so a code printed on a receipt cannot be misread.
DEVICE_CODE_ALPHABET = '23456789ABCDEFGHJKMNPQRSTUVWXYZ'


def new_device_token() -> str:
    return secrets.token_urlsafe(32)


def hash_device_token(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


@platform_function  # D13: finds a row by its secret across businesses
def new_device_code() -> str:
    """Random 4-character code, unique among all devices ever registered."""
    for _ in range(50):
        code = ''.join(secrets.choice(DEVICE_CODE_ALPHABET) for _ in range(4))
        # Device codes are global (printed on receipts): check every business.
        if not Device.unscoped.filter(device_code=code).exists():
            return code
    raise RuntimeError('Could not allocate a unique device code')


@platform_function  # D13: finds a row by its secret across businesses
def authenticate_device(request, allow_monitor=False) -> Device:
    """
    Return the ACTIVE device named by the request headers or raise 401/403.

    Sync endpoints refuse monitoring devices (D20: they never sell or sync);
    signing in on one passes ``allow_monitor=True``.
    """
    device_id = request.META.get(DEVICE_ID_HEADER, '')
    token = request.META.get(DEVICE_TOKEN_HEADER, '')
    if not device_id.isdigit() or not token:
        raise exceptions.AuthenticationFailed('Device credentials are required.')

    # The device is found before any business is known, so the lookup is unscoped.
    device = Device.unscoped.select_related('branch').filter(pk=int(device_id)).first()
    # Compare in constant time, and do the same work whether or not the id exists.
    expected = device.token_hash if device else hash_device_token('x')
    if not hmac.compare_digest(expected, hash_device_token(token)) or device is None:
        raise exceptions.AuthenticationFailed('Invalid device credentials.')
    if device.status != 'ACTIVE':
        raise exceptions.PermissionDenied(
            {'detail': 'This device is no longer registered.', 'code': 'device_not_active'}
        )
    if device.kind == Device.MONITOR and not allow_monitor:
        raise exceptions.PermissionDenied(
            {'detail': 'A monitoring device cannot sync or record sales.', 'code': 'monitor_device'}
        )
    activate_device_business(request, device)
    return device


def activate_device_business(request, device):
    """
    Request scoping for sync: business data means the device's business.

    When a user is also signed in (snapshot requests), the user must act for
    that same business; otherwise the request is refused.
    """
    from Core.tenancy import current_business_id, set_current_business

    user = getattr(request, 'user', None)
    if getattr(user, 'is_authenticated', False):
        if current_business_id() != device.business_id:
            raise exceptions.PermissionDenied(
                {'detail': 'This device belongs to a different business.', 'code': 'device_business_mismatch'}
            )
    set_current_business(device.business_id)
    request.business_id = device.business_id
