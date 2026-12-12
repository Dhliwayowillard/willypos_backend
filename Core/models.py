import os
from Core.tenancy import TenantManager, business_fk

from django.db import models
from django.conf import settings
from django.utils import timezone

User = settings.AUTH_USER_MODEL


class BaseModel(models.Model):
    """
    Abstract base model providing audit trail and timestamp tracking.
    All business entities should inherit from this for consistency.
    """
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        help_text="Timestamp when record was created"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text="Timestamp when record was last modified"
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='%(class)s_created',
        help_text="User who created this record"
    )
    updated_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='%(class)s_updated',
        help_text="User who last modified this record"
    )

    class Meta:
        abstract = True


import uuid

class BaseSyncModel(BaseModel):
    """
    Abstract base model for entities that can be created offline and synced.
    """
    client_id = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        db_index=True,
        help_text="Client-side generated UUID for offline creation and idempotency"
    )
    device_id = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Identifier of the device that created this record"
    )
    source_device = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Where this record originated (e.g. 'web', 'mobile-pos')"
    )
    is_synced = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Whether this record has been confirmed with the central server"
    )

    class Meta:
        abstract = True


class Branch(BaseModel):
    """Operational branch used to partition users, stock locations, and POS activity."""

    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # deliberate platform-level lookups only

    name = models.CharField(max_length=120, db_index=True)
    code = models.CharField(max_length=20, db_index=True)
    address = models.TextField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(models.F('business'), models.functions.Lower('name'), name='unique_branch_name_per_business'),
            models.UniqueConstraint(models.F('business'), models.functions.Upper('code'), name='unique_branch_code_per_business'),
        ]
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.code})"


class POSTerminal(BaseModel):
    """A named POS station within a branch."""

    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # deliberate platform-level lookups only

    branch = models.ForeignKey(
        'Core.Branch',
        on_delete=models.PROTECT,
        related_name='pos_terminals'
    )
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=40, db_index=True)
    description = models.TextField(blank=True)
    assigned_user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_pos_terminals'
    )
    is_active = models.BooleanField(default=True, db_index=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['branch__name', 'name']
        constraints = [
            models.UniqueConstraint(models.F('business'), models.functions.Upper('code'), name='unique_terminal_code_per_business'),
            models.UniqueConstraint(fields=['branch', 'name'], name='unique_terminal_name_per_branch'),
        ]

    def __str__(self):
        return f"{self.branch.code} - {self.name}"


class AuditLog(models.Model):
    """Immutable application-level audit trail for entity changes."""

    CREATE = 'CREATE'
    UPDATE = 'UPDATE'
    DELETE = 'DELETE'

    ACTION_CHOICES = (
        (CREATE, 'Create'),
        (UPDATE, 'Update'),
        (DELETE, 'Delete'),
    )

    business = business_fk(null=True)
    objects = TenantManager()
    unscoped = models.Manager()  # deliberate platform-level lookups only

    action = models.CharField(max_length=10, choices=ACTION_CHOICES, db_index=True)
    model_label = models.CharField(max_length=120, db_index=True)
    object_pk = models.CharField(max_length=64, db_index=True)
    object_repr = models.CharField(max_length=255)
    changes = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_entries'
    )
    branch = models.ForeignKey(
        'Core.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_entries'
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['model_label', 'object_pk']),
            models.Index(fields=['branch', 'created_at']),
        ]

    def __str__(self):
        return f"{self.action} {self.model_label}#{self.object_pk}"


DEFAULT_COMPANY_TERMS = (
    "• This quotation is valid until the date mentioned above\n"
    "• Prices are subject to the stated terms and conditions\n"
    "• Terms of payment: Net 30 days from invoice date\n"
    "• Acceptance of quotation constitutes acceptance of our standard terms"
)


def company_logo_upload_to(instance, filename):
    # A unique name per upload avoids collisions and stale browser/PDF caches.
    extension = os.path.splitext(filename)[1].lower()
    return f'company/logo-{uuid.uuid4().hex}{extension}'


class CompanyProfile(models.Model):
    """
    A business (tenant). Shown to users as "Business" (Decision 1).

    Until Phase 2 request scoping lands, existing screens still use
    ``CompanyProfile.load()`` (the original business, pk 1).
    """

    SINGLETON_PK = 1

    ACTIVE = 'ACTIVE'
    SUSPENDED = 'SUSPENDED'
    CLOSED = 'CLOSED'
    STATUS_CHOICES = (
        (ACTIVE, 'Active'),
        (SUSPENDED, 'Suspended'),
        (CLOSED, 'Closed'),
    )

    # Tenant identity (Phase 2). ``public_id`` is the stable identifier exposed
    # in APIs and activation codes; the integer pk is never shown to clients.
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=ACTIVE, db_index=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    country = models.CharField(max_length=2, blank=True, default='', help_text='ISO 3166-1 alpha-2')
    timezone = models.CharField(max_length=64, blank=True, default='Africa/Harare')
    setup_completed_at = models.DateTimeField(null=True, blank=True)

    name = models.CharField(max_length=150, default='Willy POS')
    tagline = models.CharField(max_length=200, blank=True, default='Business Solutions')
    terms = models.TextField(blank=True, default=DEFAULT_COMPANY_TERMS)
    address = models.CharField(max_length=255, blank=True, default='')
    city = models.CharField(max_length=100, blank=True, default='')
    phone = models.CharField(max_length=40, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    logo = models.ImageField(upload_to=company_logo_upload_to, null=True, blank=True)

    # Statutory registration details. Optional: printed on quotations only
    # when the business has provided them.
    zimra_tin = models.CharField(
        'TIN number (ZIMRA)', max_length=40, blank=True, default=''
    )
    local_authority_licence = models.CharField(
        max_length=60, blank=True, default=''
    )
    praz_registration_number = models.CharField(
        'PRAZ registration number', max_length=60, blank=True, default=''
    )

    # Where customers should pay. Optional and never given a default value.
    payment_account_name = models.CharField(max_length=150, blank=True, default='')
    payment_bank = models.CharField(max_length=100, blank=True, default='')
    payment_account_number = models.CharField(max_length=50, blank=True, default='')
    payment_phone = models.CharField(max_length=40, blank=True, default='')

    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='company_profile_updates',
    )

    class Meta:
        verbose_name = 'company profile'
        verbose_name_plural = 'company profile'

    def delete(self, *args, **kwargs):
        raise models.ProtectedError('The company profile cannot be deleted.', {self})

    @classmethod
    def load(cls):
        """
        The original single business (pk 1). Transitional: callers move to the
        business of the request, device or session in Phase 2 request scoping,
        after which this is removed.
        """
        profile, created = cls.objects.get_or_create(pk=cls.SINGLETON_PK)
        if created:
            # An explicit id does not move the id sequence; move it so the
            # next business created normally does not collide with pk 1.
            from django.db import connection
            table = connection.ops.quote_name(cls._meta.db_table)
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT setval(pg_get_serial_sequence(%s, 'id'), "
                    f"GREATEST((SELECT max(id) FROM {table}), 1))",
                    [table],
                )
            # Transition: everyone already registered joins the original business now.
            from Core.memberships import sync_missing_memberships
            sync_missing_memberships()
        return profile

    def __str__(self):
        return self.name


class BusinessSettings(models.Model):
    """Operational settings of one business (D8). Created with the business."""

    business = models.OneToOneField(
        'Core.CompanyProfile', on_delete=models.CASCADE, related_name='settings'
    )
    # D14: one currency per business for now (ISO 4217).
    currency_code = models.CharField(max_length=3, default='USD')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'business settings'
        verbose_name_plural = 'business settings'

    def __str__(self):
        return f'Settings for business {self.business_id}'


class BusinessSequence(models.Model):
    """
    Per-business counters for SKUs and document numbers.

    Allocation locks one row (``allocate``), so concurrent creates in one
    business queue on that row while other businesses are unaffected.
    """

    SKU = 'sku'
    PURCHASE = 'purchase'
    QUOTATION = 'quotation'
    RETURN = 'return'

    business = models.ForeignKey('Core.CompanyProfile', on_delete=models.CASCADE, related_name='sequences')
    name = models.CharField(max_length=40)
    next_value = models.BigIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['business', 'name'], name='unique_business_sequence'),
        ]

    def __str__(self):
        return f'{self.business_id}:{self.name}={self.next_value}'

    @classmethod
    def allocate(cls, business_id, name, start=1):
        """
        Return the next value of ``name`` for the business, inside the caller's
        transaction. ``start`` (a number, or a callable returning one) seeds a
        counter the first time it is used, so existing numbering continues.
        """
        from django.db import connection, transaction
        if business_id is None:
            raise ValueError('A business is required to allocate a number.')
        if not transaction.get_connection().in_atomic_block:
            raise RuntimeError('BusinessSequence.allocate must run inside a transaction.')
        if not cls.objects.filter(business_id=business_id, name=name).exists():
            seed = start() if callable(start) else start
            cls.objects.get_or_create(business_id=business_id, name=name, defaults={'next_value': seed})
        with connection.cursor() as cursor:
            cursor.execute(
                f'UPDATE {connection.ops.quote_name(cls._meta.db_table)} SET next_value = next_value + 1 '
                'WHERE business_id = %s AND name = %s RETURNING next_value - 1',
                [business_id, name],
            )
            return cursor.fetchone()[0]


class BusinessMembership(models.Model):
    """
    A person's role in one business (Phase 2).

    ``branches`` is empty for business-wide roles (OWNER, ADMIN). Created for
    existing users in migration step 8, which needs your sign-off.
    """

    OWNER = 'OWNER'
    ROLE_CHOICES = (
        (OWNER, 'Owner'),
        ('ADMIN', 'Administrator'),
        ('MANAGER', 'Manager'),
        ('INVENTORY', 'Inventory controller'),
        ('SALES', 'Salesperson'),
        ('AUDITOR', 'Auditor'),
        ('CASHIER', 'Cashier'),
    )
    BUSINESS_WIDE_ROLES = (OWNER, 'ADMIN')

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='memberships')
    business = models.ForeignKey('Core.CompanyProfile', on_delete=models.PROTECT, related_name='memberships')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, db_index=True)
    branches = models.ManyToManyField('Core.Branch', blank=True, related_name='memberships')
    all_branches = models.BooleanField(
        default=False,
        help_text='Access to every branch of the business, including branches added later.',
    )
    employee_id = models.CharField(max_length=50, blank=True, default='')
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'business'], name='unique_membership_per_business'),
            models.UniqueConstraint(
                fields=['business', 'employee_id'],
                condition=~models.Q(employee_id=''),
                name='unique_employee_id_per_business',
            ),
            models.UniqueConstraint(
                fields=['business'],
                condition=models.Q(role='OWNER', is_active=True),
                name='one_active_owner_per_business',
            ),
        ]

    def __str__(self):
        return f'{self.user_id} {self.role} @ {self.business_id}'

    @property
    def is_business_wide(self):
        return self.role in self.BUSINESS_WIDE_ROLES or self.all_branches

    @property
    def is_owner_or_admin(self):
        """By role only: an all-branches manager is still a manager."""
        return self.role in self.BUSINESS_WIDE_ROLES


class PaymentMethod(models.Model):
    """A way a business accepts payment (Phase 3). Seeded at registration."""

    CASH = 'CASH'
    CARD = 'CARD'
    MOBILE = 'MOBILE'
    BANK = 'BANK'
    OTHER = 'OTHER'
    KIND_CHOICES = (
        (CASH, 'Cash'), (CARD, 'Card'), (MOBILE, 'Mobile money'),
        (BANK, 'Bank transfer'), (OTHER, 'Other'),
    )
    DEFAULTS = (('Cash', CASH), ('Card', CARD), ('Mobile money', MOBILE))

    business = business_fk()
    objects = TenantManager()
    unscoped = models.Manager()  # deliberate platform-level lookups only

    name = models.CharField(max_length=60)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=OTHER)
    is_active = models.BooleanField(default=True, db_index=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sort_order', 'name']
        constraints = [
            models.UniqueConstraint(
                models.F('business'), models.functions.Lower('name'),
                name='unique_payment_method_name_per_business',
            ),
        ]

    def __str__(self):
        return self.name


class SetupSession(models.Model):
    """
    A resumable business-registration wizard (Phase 3).

    The app generates ``setup_id`` (a random UUID) and keeps it, so a wizard
    interrupted by a lost connection or app restart resumes, and a retried
    "complete" call returns the same business instead of creating a second
    one. ``data`` holds wizard progress only; passwords are never stored.
    """

    PENDING = 'PENDING'
    COMPLETED = 'COMPLETED'
    STATUS_CHOICES = ((PENDING, 'Pending'), (COMPLETED, 'Completed'))

    setup_id = models.UUIDField(unique=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING, db_index=True)
    step = models.CharField(max_length=40, blank=True, default='')
    data = models.JSONField(default=dict, blank=True)
    request_hash = models.CharField(max_length=64, blank=True, default='')
    business = models.ForeignKey(
        'Core.CompanyProfile', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f'Setup {self.setup_id} ({self.status})'

    @property
    def is_expired(self):
        return self.status == self.PENDING and timezone.now() >= self.expires_at


class TrialClaim(models.Model):
    """
    One free trial per owner email (D21; go-live check "a trial is limited to
    one per verified owner"). Only a SHA-256 of the normalised email is kept.
    """

    email_hash = models.CharField(max_length=64, unique=True)
    business = models.ForeignKey('Core.CompanyProfile', on_delete=models.CASCADE, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    @staticmethod
    def hash_email(email):
        import hashlib
        return hashlib.sha256((email or '').strip().lower().encode('utf-8')).hexdigest()


class EmailVerification(models.Model):
    """
    Phase 8: the owner proves the registration email is theirs (approved
    2026-12-09). A 6-digit code is emailed; only a keyed hash of it is kept.
    The free trial starts when the code is confirmed.

    One row per user. Not business data: it belongs to the person.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                related_name='email_verification')
    email = models.EmailField()
    code_hash = models.CharField(max_length=64, blank=True)
    code_expires_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)       # wrong codes for the current code
    sends_in_window = models.PositiveSmallIntegerField(default=0)
    window_started_at = models.DateTimeField(null=True, blank=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_verified(self):
        return self.verified_at is not None

    def __str__(self):
        return f'{self.email} ({"verified" if self.is_verified else "pending"})'
