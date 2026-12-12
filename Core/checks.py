"""Phase 8: registration may be open only with real email delivery (approved 2026-12-09).

Two layers:
- ``registration_enabled()`` (Core/registration.py) keeps the endpoints closed when
  DEBUG is off and email is not delivered. This cannot be skipped.
- ``manage.py check --deploy`` reports the same problem before a release.

Django's test backend (locmem) counts as delivery: the test runner installs it.
"""
from django.conf import settings
from django.core import checks

NOT_DELIVERED = (
    'django.core.mail.backends.console.EmailBackend',
    'django.core.mail.backends.dummy.EmailBackend',
    'django.core.mail.backends.filebased.EmailBackend',
)


def email_is_delivered():
    backend = getattr(settings, 'EMAIL_BACKEND', '')
    if backend in NOT_DELIVERED:
        return False
    if backend.endswith('smtp.EmailBackend') and getattr(settings, 'EMAIL_HOST', '') in ('', 'localhost', '127.0.0.1'):
        return False
    return True


@checks.register(checks.Tags.security, deploy=True)
def registration_needs_email(app_configs, **kwargs):
    if not getattr(settings, 'REGISTRATION_ENABLED', False) or email_is_delivered():
        return []
    return [checks.Error(
        'REGISTRATION_ENABLED is on, but email is not delivered, so owners could not confirm their email. '
        'Registration stays closed unless DEBUG is on.',
        hint='Configure EMAIL_BACKEND/EMAIL_HOST for real delivery, or keep REGISTRATION_ENABLED=False.',
        id='willypos.E001',
    )]
