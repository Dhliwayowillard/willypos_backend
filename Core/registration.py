"""
Phase 3: business registration.

One atomic call creates a business and its owner, and retries are safe.

Flow (the app's setup wizard):

1. ``POST /api/registration/sessions/`` with a random ``setup_id`` the app
   generated and stored. Creates (or returns) a resumable setup session.
2. ``PATCH /api/registration/sessions/<setup_id>/`` saves wizard progress
   (``step``, ``data``). Passwords are refused here; nothing secret is kept.
3. ``POST /api/registration/sessions/<setup_id>/complete/`` with the final
   business, branch, owner and payment methods. In one transaction it creates:
   the business, its settings (currency, D14), the owner account and OWNER
   membership, the first branch and its stock location, payment methods, a
   pending email verification (Phase 8) and a sign-in token. The 6-digit code
   is emailed after commit; the free trial (D21, once per owner email) starts
   when the owner enters it (Core/email_verification.py).

Idempotency: the session row is locked for the whole call. A retry of
``complete`` with the same payload returns the same business (and the
owner's token). A different payload for a completed session is refused (409).

Registration is OFF unless ``REGISTRATION_ENABLED`` is set: the plan onboards
no new business until Release D.
"""
import hashlib
import json
import secrets
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import APIException

from Accounts.models import User
from .models import (
    Branch, BusinessMembership, BusinessSettings, CompanyProfile, PaymentMethod, SetupSession, TrialClaim,
)
from .tenancy import business_context

MAX_DATA_BYTES = 20_000


class RegistrationError(APIException):
    def __init__(self, code, message, http_status=status.HTTP_400_BAD_REQUEST):
        self.status_code = http_status
        super().__init__({'error': message, 'code': code})


# --- input --------------------------------------------------------------

class BusinessInput(serializers.Serializer):
    name = serializers.CharField(min_length=2, max_length=150, trim_whitespace=True)
    country = serializers.CharField(max_length=2, required=False, allow_blank=True, default='')
    timezone = serializers.CharField(max_length=64, required=False, default='Africa/Harare')
    currency_code = serializers.CharField(max_length=3, required=False, default='USD')
    phone = serializers.CharField(max_length=40, required=False, allow_blank=True, default='')
    email = serializers.EmailField(required=False, allow_blank=True, default='')
    address = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')
    city = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')

    def validate_country(self, value):
        value = (value or '').strip().upper()
        if value and (len(value) != 2 or not value.isalpha()):
            raise serializers.ValidationError('Use a two-letter country code, for example ZW.')
        return value

    def validate_timezone(self, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise serializers.ValidationError('Unknown time zone.')
        return value

    def validate_currency_code(self, value):
        value = (value or '').strip().upper()
        if len(value) != 3 or not value.isalpha():
            raise serializers.ValidationError('Use a three-letter currency code, for example USD.')
        return value


class BranchInput(serializers.Serializer):
    name = serializers.CharField(max_length=120, required=False, default='Main', trim_whitespace=True)
    code = serializers.CharField(max_length=20, required=False, default='MAIN', trim_whitespace=True)

    def validate_code(self, value):
        return value.upper()


class OwnerInput(serializers.Serializer):
    first_name = serializers.CharField(max_length=150, trim_whitespace=True)
    last_name = serializers.CharField(max_length=150, trim_whitespace=True)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True, default='')
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_email(self, value):
        return value.strip().lower()

    def validate(self, attrs):
        probe = User(email=attrs['email'], first_name=attrs['first_name'], last_name=attrs['last_name'])
        try:
            validate_password(attrs['password'], user=probe)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({'password': list(exc.messages)})
        return attrs


class CompleteInput(serializers.Serializer):
    business = BusinessInput()
    branch = BranchInput(required=False)
    owner = OwnerInput()
    payment_methods = serializers.ListField(
        child=serializers.CharField(max_length=60, trim_whitespace=True),
        required=False, allow_empty=False, max_length=10,
    )

    def validate_payment_methods(self, value):
        seen, names = set(), []
        for name in value:
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                names.append(name)
        if not names:
            raise serializers.ValidationError('At least one payment method is required.')
        return names


# --- helpers ------------------------------------------------------------

def registration_enabled():
    if not getattr(settings, 'REGISTRATION_ENABLED', False):
        return False
    # Phase 8: owners must be able to confirm their email, so a live server
    # without email delivery keeps registration closed (see Core/checks.py).
    from .checks import email_is_delivered
    return bool(settings.DEBUG or email_is_delivered())


def payload_hash(validated):
    """Hash of the request without the password, to recognise a retry."""
    clean = json.loads(json.dumps(validated, default=str))
    clean.get('owner', {}).pop('password', None)
    return hashlib.sha256(json.dumps(clean, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def contains_secret(value):
    if isinstance(value, dict):
        return any('password' in str(k).lower() or contains_secret(v) for k, v in value.items())
    if isinstance(value, list):
        return any(contains_secret(v) for v in value)
    return False


def open_session(setup_id):
    """Create or return the setup session for ``setup_id``."""
    hours = getattr(settings, 'SETUP_SESSION_HOURS', 24)
    session, _ = SetupSession.objects.get_or_create(
        setup_id=setup_id, defaults={'expires_at': timezone.now() + timedelta(hours=hours)},
    )
    return session


def session_view(session):
    body = {
        'setup_id': str(session.setup_id),
        'status': 'EXPIRED' if session.is_expired else session.status,
        'step': session.step,
        'data': session.data,
        'expires_at': session.expires_at.isoformat(),
    }
    if session.status == SetupSession.COMPLETED and session.business_id:
        body['business'] = {'public_id': str(session.business.public_id), 'name': session.business.name}
    return body


def _result(session, created):
    # The answer describes the new business only. A retry arrives signed out (no
    # business context), so read it in that business's own scope (D13).
    with business_context(session.business_id):
        return _result_in_business(session, created)


def _result_in_business(session, created):
    business = session.business
    owner = session.owner
    token, _ = Token.objects.get_or_create(user=owner)
    branch = owner.branch
    licence = None
    from Licensing.models import License
    lic = License.unscoped.filter(business=business).order_by('-issued_at').first()
    if lic is not None:
        licence = {
            'plan': lic.plan, 'status': 'TRIAL' if lic.plan == 'free_trial' else 'ACTIVE',
            'expires_at': lic.expires_at.isoformat() if lic.expires_at else None,
        }
    from .email_verification import status_for
    verification = status_for(owner)
    if licence is None and verification['required'] and not verification['verified']:
        if TrialClaim.objects.filter(email_hash=TrialClaim.hash_email(owner.email)).exists():
            licence = {'plan': None, 'status': 'NONE', 'expires_at': None,
                       'reason': 'A free trial was already used with this owner email.'}
        else:
            licence = {'plan': None, 'status': 'PENDING_VERIFICATION', 'expires_at': None,
                       'reason': 'We emailed you a 6-digit code. Enter it to start your 30-day free trial.'}
    return {
        'created': created,
        'email_verification': verification,
        'setup_id': str(session.setup_id),
        'business': {
            'public_id': str(business.public_id), 'name': business.name,
            'currency_code': business.settings.currency_code, 'timezone': business.timezone,
        },
        'branch': {'id': branch.pk, 'name': branch.name, 'code': branch.code} if branch else None,
        'owner': {'id': owner.pk, 'email': owner.email, 'full_name': owner.get_full_name()},
        'token': token.key,
        'licence': licence or {'plan': None, 'status': 'NONE', 'expires_at': None,
                               'reason': 'A free trial was already used with this owner email.'},
    }


# --- the atomic call ----------------------------------------------------

def complete_registration(setup_id, data):
    """Create the business and its owner in one transaction (idempotent)."""
    serializer = CompleteInput(data=data)
    serializer.is_valid(raise_exception=True)
    validated = serializer.validated_data
    request_hash = payload_hash(validated)

    open_session(setup_id)  # the session may not exist yet: create it outside the lock
    with transaction.atomic():
        session = SetupSession.objects.select_for_update().get(setup_id=setup_id)
        if session.status == SetupSession.COMPLETED:
            if session.request_hash == request_hash and session.business_id and session.owner_id:
                # A retry gets the owner's token back, so it must prove it knows the password
                # (the hash leaves the password out, and the setup id alone is not a secret).
                if not session.owner.check_password(validated['owner']['password']):
                    raise RegistrationError(
                        'setup_already_completed',
                        'This setup was already completed with different details.',
                        status.HTTP_409_CONFLICT,
                    )
                return _result(session, created=False)
            raise RegistrationError(
                'setup_already_completed',
                'This setup was already completed with different details.',
                status.HTTP_409_CONFLICT,
            )
        if session.is_expired:
            raise RegistrationError('setup_expired', 'This setup has expired. Start again.', status.HTTP_410_GONE)

        owner_in = validated['owner']
        if User.objects.filter(email__iexact=owner_in['email']).exists() or \
                User.objects.filter(username__iexact=owner_in['email']).exists():
            raise RegistrationError(
                'email_in_use', 'An account with this email already exists. Sign in instead.',
                status.HTTP_409_CONFLICT,
            )

        try:
            session = _create_everything(session, validated, request_hash)
        except IntegrityError:
            raise RegistrationError(
                'registration_conflict', 'The business could not be created. Try again.',
                status.HTTP_409_CONFLICT,
            )
    return _result(session, created=True)


def _create_everything(session, validated, request_hash):
    now = timezone.now()
    biz_in = validated['business']
    branch_in = validated.get('branch') or {'name': 'Main', 'code': 'MAIN'}
    owner_in = validated['owner']

    business = CompanyProfile.objects.create(
        name=biz_in['name'], country=biz_in.get('country', ''), timezone=biz_in['timezone'],
        phone=biz_in.get('phone', ''), email=biz_in.get('email', ''),
        address=biz_in.get('address', ''), city=biz_in.get('city', ''),
        status=CompanyProfile.ACTIVE, setup_completed_at=now,
    )
    BusinessSettings.objects.create(business=business, currency_code=biz_in['currency_code'])

    with business_context(business.pk):
        owner = User(
            username=owner_in['email'], email=owner_in['email'],
            first_name=owner_in['first_name'], last_name=owner_in['last_name'],
            phone=owner_in.get('phone') or None, role=User.ADMIN,
            is_staff=False, is_superuser=False, is_platform_admin=False, is_active=True,
        )
        owner.set_password(owner_in['password'])
        owner._skip_membership_sync = True
        owner.save()

        branch = Branch.objects.create(
            name=branch_in['name'], code=branch_in['code'], created_by=owner, updated_by=owner,
        )
        owner.branch = branch
        owner._skip_membership_sync = True
        owner.save(update_fields=['branch'])
        BusinessMembership.objects.create(
            user=owner, business=business, role=BusinessMembership.OWNER, all_branches=True,
        )

        from Inventory.models import Location
        Location.objects.create(
            name='Main Warehouse', branch=branch, is_active=True, created_by=owner, updated_by=owner,
        )

        names = validated.get('payment_methods')
        if names:
            kinds = {name.casefold(): kind for name, kind in PaymentMethod.DEFAULTS}
            methods = [(name, kinds.get(name.casefold(), PaymentMethod.OTHER)) for name in names]
        else:
            methods = list(PaymentMethod.DEFAULTS)
        for index, (name, kind) in enumerate(methods):
            PaymentMethod.objects.create(business=business, name=name, kind=kind, sort_order=index)

        from .email_verification import start_for_new_owner
        start_for_new_owner(owner)

    session.status = SetupSession.COMPLETED
    session.business = business
    session.owner = owner
    session.request_hash = request_hash
    session.completed_at = now
    session.step = 'done'
    session.save()
    return session
