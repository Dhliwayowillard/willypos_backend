from rest_framework import viewsets, permissions, status
from Core.tenancy import current_business_id
from Core.models import CompanyProfile
from django.db.models import Q
from rest_framework.decorators import action
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import PermissionDenied
from rest_framework.throttling import ScopedRateThrottle
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
import secrets

from django.db import connection, transaction
from django.utils import timezone
from Core.access import branch_scoped_queryset
from Core.permissions import ScopePermission
from .device_sessions import revoke_sessions
from .models import DeviceSession, User, UserSecurity
from .security import (
    encrypt_secret,
    generate_recovery_codes,
    generate_totp_secret,
    hash_recovery_code,
    provisioning_uri,
    verify_second_factor,
    verify_totp,
    decrypt_secret,
)
from .serializers import (
    UserSerializer,
    ProfileSerializer,
    RegistrationSerializer,
    ChangePasswordSerializer,
    AdminResetPasswordSerializer,
    SecuritySettingsSerializer,
    OtpCodeSerializer,
    PasswordConfirmSerializer,
    DisableTwoFactorSerializer,
)

User = get_user_model()

# Unambiguous characters for temporary passwords read out or copied by hand.
_TEMP_PASSWORD_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789'
TEMP_PASSWORD_LENGTH = 14

# Fields only a system administrator may change on another account, and that
# nobody may change on their own account through user management.
PRIVILEGED_USER_FIELDS = ('role', 'is_active', 'branch')

# Serialises concurrent first-run registrations (PostgreSQL advisory lock key).
_BOOTSTRAP_LOCK_KEY = 0x57494C4C59  # "WILLY"


def superuser_exists() -> bool:
    return User.objects.filter(is_superuser=True).exists()


def bootstrap_open() -> bool:
    """
    First-run registration is open only on an install with no accounts at all.

    Keying this on "no superuser" let anyone create a superuser on a live
    install whose owner is an ADMIN without the superuser flag.
    """
    return not User.objects.exists()


def generate_temporary_password() -> str:
    """A random one-time password with at least one digit, upper and lower case letter."""
    while True:
        candidate = ''.join(secrets.choice(_TEMP_PASSWORD_ALPHABET) for _ in range(TEMP_PASSWORD_LENGTH))
        if (
            any(c.isdigit() for c in candidate)
            and any(c.isupper() for c in candidate)
            and any(c.islower() for c in candidate)
        ):
            return candidate


def is_system_admin(user) -> bool:
    return bool(getattr(user, 'is_superuser', False)) or getattr(user, 'role', None) == User.ADMIN


def _is_privileged_account(user) -> bool:
    return bool(user.is_superuser) or user.role == User.ADMIN


class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all()
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated, ScopePermission]
    permission_scope = 'users'

    def get_permissions(self):
        """
        Allow unauthenticated registration only on an install with no accounts.
        """
        if self.action == 'create':
            if bootstrap_open():
                return [permissions.AllowAny()]
            return [permissions.IsAuthenticated()]
        return [permission() for permission in self.permission_classes]

    def get_queryset(self):
        user = self.request.user
        # Only people with a membership of the caller's business (request scoping).
        business_id = current_business_id()
        if business_id is None:
            return User.objects.none()
        members = Q(memberships__business_id=business_id)
        if CompanyProfile.objects.count() == 1:
            # Transition (single business): accounts not yet given a membership
            # still belong to the only business. Never with several businesses.
            members |= Q(memberships__isnull=True, is_platform_admin=False)
        queryset = User.objects.select_related('branch').filter(members).distinct()
        if user.is_authenticated and user.is_manager:
            return queryset
        if user.is_authenticated and user.branch_id:
            return branch_scoped_queryset(queryset, user)
        if user.is_authenticated:
            return queryset.filter(id=user.id)
        return queryset.none()

    def get_serializer_class(self):
        if self.action == 'create':
            return RegistrationSerializer
        return self.serializer_class

    def create(self, request, *args, **kwargs):
        # Who may add users is checked before the details, so a refusal is a clear 403.
        if request.user.is_authenticated and not bootstrap_open():
            self._check_can_add_users(request.user)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self._temporary_password = None
        self.perform_create(serializer)
        data = dict(serializer.data)
        if self._temporary_password:
            # Shown once to the person adding the user, who hands it over.
            data['temporary_password'] = self._temporary_password
        return Response(data, status=status.HTTP_201_CREATED, headers=self.get_success_headers(serializer.data))

    @staticmethod
    def _check_can_add_users(actor):
        if is_system_admin(actor):
            return
        if not actor.has_permission_for('users', 'write'):
            raise PermissionDenied('You do not have permission to add users.')
        if actor.branch_id is None:
            raise PermissionDenied('Your account has no branch, so you cannot add users.')

    def perform_create(self, serializer):
        request_user = self.request.user
        if not request_user.is_authenticated:
            # Bootstrap flow: the first account on an empty install becomes the
            # system administrator. The lock and re-check stop two concurrent
            # first-run requests from both succeeding.
            with transaction.atomic():
                if connection.vendor == 'postgresql':
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [_BOOTSTRAP_LOCK_KEY])
                if not bootstrap_open():
                    raise PermissionDenied(
                        'Public registration is disabled. Please contact the system administrator.'
                    )
                if not serializer.validated_data.get('password'):
                    from rest_framework.exceptions import ValidationError as DRFValidationError
                    raise DRFValidationError({'password': 'Choose a password for the first account.'})
                user = serializer.save(
                    role=User.ADMIN,
                    is_staff=True,
                    is_superuser=True,
                )
                Token.objects.create(user=user)
            return

        # After bootstrap: the owner or an administrator adds anyone; a manager
        # (users write access) adds non-administrators to their own branch only.
        self._check_can_add_users(request_user)
        extra = {}
        if not is_system_admin(request_user):
            # Rule (user, 2026-12-09): managers add cashiers to their own branch;
            # the owner and administrators add any user.
            role = serializer.validated_data.get('role')
            if role is None:
                extra['role'] = User.CASHIER  # the model default is SALES
            elif role != User.CASHIER:
                raise PermissionDenied('A manager can add cashiers only. Ask the owner or an administrator.')
            branch = serializer.validated_data.get('branch')
            if branch is None:
                extra['branch'] = request_user.branch
            elif branch.pk != request_user.branch_id:
                raise PermissionDenied('A manager can add staff to their own branch only.')
        # Phone test 2026-12-10: a till user without a branch is refused at every
        # till, so a cashier or sales user always gets one. One branch: that one.
        role = extra.get('role', serializer.validated_data.get('role') or User.SALES)
        branch = extra.get('branch', serializer.validated_data.get('branch'))
        if role in (User.CASHIER, User.SALES) and branch is None:
            from Core.models import Branch
            branches = list(Branch.objects.filter(is_active=True)[:2])
            if len(branches) != 1:
                from rest_framework.exceptions import ValidationError as DRFValidationError
                raise DRFValidationError({'branch': 'Choose the branch this person works at.'})
            extra['branch'] = branches[0]
        if not serializer.validated_data.get('password'):
            # No shared default password: a random one, shown once.
            self._temporary_password = generate_temporary_password()
            extra['password'] = self._temporary_password

        user = serializer.save(**extra)
        Token.objects.create(user=user)

    def perform_update(self, serializer):
        self._guard_user_change(serializer.instance, serializer.validated_data)
        serializer.save()

    def perform_destroy(self, instance):
        self._guard_user_change(instance, {}, deleting=True)
        instance.delete()

    def _guard_user_change(self, target, changes, deleting=False):
        """
        Stop privilege escalation through user management.

        * Only a system administrator may grant the ADMIN role, or change or
          delete an administrator or superuser account (otherwise a manager
          could reset an admin's password and sign in as them).
        * Nobody changes their own role, active flag or branch, or deletes
          themselves, through this endpoint.
        """
        actor = self.request.user
        actor_is_admin = is_system_admin(actor)

        if target.pk == actor.pk:
            if deleting:
                raise PermissionDenied('You cannot delete your own account.')
            for field in PRIVILEGED_USER_FIELDS:
                if field in changes and changes[field] != getattr(target, field):
                    raise PermissionDenied(f'You cannot change your own {field.replace("_", " ")}.')
            if changes.get('role') == User.ADMIN and not actor_is_admin:
                raise PermissionDenied('Only the system administrator can grant the administrator role.')
            return

        if actor_is_admin:
            return

        if _is_privileged_account(target):
            raise PermissionDenied('Only the system administrator can change administrator accounts.')
        if changes.get('role') == User.ADMIN:
            raise PermissionDenied('Only the system administrator can grant the administrator role.')
        if 'role' in changes and changes['role'] != target.role and changes['role'] != User.CASHIER:
            raise PermissionDenied('A manager can give the cashier role only. Ask the owner or an administrator.')

    @action(detail=True, methods=['post'])
    def admin_reset_password(self, request, pk=None):
        target_user = self.get_object()

        if not is_system_admin(request.user):
            raise PermissionDenied('Only the system administrator can reset user passwords.')

        serializer = AdminResetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # A fresh random password per reset, shown once to the administrator.
        temporary_password = generate_temporary_password()
        target_user.set_password(temporary_password)
        target_user.save(update_fields=['password'])

        # Revoke existing sessions so the reset takes immediate effect.
        Token.objects.filter(user=target_user).delete()
        revoke_sessions(DeviceSession.unscoped.filter(user=target_user), by=request.user, reason='password_reset')

        return Response(
            {
                'message': 'Password reset approved and applied.',
                'user_id': target_user.id,
                'temporary_password': temporary_password,
            },
            status=status.HTTP_200_OK,
        )


class RegistrationStatusView(APIView):
    """
    Public endpoint used by frontend to determine if bootstrap registration is available.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        from django.db import DatabaseError
        try:
            has_users = User.objects.exists()
            has_superuser = superuser_exists()
        except DatabaseError:
            # Fail closed: an unreadable database never advertises signup.
            return Response(
                {'allow_public_signup': False, 'has_users': False, 'has_superuser': False},
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                'allow_public_signup': not has_users,
                'has_users': has_users,
                'has_superuser': has_superuser,
            },
            status=status.HTTP_200_OK,
        )



def check_login_credentials(request):
    """
    Email, password, active account and (if enabled) the second factor.
    Returns ``(user, None)`` or ``(None, error_response)``. Shared by the
    classic login and the device sign-in, so both apply the same rules.
    """
    email = request.data.get('email')
    password = request.data.get('password')
    otp = request.data.get('otp')

    if not email or not password:
        return None, Response(
            {'error': 'Email and password are required.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    # Try to find user by email
    try:
        user = User.objects.select_related('branch').get(email=email)
    except User.DoesNotExist:
        return None, Response(
            {'error': 'Invalid credentials.'},
            status=status.HTTP_401_UNAUTHORIZED
        )

    # Directly check password (more reliable with custom user model)
    if not check_password(password, user.password):
        return None, Response(
            {'error': 'Invalid credentials.'},
            status=status.HTTP_401_UNAUTHORIZED
        )

    # Check if user is active
    if not user.is_active:
        return None, Response(
            {'error': 'User account is disabled.'},
            status=status.HTTP_401_UNAUTHORIZED
        )

    # Second factor (only reached once the password is correct).
    security = UserSecurity.objects.filter(user=user, two_factor_enabled=True).first()
    if security:
        if not otp:
            return None, Response(
                {'error': 'Enter the 6-digit code from your authenticator app.', 'code': 'two_factor_required'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        with transaction.atomic():
            # Lock the row so one code cannot be accepted by two concurrent logins.
            locked = UserSecurity.objects.select_for_update().get(pk=security.pk)
            valid = verify_second_factor(locked, str(otp))
        if not valid:
            return None, Response(
                {'error': 'Invalid or expired authentication code.', 'code': 'two_factor_invalid'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
    return user, None


class LoginView(APIView):
    """
    Custom login view that accepts email instead of username
    """
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'

    def post(self, request):
        user, refusal = check_login_credentials(request)
        if refusal is not None:
            return refusal

        # Enforce one active session per user by rotating the token on each login.
        Token.objects.filter(user=user).delete()
        token = Token.objects.create(user=user)
        _reset_session_activity(user)

        return Response({
            'token': token.key,
            'user': UserSerializer(user).data
        })


class LogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        if isinstance(request.auth, DeviceSession):
            # Device-bound session: end this one only. Other phones, and the
            # phone's unsynced data, are untouched (D5).
            revoke_sessions(DeviceSession.unscoped.filter(pk=request.auth.pk), by=request.user, reason='logout')
            return Response({"message": "Successfully logged out."}, status=status.HTTP_200_OK)

        # Delete the token to logout
        if hasattr(request.user, 'auth_token') and request.user.auth_token:
            request.user.auth_token.delete()
        
        # Also delete all tokens for this user (for multiple devices)
        Token.objects.filter(user=request.user).delete()
        
        return Response(
            {"message": "Successfully logged out."},
            status=status.HTTP_200_OK
        )


class UserProfileView(APIView):
    """
    Get and update current user profile
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        serializer = UserSerializer(request.user)
        return Response(serializer.data)

    def patch(self, request):
        # ProfileSerializer: personal details only; role, branch, active flag
        # and password cannot be changed by the user on their own profile.
        serializer = ProfileSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


class ChangePasswordView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        old_password = serializer.validated_data['old_password']
        new_password = serializer.validated_data['new_password']

        if not check_password(old_password, request.user.password):
            return Response({'error': 'Current password is incorrect.'}, status=status.HTTP_400_BAD_REQUEST)

        request.user.set_password(new_password)
        request.user.save(update_fields=['password'])
        # A new password ends the user's sessions on other devices (this one stays).
        others = DeviceSession.unscoped.filter(user=request.user)
        if isinstance(request.auth, DeviceSession):
            others = others.exclude(pk=request.auth.pk)
        revoke_sessions(others, by=request.user, reason='password_changed')

        Token.objects.filter(user=request.user).delete()
        token = Token.objects.create(user=request.user)
        _reset_session_activity(request.user)

        return Response(
            {
                'message': 'Password updated successfully.',
                'token': token.key,
            },
            status=status.HTTP_200_OK,
        )


def _reset_session_activity(user):
    """A freshly issued token starts a new idle period."""
    UserSecurity.objects.filter(user=user).update(last_activity_at=timezone.now())


def _get_security(user) -> UserSecurity:
    security, _ = UserSecurity.objects.get_or_create(user=user)
    return security


class SecuritySettingsView(APIView):
    """Read and update the caller's security preferences."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(SecuritySettingsSerializer(_get_security(request.user)).data)

    def patch(self, request):
        security = _get_security(request.user)
        serializer = SecuritySettingsSerializer(security, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class _PasswordProtectedView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def _bad_password():
        return Response({'error': 'Current password is incorrect.'}, status=status.HTTP_400_BAD_REQUEST)


class TwoFactorSetupView(_PasswordProtectedView):
    """Start enrolment: generate a pending secret and return it for the authenticator app."""

    def post(self, request):
        serializer = PasswordConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not request.user.check_password(serializer.validated_data['password']):
            return self._bad_password()

        security = _get_security(request.user)
        if security.two_factor_enabled:
            return Response(
                {'error': 'Two-factor authentication is already enabled.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        secret = generate_totp_secret()
        security.pending_totp_secret = encrypt_secret(secret)
        security.save(update_fields=['pending_totp_secret'])
        return Response(
            {
                'secret': secret,
                'otpauth_uri': provisioning_uri(secret, request.user.email),
            }
        )


class TwoFactorEnableView(_PasswordProtectedView):
    """Finish enrolment by proving the authenticator app produces valid codes."""

    def post(self, request):
        serializer = OtpCodeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            security = UserSecurity.objects.select_for_update().get_or_create(user=request.user)[0]
            if security.two_factor_enabled:
                return Response(
                    {'error': 'Two-factor authentication is already enabled.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not security.pending_totp_secret:
                return Response(
                    {'error': 'Start setup first.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            step = verify_totp(
                decrypt_secret(security.pending_totp_secret),
                serializer.validated_data['code'],
            )
            if step is None:
                return Response(
                    {'error': 'Invalid or expired authentication code.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            recovery_codes = generate_recovery_codes()
            security.totp_secret = security.pending_totp_secret
            security.pending_totp_secret = ''
            security.two_factor_enabled = True
            security.last_totp_step = step
            security.recovery_code_hashes = [hash_recovery_code(code) for code in recovery_codes]
            security.save()

        data = SecuritySettingsSerializer(security).data
        # Shown exactly once; only hashes are kept.
        data['recovery_codes'] = recovery_codes
        return Response(data)


class TwoFactorDisableView(_PasswordProtectedView):
    """Turning 2FA off needs both the password and a current authenticator or recovery code."""

    def post(self, request):
        serializer = DisableTwoFactorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not request.user.check_password(serializer.validated_data['password']):
            return self._bad_password()

        with transaction.atomic():
            security = UserSecurity.objects.select_for_update().get_or_create(user=request.user)[0]
            if not security.two_factor_enabled:
                return Response(
                    {'error': 'Two-factor authentication is not enabled.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not verify_second_factor(security, serializer.validated_data['code']):
                return Response(
                    {'error': 'Invalid or expired authentication code.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            security.two_factor_enabled = False
            security.totp_secret = ''
            security.pending_totp_secret = ''
            security.last_totp_step = 0
            security.recovery_code_hashes = []
            security.save()

        return Response(SecuritySettingsSerializer(security).data)
