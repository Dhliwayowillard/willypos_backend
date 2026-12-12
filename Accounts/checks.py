from django.conf import settings
from django.core.checks import Warning, register


@register('security', deploy=True)
def two_factor_key_check(app_configs, **kwargs):
    if (getattr(settings, 'TWO_FACTOR_ENCRYPTION_KEY', '') or '').strip():
        return []
    return [
        Warning(
            'TWO_FACTOR_ENCRYPTION_KEY is not set; two-factor secrets are encrypted '
            'with a key derived from SECRET_KEY, so rotating SECRET_KEY breaks 2FA.',
            hint='Set TWO_FACTOR_ENCRYPTION_KEY, then run manage.py rotate_two_factor_key.',
            id='accounts.W001',
        )
    ]
