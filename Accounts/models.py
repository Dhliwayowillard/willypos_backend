from django.contrib.auth.models import AbstractUser
from django.db import models
from django.core.exceptions import ValidationError

from Core.tenancy import TenantManager, business_fk


class User(AbstractUser):
    """
    Extended user model with role-based access control.
    Supports manager and sales staff roles with appropriate permissions.
    """
    ADMIN = "ADMIN"
    MANAGER = "MANAGER"
    INVENTORY = "INVENTORY"
    SALES = "SALES"
    AUDITOR = "AUDITOR"
    CASHIER = "CASHIER"

    ROLE_CHOICES = (
        (ADMIN, "Administrator - Full Platform Access"),
        (MANAGER, "Manager - Full System Access"),
        (INVENTORY, "Inventory Controller - Stock & Procurement Rights"),
        (SALES, "Salesperson - POS & Transaction Rights"),
        (AUDITOR, "Auditor - Read-only Audit Access"),
        (CASHIER, "Cashier - POS & Checkout Only"),
    )

    # Scopes beyond the operational ones, kept explicit per role (MANAGER has no
    # '*' wildcard, so every scope must be listed):
    #   purchases          procurement documents and their unit costs
    #   sales_reports      business-wide sales reports and summaries
    #   financial_reports  profit data: cost prices, margins, profit & loss
    # Cashiers are deliberately absent from all three.
    ROLE_PERMISSION_MATRIX = {
        ADMIN: {
            '*': 'write',
        },
        MANAGER: {
            'users': 'write',
            'branches': 'write',
            'pos': 'write',
            'inventory': 'write',
            'stock_adjustments': 'write',
            'sales': 'write',
            'invoice_approval': 'write',
            'audit': 'read',
            'company': 'write',
            'purchases': 'write',
            'sales_reports': 'read',
            'financial_reports': 'read',
        },
        INVENTORY: {
            'company': 'read',
            'branches': 'read',
            'pos': 'read',
            'inventory': 'write',
            'stock_adjustments': 'write',
            'sales': 'read',
            'audit': 'read',
            'purchases': 'write',
            'sales_reports': 'read',
        },
        SALES: {
            'company': 'read',
            'branches': 'read',
            'pos': 'read',
            'inventory': 'read',
            'stock_adjustments': 'read',
            'sales': 'write',
            'audit': 'read',
            'purchases': 'read',
            'sales_reports': 'read',
        },
        AUDITOR: {
            'company': 'read',
            'branches': 'read',
            'pos': 'read',
            'inventory': 'read',
            'stock_adjustments': 'read',
            'sales': 'read',
            'audit': 'read',
            'purchases': 'read',
            'sales_reports': 'read',
            'financial_reports': 'read',
        },
        CASHIER: {
            'company': 'read',
            'branches': 'read',
            'pos': 'read',
            'inventory': 'read',
            'sales': 'write',
        },
    }

    def can_view_cost_data(self) -> bool:
        """Cost prices and profit margins: financial readers and stock managers only."""
        return (
            self.has_permission_for('financial_reports', 'read')
            or self.has_permission_for('inventory', 'write')
        )

    email = models.EmailField(
        unique=True,
        db_index=True,
        help_text="Email address (used for login)"
    )
    is_platform_admin = models.BooleanField(
        default=False,
        help_text="WillyPOS platform operator (D3). Never combined with a business membership.",
    )
    phone = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        help_text="Contact phone number"
    )
    role = models.CharField(
        max_length=20,
        choices=ROLE_CHOICES,
        default=SALES,
        db_index=True,
        help_text="User role determining system permissions"
    )
    employee_id = models.CharField(
        max_length=50,
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        help_text="Employee identification number"
    )
    branch = models.ForeignKey(
        'Core.Branch',
        on_delete=models.SET_NULL,
        related_name='users',
        null=True,
        blank=True,
        help_text="Operational branch this user belongs to"
    )
    profile_image = models.ImageField(
        upload_to='profiles/',
        null=True,
        blank=True,
        help_text="Optional profile image"
    )

    class Meta:
        verbose_name = 'User'
        verbose_name_plural = 'Users'
        indexes = [
            models.Index(fields=['email']),
            models.Index(fields=['role']),
            models.Index(fields=['is_active']),
        ]

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['username', 'first_name', 'last_name']

    @property
    def is_manager(self) -> bool:
        """Check if user has manager privileges."""
        return self.role in {self.ADMIN, self.MANAGER}

    @property
    def is_admin(self) -> bool:
        return self.role == self.ADMIN

    @property
    def permission_matrix(self) -> dict:
        return self.ROLE_PERMISSION_MATRIX.get(self.role, {})

    def has_permission_for(self, scope: str, action: str = 'read') -> bool:
        if self.is_superuser:
            return True

        access = self.permission_matrix.get(scope, self.permission_matrix.get('*'))
        if access == 'write':
            return True
        if access == 'read' and action == 'read':
            return True
        return False

    @property
    def full_name(self) -> str:
        """Return user's full name."""
        return f"{self.first_name} {self.last_name}".strip()

    def clean(self):
        """Validate user constraints."""
        super().clean()
        if not self.first_name or not self.last_name:
            raise ValidationError(
                "First name and last name are required"
            )

    def __str__(self):
        return f"{self.full_name} ({self.email})"


class UserSecurity(models.Model):
    """
    Per-user security preferences and state.

    * Session timeout: enforced server-side by ``ActivityTokenAuthentication``.
      ``session_timeout_minutes`` of ``None`` means the timeout is switched off.
    * Two-factor authentication: TOTP (RFC 6238). Secrets are stored encrypted;
      recovery codes are stored only as hashes.
    """
    MIN_TIMEOUT_MINUTES = 5
    MAX_TIMEOUT_MINUTES = 1440
    DEFAULT_TIMEOUT_MINUTES = 30

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='security',
    )
    session_timeout_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    last_activity_at = models.DateTimeField(null=True, blank=True)

    two_factor_enabled = models.BooleanField(default=False)
    # Encrypted secret of the active authenticator.
    totp_secret = models.TextField(blank=True, default='')
    # Encrypted secret generated during enrolment, awaiting confirmation.
    pending_totp_secret = models.TextField(blank=True, default='')
    # Last accepted TOTP time-step, to reject replayed codes.
    last_totp_step = models.BigIntegerField(default=0)
    # Hashes of unused one-time recovery codes.
    recovery_code_hashes = models.JSONField(default=list, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'user security settings'
        verbose_name_plural = 'user security settings'

    @property
    def session_timeout_enabled(self) -> bool:
        return self.session_timeout_minutes is not None

    def __str__(self):
        return f"Security settings for user {self.user_id}"


class DeviceSession(models.Model):
    """
    A sign-in on one device (D4/D5): bound to the user, the device and the
    business. Several may exist per user; each can be ended on its own.
    Only a SHA-256 hash of the session key is stored.
    """
    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # authentication finds the session before any business is known

    KEY_PREFIX = 'wds_'

    key_hash = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='device_sessions')
    device = models.ForeignKey('Sync.Device', on_delete=models.CASCADE, related_name='sessions')
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    revoke_reason = models.CharField(max_length=40, blank=True)

    class Meta:
        indexes = [models.Index(fields=['user', 'revoked_at']), models.Index(fields=['device', 'revoked_at'])]

    def __str__(self):
        return f"Session {self.pk} of user {self.user_id} on device {self.device_id}"


class SignInRequest(models.Model):
    """
    A staff member's sign-in on a new phone that waits for their current phone
    to allow it (phone testing, 10 Dec). The new phone holds the request key
    (only its hash is stored) and asks every few seconds; the current phone
    sees the request on its session check and allows or refuses it. With no
    answer the request expires and the owner or an admin can end the old
    sign-in from People -> Devices.
    """
    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # the new phone is not signed in yet

    PENDING, APPROVED, DENIED, USED = 'PENDING', 'APPROVED', 'DENIED', 'USED'
    STATUSES = [(PENDING, 'Pending'), (APPROVED, 'Approved'), (DENIED, 'Denied'), (USED, 'Used')]

    key_hash = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sign_in_requests')
    device = models.ForeignKey('Sync.Device', on_delete=models.CASCADE, related_name='sign_in_requests')
    status = models.CharField(max_length=10, choices=STATUSES, default=PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_on = models.ForeignKey('Sync.Device', null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')

    class Meta:
        indexes = [models.Index(fields=['user', 'status'])]

    def __str__(self):
        return f"Sign-in request {self.pk} of user {self.user_id} on device {self.device_id} ({self.status})"
