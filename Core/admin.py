"""Core admin (new in Phase 8). Only owner email confirmations are listed here."""
from django.contrib import admin

from .models import EmailVerification


@admin.register(EmailVerification)
class EmailVerificationAdmin(admin.ModelAdmin):
    """Phase 8: owner email confirmation. Read-only; the code hash is never shown."""

    list_display = ('email', 'user', 'verified_at', 'last_sent_at', 'sends_in_window', 'attempts')
    list_filter = (('verified_at', admin.EmptyFieldListFilter),)
    search_fields = ('email',)
    fields = ('user', 'email', 'verified_at', 'code_expires_at', 'attempts', 'sends_in_window',
              'window_started_at', 'last_sent_at', 'created_at')
    readonly_fields = fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
