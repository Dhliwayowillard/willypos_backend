import uuid
from Core.tenancy import TenantManager, business_fk
from django.conf import settings
from django.db import models

class SyncOperation(models.Model):
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('PROCESSING', 'Processing'),
        ('SUCCESS', 'Success'),
        ('FAILED', 'Failed'),
    ]

    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # deliberate platform-level lookups only

    device_id = models.CharField(max_length=100, db_index=True)
    operation_id = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    entity_type = models.CharField(max_length=50, db_index=True)
    action = models.CharField(max_length=20)
    payload = models.JSONField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING', db_index=True)
    attempt_count = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    # Added for sync v2. The FK is named sync_device because device_id above is a plain text column.
    sync_device = models.ForeignKey(
        'Sync.Device', null=True, blank=True, on_delete=models.PROTECT, related_name='operations'
    )
    op_type = models.CharField(max_length=40, blank=True, default='', db_index=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+'
    )
    schema_version = models.PositiveIntegerField(null=True, blank=True)
    payload_hash = models.CharField(max_length=64, blank=True, default='')
    result_json = models.JSONField(null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"{self.action} {self.entity_type} - {self.status}"


class Device(models.Model):
    """A registered shop device. One ACTIVE device per branch."""

    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('ACTIVE', 'Active'),
        ('REVOKED', 'Revoked'),
        ('REPLACED', 'Replaced'),
    ]
    POS = 'POS'
    MONITOR = 'MONITOR'
    KIND_CHOICES = [
        (POS, 'Point of sale'),          # one active per branch; sells and syncs
        (MONITOR, 'Owner monitoring'),   # D20: reads online, never sells or syncs
    ]

    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # deliberate platform-level lookups only

    branch = models.ForeignKey('Core.Branch', on_delete=models.PROTECT, related_name='sync_devices')
    terminal = models.ForeignKey(
        'Core.POSTerminal', null=True, blank=True, on_delete=models.PROTECT, related_name='sync_devices'
    )
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=POS, db_index=True)
    install_fingerprint_hash = models.CharField(max_length=64, db_index=True)
    device_code = models.CharField(max_length=4, unique=True, help_text='Short code used inside receipt numbers')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING', db_index=True)
    token_hash = models.CharField(
        max_length=128, blank=True,
        help_text='Hash of the device sync credential; the credential itself is never stored',
    )
    app_version = models.CharField(max_length=32, blank=True)
    schema_version = models.PositiveIntegerField(default=0)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_receipt_seq = models.PositiveIntegerField(default=0)
    registered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='registered_sync_devices'
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name='revoked_sync_devices',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['branch'],
                condition=models.Q(status='ACTIVE', kind='POS'),
                name='one_active_pos_device_per_branch',
            ),
        ]

    def __str__(self):
        return f"{self.device_code} ({self.status})"


class ChangeLog(models.Model):
    """Written only by database triggers; read by the download endpoint."""

    ACTION_CHOICES = [('UPSERT', 'Upsert'), ('DELETE', 'Delete')]

    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # deliberate platform-level lookups only

    seq = models.BigAutoField(primary_key=True, help_text='Download cursor')
    entity = models.CharField(max_length=40)
    entity_id = models.BigIntegerField()
    action = models.CharField(max_length=6, choices=ACTION_CHOICES)
    changed_at = models.DateTimeField()
    txid = models.BigIntegerField(
        help_text='Writing transaction id; only rows older than the oldest open transaction are '
                  'served, so a slow commit can never be skipped'
    )

    class Meta:
        indexes = [models.Index(fields=['entity', 'entity_id'], name='sync_cl_entity_idx')]


class StockConflict(models.Model):
    """Raised when an offline sale could not be covered by server stock."""

    STATUS_CHOICES = [('OPEN', 'Open'), ('ACKNOWLEDGED', 'Acknowledged'), ('RESOLVED', 'Resolved')]

    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # deliberate platform-level lookups only

    operation = models.ForeignKey(SyncOperation, on_delete=models.PROTECT, related_name='stock_conflicts')
    product = models.ForeignKey('Inventory.Product', on_delete=models.PROTECT, related_name='+')
    location = models.ForeignKey('Inventory.Location', on_delete=models.PROTECT, related_name='+')
    quantity_before = models.IntegerField()
    quantity_requested = models.IntegerField()
    shortfall = models.IntegerField()
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='OPEN', db_index=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+'
    )
    resolution_adjustment = models.ForeignKey(
        'Inventory.StockAdjustment', null=True, blank=True, on_delete=models.PROTECT, related_name='+'
    )
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)


class DeviceActivationCode(models.Model):
    """
    A short one-time code an owner or manager creates so a new phone can join
    a branch (Phase 5). Only the code's hash is stored; it is shown once.
    """

    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # activation looks the code up before any business is known

    branch = models.ForeignKey('Core.Branch', on_delete=models.CASCADE, related_name='+')
    kind = models.CharField(max_length=10, choices=Device.KIND_CHOICES, default=Device.POS)
    replace_existing = models.BooleanField(
        default=False, help_text='Activation may replace the branch\'s current POS device',
    )
    code_hash = models.CharField(max_length=64, unique=True, help_text='HMAC-SHA256 of the code, keyed with SECRET_KEY')
    hint = models.CharField(max_length=4, blank=True, help_text='Last characters, to tell codes apart')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    device = models.ForeignKey(Device, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        indexes = [models.Index(fields=['business', 'expires_at'])]

    @property
    def is_usable(self):
        from django.utils import timezone
        return (
            self.used_at is None and self.cancelled_at is None and self.expires_at > timezone.now()
        )

    def __str__(self):
        return f"Activation code …{self.hint} ({self.kind})"

