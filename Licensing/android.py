"""
Android licence (D9, D21; Phase 7). The server is the authority.

``licence_state(business_id)`` is the single function every check uses:

    NONE       no licence
    ACTIVE     valid, more than LICENCE_EXPIRING_DAYS left (or lifetime)
    EXPIRING   valid, LICENCE_EXPIRING_DAYS or fewer left (warning)
    GRACE      expired up to LICENCE_GRACE_DAYS ago: full use with a warning
    EXPIRED    past the grace period: new transactions blocked
    SUSPENDED  suspended by the platform admin: like EXPIRED, no grace

Blocking applies only when ``ANDROID_LICENCE_ENFORCEMENT`` is on (P7-1).
Nothing is ever deleted; viewing, sync of earlier operations, sign-in and
renewal requests always work.

The phone receives a signed statement of the state (P7-2) and applies it
offline with its own trusted time (Phase 6), never its raw clock.
"""
from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from django.conf import settings
from django.utils import timezone

STATEMENT_VERSION = 1

NONE, ACTIVE, EXPIRING, GRACE, EXPIRED, SUSPENDED = 'NONE', 'ACTIVE', 'EXPIRING', 'GRACE', 'EXPIRED', 'SUSPENDED'
BLOCKING_STATES = (NONE, EXPIRED, SUSPENDED)


@dataclass
class LicenceState:
    state: str
    plan: Optional[str]
    licence_id: Optional[int]
    expires_at: Optional[datetime]
    grace_ends_at: Optional[datetime]
    blocked_since: Optional[datetime]  # when new transactions stopped being allowed
    pos_limit: Optional[int]
    pos_used: int
    enforced: bool

    @property
    def blocks_new_transactions(self) -> bool:
        return self.enforced and self.state in BLOCKING_STATES

    def as_dict(self) -> dict:
        iso = lambda d: d.isoformat() if d else None  # noqa: E731
        return {
            'state': self.state,
            'plan': self.plan,
            'expires_at': iso(self.expires_at),
            'grace_ends_at': iso(self.grace_ends_at),
            'blocked_since': iso(self.blocked_since),
            'blocks_new_transactions': self.blocks_new_transactions,
            'pos_limit': self.pos_limit,
            'pos_used': self.pos_used,
            'enforced': self.enforced,
        }


def current_licence(business_id):
    from .models import License
    return (License.unscoped.filter(business_id=business_id, is_active=True)
            .order_by('-issued_at', '-pk').first())


def active_pos_count(business_id) -> int:
    from Sync.models import Device
    return Device.unscoped.filter(business_id=business_id, kind=Device.POS, status='ACTIVE').count()


def licence_state(business_id, now: Optional[datetime] = None) -> LicenceState:
    now = now or timezone.now()
    enforced = bool(getattr(settings, 'ANDROID_LICENCE_ENFORCEMENT', False))
    lic = current_licence(business_id)
    used = active_pos_count(business_id)
    if lic is None:
        return LicenceState(NONE, None, None, None, None, None, None, used, enforced)

    grace = timedelta(days=getattr(settings, 'LICENCE_GRACE_DAYS', 7))
    expiring = timedelta(days=getattr(settings, 'LICENCE_EXPIRING_DAYS', 7))
    lifetime = lic.subscription_duration == 'lifetime' or lic.expires_at is None
    expires = None if lifetime else lic.expires_at
    grace_end = None if lifetime else expires + grace

    if lic.suspended_at:
        state, blocked_since = SUSPENDED, lic.suspended_at
    elif lifetime or now <= expires - expiring:
        state, blocked_since = ACTIVE, None
    elif now <= expires:
        state, blocked_since = EXPIRING, None
    elif now <= grace_end:
        state, blocked_since = GRACE, None
    else:
        state, blocked_since = EXPIRED, grace_end
    return LicenceState(state, lic.plan, lic.pk, expires, grace_end, blocked_since,
                        lic.machine_limit, used, enforced)


# ---------------------------------------------------------------- statement

def _generator():
    from .utils import LicenseKeyGenerator
    return LicenseKeyGenerator(private_key_path=settings.LICENSE_PRIVATE_KEY_PATH,
                               public_key_path=settings.LICENSE_PUBLIC_KEY_PATH)


def canonical(payload: dict) -> bytes:
    """The exact bytes that are signed: compact JSON with sorted keys, ASCII only."""
    return json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def signed_statement(business, now: Optional[datetime] = None) -> dict:
    """
    ``{"statement": "<canonical JSON>", "signature": "<base64 RSA PKCS#1 v1.5 SHA-256>"}``.
    The phone verifies the signature over the statement string as sent.
    """
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    now = now or timezone.now()
    state = licence_state(business.pk, now)
    payload = {
        'v': STATEMENT_VERSION,
        'business_public_id': str(business.public_id),
        'issued_at': now.isoformat(),
        **state.as_dict(),
    }
    body = canonical(payload)
    key = _generator()._load_private_key()
    signature = key.sign(body, padding.PKCS1v15(), hashes.SHA256())
    return {'statement': body.decode('ascii'), 'signature': base64.b64encode(signature).decode('ascii')}


def statement_or_none(business, now: Optional[datetime] = None) -> Optional[dict]:
    """Sync answers must never fail because of the licence: a missing key gives no statement."""
    try:
        return signed_statement(business, now)
    except Exception:  # noqa: BLE001 - logged by the caller's error handling if needed
        return None


# ---------------------------------------------------------------- enforcement

class LicenceBlocked(Exception):
    code = 'licence_blocked'

    def __init__(self, state: LicenceState):
        self.state = state
        super().__init__(blocked_message(state))


def blocked_message(state: LicenceState) -> str:
    if state.state == SUSPENDED:
        return 'This business licence is suspended. New sales and stock changes are blocked. Contact WillyPOS.'
    if state.state == NONE:
        return 'This business has no licence. New sales and stock changes are blocked. Contact WillyPOS.'
    return ('This business licence has expired and the 7-day grace period is over. New sales and stock changes '
            'are blocked until it is renewed. Earlier sales still upload.')


def assert_can_transact(business_id, occurred_at: Optional[datetime] = None, now=None) -> None:
    """
    Raise LicenceBlocked when new business transactions are not allowed.
    An operation made before the block started (``occurred_at``) is always accepted.
    """
    state = licence_state(business_id, now)
    if not state.blocks_new_transactions:
        return
    if occurred_at is not None and state.blocked_since is not None and occurred_at < state.blocked_since:
        return
    raise LicenceBlocked(state)


def assert_pos_slot_available(business_id, replacing: bool) -> None:
    """D21: a POS device beyond the plan's limit is refused; replacing a till does not count."""
    if replacing or not getattr(settings, 'ANDROID_LICENCE_ENFORCEMENT', False):
        return
    state = licence_state(business_id)
    if state.blocks_new_transactions:
        raise LicenceBlocked(state)
    if state.pos_limit is not None and state.pos_used >= state.pos_limit:
        from rest_framework.exceptions import PermissionDenied
        raise PermissionDenied({
            'error': f'Your {state.plan} plan allows {state.pos_limit} till(s), and {state.pos_used} are in use. '
                     'Retire a till or upgrade the plan.',
            'code': 'licence_device_limit',
        })


# ---------------------------------------------------------------- online requests

# Online requests that create new business transactions (D21). Matched on the
# path; only POST is checked (creating, approving, converting, paying).
LICENSED_ONLINE_PATHS = (
    re.compile(r'^/api/sales/sales/'),
    re.compile(r'^/api/sales/returns/'),
    re.compile(r'^/api/sales/invoices/'),
    re.compile(r'^/api/sales/laybys/$'),
    re.compile(r'^/api/sales/layby-payments/'),
    re.compile(r'^/api/sales/quotations/\d+/convert'),
    re.compile(r'^/api/inventory/purchases/'),
    re.compile(r'^/api/inventory/adjustments/'),
    re.compile(r'^/api/inventory/transactions/'),
)
NOT_LICENSED_ONLINE_PATHS = (
    re.compile(r'/cancel/?$'),
)


def is_licensed_request(method: str, path: str) -> bool:
    if method != 'POST':
        return False
    if any(p.search(path) for p in NOT_LICENSED_ONLINE_PATHS):
        return False
    return any(p.search(path) for p in LICENSED_ONLINE_PATHS)


def install_drf_hook():
    """After DRF's checks, refuse new transactions online when the licence blocks them."""
    from rest_framework.exceptions import PermissionDenied
    from rest_framework.views import APIView

    if getattr(APIView, '_willypos_licence_hook', False):
        return
    original = APIView.initial

    def initial(self, request, *args, **kwargs):
        original(self, request, *args, **kwargs)
        if not is_licensed_request(request.method, request.path):
            return
        # D20: a monitoring phone reads reports; it never records transactions.
        device = getattr(getattr(request, 'auth', None), 'device', None)
        if device is not None and getattr(device, 'kind', None) == 'MONITOR':
            raise PermissionDenied({'error': 'A monitoring phone cannot record sales or stock changes.',
                                    'code': 'monitor_device'})
        if not getattr(settings, 'ANDROID_LICENCE_ENFORCEMENT', False):
            return
        from Core.tenancy import current_business_id
        business_id = current_business_id()
        if business_id is None:
            return
        try:
            assert_can_transact(business_id)
        except LicenceBlocked as exc:
            raise PermissionDenied({'error': str(exc), 'code': LicenceBlocked.code})

    APIView.initial = initial
    APIView._willypos_licence_hook = True
