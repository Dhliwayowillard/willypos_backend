"""
Phase 8: owner email verification (approved 2026-12-09, DECISIONS "Owner email
verification").

- Registration creates a pending verification and emails a 6-digit code.
  Setup continues at once; the free trial starts only when the code is entered.
- Only an HMAC of the code is stored (keyed with SECRET_KEY, bound to the user
  and the email). The code is never logged.
- A code lasts EMAIL_CODE_MINUTES (15). Five wrong tries end that code; a new
  one must be sent. Sending: at most one a minute and EMAIL_CODE_MAX_SENDS (5)
  in 24 hours.
- A user with no verification row (everyone who existed before Phase 8, and
  staff added by an owner) is not asked to verify.

API (signed in, the user's own email only):
    GET  /api/registration/email/          -> status
    POST /api/registration/email/verify/   {"code": "123456"}
    POST /api/registration/email/resend/
"""
import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import BusinessMembership, EmailVerification, TrialClaim

logger = logging.getLogger(__name__)

WINDOW = timedelta(hours=24)
RESEND_GAP = timedelta(seconds=60)
MAX_ATTEMPTS = 5


def _minutes():
    return int(getattr(settings, 'EMAIL_CODE_MINUTES', 15))


def _max_sends():
    return int(getattr(settings, 'EMAIL_CODE_MAX_SENDS', 5))


def _hash(row, code):
    message = f'{row.user_id}:{row.email.strip().lower()}:{code}'.encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


class VerificationError(Exception):
    def __init__(self, code, message, status=400, **extra):
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, status, extra


def status_for(user):
    row = EmailVerification.objects.filter(user=user).first()
    if row is None:
        return {'required': False, 'verified': True, 'email': user.email}
    now = timezone.now()
    wait = 0
    if row.last_sent_at and now - row.last_sent_at < RESEND_GAP:
        wait = int((RESEND_GAP - (now - row.last_sent_at)).total_seconds()) + 1
    return {
        'required': True,
        'verified': row.is_verified,
        'email': row.email,
        'code_expires_at': row.code_expires_at.isoformat() if row.code_expires_at and not row.is_verified else None,
        'resend_in_seconds': 0 if row.is_verified else wait,
    }


def start_for_new_owner(user):
    """Called inside the registration transaction. The email goes out after commit."""
    row = EmailVerification.objects.create(user=user, email=user.email)
    code = _new_code(row, timezone.now())
    transaction.on_commit(lambda: _deliver(row.email, code))
    return row


def _new_code(row, now):
    if row.window_started_at is None or now - row.window_started_at >= WINDOW:
        row.window_started_at, row.sends_in_window = now, 0
    code = f'{secrets.randbelow(1_000_000):06d}'
    row.code_hash = _hash(row, code)
    row.code_expires_at = now + timedelta(minutes=_minutes())
    row.attempts = 0
    row.sends_in_window += 1
    row.last_sent_at = now
    row.save()
    return code


def _deliver(email, code):
    subject = 'Your WillyPOS confirmation code'
    body = (
        f'Your confirmation code is {code}.\n\n'
        f'Enter it in the WillyPOS app within {_minutes()} minutes to confirm your email '
        'and start your free trial.\n\nIf you did not create a WillyPOS business, ignore this email.'
    )
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False)
        return True
    except Exception as exc:  # the owner can press "Send again"; the code is not logged
        logger.warning('Email verification: sending failed (%s).', type(exc).__name__)
        return False


def resend(user):
    with transaction.atomic():
        row = EmailVerification.objects.select_for_update().filter(user=user).first()
        if row is None or row.is_verified:
            raise VerificationError('not_needed', 'This email is already confirmed.', 409)
        now = timezone.now()
        if row.last_sent_at and now - row.last_sent_at < RESEND_GAP:
            raise VerificationError('too_soon', 'Wait a minute before asking for another code.', 429,
                                    retry_after=int((RESEND_GAP - (now - row.last_sent_at)).total_seconds()) + 1)
        in_window = row.window_started_at and now - row.window_started_at < WINDOW
        if in_window and row.sends_in_window >= _max_sends():
            raise VerificationError('too_many_codes', 'Too many codes today. Try again tomorrow.', 429)
        code = _new_code(row, now)
        email = row.email
        transaction.on_commit(lambda: _deliver(email, code))
    return status_for(user)


def verify(user, code):
    code = ''.join(ch for ch in str(code or '') if ch.isdigit())
    if len(code) != 6:
        raise VerificationError('bad_code', 'Enter the 6-digit code from the email.')
    with transaction.atomic():
        row = EmailVerification.objects.select_for_update().filter(user=user).first()
        if row is None or row.is_verified:
            return {**status_for(user), 'trial': None}
        now = timezone.now()
        if not row.code_hash or row.code_expires_at is None or now >= row.code_expires_at:
            raise VerificationError('code_expired', 'This code has expired. Send a new one.', 410)
        if row.attempts >= MAX_ATTEMPTS:
            raise VerificationError('too_many_attempts', 'Too many wrong codes. Send a new one.', 429)
        wrong = not hmac.compare_digest(row.code_hash, _hash(row, code))
        if wrong:
            # Saved and committed before the error is raised (raising inside the
            # transaction would roll the count back).
            row.attempts += 1
            row.save(update_fields=['attempts'])
            left = MAX_ATTEMPTS - row.attempts
        else:
            row.verified_at = now
            row.code_hash = ''
            row.save(update_fields=['verified_at', 'code_hash'])
            trial = _start_trial(user, now)
    if wrong:
        raise VerificationError('wrong_code', 'That code is not right.' + (
            f' {left} tries left.' if left else ' Send a new one.'), 400, tries_left=left)
    return {**status_for(user), 'trial': trial}


def _start_trial(user, now):
    """The trial starts now, once per owner email (D21). Returns a summary or None."""
    from Licensing.models import License

    membership = BusinessMembership.objects.filter(
        user=user, role=BusinessMembership.OWNER, is_active=True).select_related('business').first()
    if membership is None:
        return None
    business = membership.business
    if License.unscoped.filter(business=business, is_active=True).exists():
        return None
    try:
        with transaction.atomic():
            TrialClaim.objects.create(email_hash=TrialClaim.hash_email(user.email), business=business)
    except IntegrityError:
        return {'status': 'NONE', 'reason': 'A free trial was already used with this owner email.'}
    lic = License.unscoped.create(
        business=business,
        license_key=f'WPA-{secrets.token_urlsafe(24)}',
        plan='free_trial', subscription_duration='trial',
        machine_limit=License.PLAN_MACHINE_LIMITS['free_trial'],
        activated_at=now, expires_at=now + timedelta(days=getattr(settings, 'TRIAL_DAYS', 30)),
        customer_name=business.name, customer_email=user.email,
        notes='Android trial, started when the owner confirmed their email (Phase 8, D21).',
    )
    return {'status': 'TRIAL', 'plan': lic.plan, 'expires_at': lic.expires_at.isoformat()}
