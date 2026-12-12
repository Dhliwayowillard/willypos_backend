from django.contrib import admin
from django.contrib import messages
from django.utils import timezone

from .models import License, LicenseRenewalAudit, LicenseRenewalRequest


@admin.register(License)
class LicenseAdmin(admin.ModelAdmin):
    list_display = [
        'license_key',
        'plan',
        'subscription_duration',
        'customer_name',
        'is_active',
        'is_valid',
        'days_remaining',
        'machine_limit_display',
        'issued_at',
        'expires_at'
    ]
    list_filter = [
        'plan',
        'subscription_duration',
        'is_active',
        'issued_at',
        'activated_at'
    ]
    search_fields = [
        'license_key',
        'customer_name',
        'customer_email'
    ]
    readonly_fields = [
        'license_key',
        'signature',
        'license_payload',
        'issued_at',
        'activated_at',
    ]

    fieldsets = (
        ('License Information', {
            'fields': ('license_key', 'plan', 'subscription_duration', 'machine_limit')
        }),
        ('Status', {
            'fields': ('is_active', 'issued_at', 'activated_at', 'expires_at')
        }),
        ('Suspension (D21: like expiry, no grace; audited)', {
            'fields': ('suspended_at', 'suspended_reason')
        }),
        ('Payload', {
            'fields': ('license_payload',)
        }),
        ('Customer', {
            'fields': ('customer_name', 'customer_email')
        }),
        ('Security', {
            'fields': ('signature',),
            'classes': ('collapse',)
        }),
        ('Notes', {
            'fields': ('notes',),
            'classes': ('collapse',)
        })
    )

    def is_valid(self, obj):
        return obj.is_valid
    is_valid.boolean = True
    is_valid.short_description = 'Valid'

    def days_remaining(self, obj):
        return obj.days_remaining
    days_remaining.short_description = 'Days Remaining'

    actions = ['suspend_licences', 'reinstate_licences']

    def _audit(self, request, lic, action, reason):
        LicenseRenewalAudit.objects.create(
            license=lic, action=action, old_expires_at=lic.expires_at, new_expires_at=lic.expires_at,
            reason=reason, actor=getattr(request.user, 'email', '') or str(request.user),
            metadata={'business_id': lic.business_id})

    def save_model(self, request, obj, form, change):
        before = License.unscoped.filter(pk=obj.pk).values_list('suspended_at', flat=True).first() if change else None
        super().save_model(request, obj, form, change)
        if bool(before) != bool(obj.suspended_at):
            action = LicenseRenewalAudit.ACTION_SUSPENDED if obj.suspended_at else LicenseRenewalAudit.ACTION_REINSTATED
            self._audit(request, obj, action, obj.suspended_reason or 'Changed in the admin form.')

    @admin.action(description='Suspend selected licences (blocks new transactions, no grace)')
    def suspend_licences(self, request, queryset):
        n = 0
        for lic in queryset.filter(suspended_at__isnull=True):
            lic.suspended_at = timezone.now()
            lic.suspended_reason = lic.suspended_reason or 'Suspended by the platform administrator.'
            lic.save(update_fields=['suspended_at', 'suspended_reason'])
            self._audit(request, lic, LicenseRenewalAudit.ACTION_SUSPENDED, lic.suspended_reason)
            n += 1
        self.message_user(request, f'{n} licence(s) suspended.', messages.WARNING)

    @admin.action(description='Reinstate selected licences')
    def reinstate_licences(self, request, queryset):
        n = 0
        for lic in queryset.filter(suspended_at__isnull=False):
            reason = lic.suspended_reason
            lic.suspended_at, lic.suspended_reason = None, ''
            lic.save(update_fields=['suspended_at', 'suspended_reason'])
            self._audit(request, lic, LicenseRenewalAudit.ACTION_REINSTATED, f'Reinstated (was: {reason})')
            n += 1
        self.message_user(request, f'{n} licence(s) reinstated.')


@admin.register(LicenseRenewalAudit)
class LicenseRenewalAuditAdmin(admin.ModelAdmin):
    list_display = [
        'license',
        'action',
        'old_expires_at',
        'new_expires_at',
        'actor',
        'created_at',
    ]
    list_filter = [
        'action',
        'created_at',
    ]
    search_fields = [
        'license__license_key',
        'actor',
        'machine_fingerprint',
        'reason',
    ]
    readonly_fields = [
        'license',
        'action',
        'old_expires_at',
        'new_expires_at',
        'reason',
        'actor',
        'machine_fingerprint',
        'metadata',
        'created_at',
    ]


@admin.register(LicenseRenewalRequest)
class LicenseRenewalRequestAdmin(admin.ModelAdmin):
    """Owners' renewal requests (Phase 7). Renew the licence itself, then mark the request done."""

    list_display = ['id', 'business', 'requested_by', 'requested_plan', 'status', 'created_at', 'handled_at']
    list_filter = ['status', 'requested_plan']
    readonly_fields = ['business', 'license', 'requested_by', 'requested_plan', 'note', 'created_at']
    actions = ['mark_done']

    def get_queryset(self, request):
        return LicenseRenewalRequest.unscoped.select_related('business', 'requested_by')

    @admin.action(description='Mark selected requests as done')
    def mark_done(self, request, queryset):
        n = queryset.filter(status=LicenseRenewalRequest.OPEN).update(
            status=LicenseRenewalRequest.DONE, handled_at=timezone.now())
        self.message_user(request, f'{n} request(s) marked done.')
