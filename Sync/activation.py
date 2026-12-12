"""Activation codes: how a new phone joins a branch (Phase 5).

An owner, admin or manager creates a code; the new phone sends it with its
installation fingerprint and receives a device credential. The code is
8 characters from the receipt alphabet (31**8, about 8.5e11 possibilities),
lives 15 minutes, is used once, and the endpoint is rate-limited. It is
stored as an HMAC keyed with SECRET_KEY, so a copy of the database alone
does not reveal usable codes.
"""
import hashlib
import hmac
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException

from Core.models import CompanyProfile
from Core.tenancy import business_context

from .models import Device, DeviceActivationCode
from .v2_auth import DEVICE_CODE_ALPHABET, hash_device_token, new_device_code, new_device_token
from Core.rls import platform_function

CODE_LENGTH = 8


class ActivationError(APIException):
    def __init__(self, code, message, http_status=status.HTTP_400_BAD_REQUEST):
        self.status_code = http_status
        super().__init__({'error': message, 'code': code})


def code_minutes():
    return int(getattr(settings, 'ACTIVATION_CODE_MINUTES', 15))


def normalise_code(raw) -> str:
    return ''.join(ch for ch in str(raw or '').upper() if ch.isalnum())


def hash_code(code: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode('utf-8'), normalise_code(code).encode('utf-8'),
                    hashlib.sha256).hexdigest()


def display_code(code: str) -> str:
    return f'{code[:4]}-{code[4:]}'


def create_code(user, branch, kind=Device.POS, replace_existing=False):
    """Create a code for ``branch``; return (row, code). The code is shown once."""
    for _ in range(20):
        code = ''.join(secrets.choice(DEVICE_CODE_ALPHABET) for _ in range(CODE_LENGTH))
        try:
            with transaction.atomic():
                row = DeviceActivationCode.objects.create(
                    business_id=branch.business_id, branch=branch, kind=kind, replace_existing=replace_existing,
                    code_hash=hash_code(code), hint=code[-2:], created_by=user,
                    expires_at=timezone.now() + timedelta(minutes=code_minutes()),
                )
            return row, code
        except IntegrityError:
            continue  # astronomically unlikely clash: draw again
    raise RuntimeError('Could not allocate an activation code')


@platform_function  # D13: finds a row by its secret across businesses
def activate(raw_code, fingerprint, app_version='', schema_version=0):
    """
    Register this phone with the code's business and branch.

    Returns (device, token, code_row). A wrong, used, cancelled or expired code
    gives the same answer, so the endpoint does not reveal which codes exist.
    For a POS code, a branch that already has an active POS device is refused
    unless the code allows replacing it; the same installation activating
    again only receives a fresh credential.
    """
    token = new_device_token()
    now = timezone.now()
    with transaction.atomic():
        row = (
            DeviceActivationCode.unscoped.select_for_update(of=('self',)).select_related('branch')
            .select_related('business').filter(code_hash=hash_code(raw_code)).first()
        )
        if row is None or not row.is_usable:
            raise ActivationError('code_invalid', 'This activation code is not valid. Ask for a new one.',
                                  status.HTTP_400_BAD_REQUEST)
        if row.business.status == CompanyProfile.CLOSED:
            raise ActivationError('code_invalid', 'This activation code is not valid. Ask for a new one.',
                                  status.HTTP_400_BAD_REQUEST)
        with business_context(row.business_id):
            device = _activate_row(row, fingerprint, token, app_version, schema_version, now)
    return device, token, row


def _activate_row(row, fingerprint, token, app_version, schema_version, now):
    from Accounts.device_sessions import revoke_sessions
    from Accounts.models import DeviceSession

    branch = row.branch
    if not branch.is_active:
        raise ActivationError('branch_inactive', 'This branch is not active.', status.HTTP_409_CONFLICT)

    common = dict(app_version=app_version, schema_version=schema_version)
    if row.kind == Device.POS:
        active = (
            Device.unscoped.select_for_update()
            .filter(branch=branch, status='ACTIVE', kind=Device.POS).first()
        )
        if active and active.install_fingerprint_hash == fingerprint:
            active.token_hash = hash_device_token(token)
            active.app_version, active.schema_version = app_version, schema_version
            active.save(update_fields=['token_hash', 'app_version', 'schema_version', 'updated_at'])
            device = active
        else:
            if active and not row.replace_existing:
                raise ActivationError(
                    'device_already_registered',
                    'This branch already has an active till. Ask the owner for a code that replaces it.',
                    status.HTTP_409_CONFLICT,
                )
            if not active:
                _check_pos_licence(row.business_id)  # D21: a new till counts; a replacement does not
            if active:
                active.status, active.revoked_at, active.revoked_by = 'REPLACED', now, row.created_by
                active.save(update_fields=['status', 'revoked_at', 'revoked_by', 'updated_at'])
                revoke_sessions(DeviceSession.unscoped.filter(device=active), reason='device_replaced')
            device = _new_device(row, fingerprint, token, **common)
    else:
        # Reinstalling the same monitoring phone replaces its old registration.
        for old in Device.unscoped.select_for_update().filter(
            business_id=row.business_id, kind=Device.MONITOR, status='ACTIVE',
            install_fingerprint_hash=fingerprint,
        ):
            old.status, old.revoked_at, old.revoked_by = 'REPLACED', now, row.created_by
            old.save(update_fields=['status', 'revoked_at', 'revoked_by', 'updated_at'])
            revoke_sessions(DeviceSession.unscoped.filter(device=old), reason='device_replaced')
        device = _new_device(row, fingerprint, token, **common)

    row.used_at, row.device = now, device
    row.save(update_fields=['used_at', 'device'])
    return device


def _check_pos_licence(business_id):
    from rest_framework.exceptions import PermissionDenied

    from Licensing.android import LicenceBlocked, assert_pos_slot_available
    try:
        assert_pos_slot_available(business_id, replacing=False)
    except LicenceBlocked as exc:
        raise ActivationError('licence_blocked', str(exc), status.HTTP_403_FORBIDDEN)
    except PermissionDenied as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        raise ActivationError('licence_device_limit', str(detail.get('error', exc.detail)),
                              status.HTTP_403_FORBIDDEN)


def _new_device(row, fingerprint, token, app_version, schema_version):
    try:
        with transaction.atomic():
            return Device.unscoped.create(
                business_id=row.business_id, branch=row.branch, kind=row.kind,
                install_fingerprint_hash=fingerprint, device_code=new_device_code(), status='ACTIVE',
                token_hash=hash_device_token(token), app_version=app_version, schema_version=schema_version,
                registered_by=row.created_by,
            )
    except IntegrityError:
        raise ActivationError('registration_race', 'Another activation for this branch is in progress. Try again.',
                              status.HTTP_409_CONFLICT)
