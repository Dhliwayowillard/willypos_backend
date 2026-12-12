"""Phase 0 security hotfixes (multi-tenant plan, Release A).

One test class per fix. Each test was written to fail against the code as it
stood before the fix, and passes after it:

1. Role self-promotion      RoleSelfPromotionTests
2. Fixed reset password     AdminResetPasswordTests
3. Basic auth               BasicAuthDisabledTests
4. Backup endpoint          BackupPlatformOnlyTests
5. v1 sync                  SyncV1DisabledTests
6. Signup takeover          SignupTakeoverTests
7. Audit                    AuditRedactionTests, AuditActorTests
8. 2FA key                  TwoFactorKeyTests
"""

import base64
import itertools
import tempfile

from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from Accounts.models import User, UserSecurity
from Core.models import AuditLog

_counter = itertools.count(1)
PASSWORD = 'Password#123'


def make_user(role, **extra):
    n = next(_counter)
    return User.objects.create_user(
        username=f'p0-{role.lower()}-{n}',
        email=f'p0-{role.lower()}-{n}@example.com',
        password=PASSWORD,
        first_name='Test',
        last_name='User',
        role=role,
        **extra,
    )


def token_client(user):
    """A client that authenticates the way the app does, through a real token."""
    client = APIClient()
    token, _ = Token.objects.get_or_create(user=user)
    client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
    return client


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class RoleSelfPromotionTests(TestCase):
    def setUp(self):
        self.admin = make_user(User.ADMIN)
        self.manager = make_user(User.MANAGER)
        self.cashier = make_user(User.CASHIER)

    def test_profile_patch_cannot_change_role(self):
        response = token_client(self.cashier).patch(
            '/api/accounts/profile/', {'role': User.ADMIN}, format='json'
        )
        self.assertIn(response.status_code, (200, 400))
        self.cashier.refresh_from_db()
        self.assertEqual(self.cashier.role, User.CASHIER)

    def test_profile_patch_cannot_change_active_flag_branch_or_password(self):
        token_client(self.cashier).patch(
            '/api/accounts/profile/',
            {'is_active': False, 'password': 'NewPassword#999'},
            format='json',
        )
        self.cashier.refresh_from_db()
        self.assertTrue(self.cashier.is_active)
        self.assertTrue(self.cashier.check_password(PASSWORD))

    def test_profile_patch_still_updates_personal_details(self):
        response = token_client(self.cashier).patch(
            '/api/accounts/profile/', {'first_name': 'Renamed', 'phone': '0771234567'}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.cashier.refresh_from_db()
        self.assertEqual(self.cashier.first_name, 'Renamed')
        self.assertEqual(self.cashier.phone, '0771234567')

    def test_manager_cannot_promote_self_to_admin(self):
        response = token_client(self.manager).patch(
            f'/api/accounts/users/{self.manager.id}/', {'role': User.ADMIN}, format='json'
        )
        self.assertEqual(response.status_code, 403)
        self.manager.refresh_from_db()
        self.assertEqual(self.manager.role, User.MANAGER)

    def test_manager_cannot_grant_admin_to_someone_else(self):
        response = token_client(self.manager).patch(
            f'/api/accounts/users/{self.cashier.id}/', {'role': User.ADMIN}, format='json'
        )
        self.assertEqual(response.status_code, 403)
        self.cashier.refresh_from_db()
        self.assertEqual(self.cashier.role, User.CASHIER)

    def test_manager_cannot_take_over_an_admin_account(self):
        response = token_client(self.manager).patch(
            f'/api/accounts/users/{self.admin.id}/', {'password': 'Hijacked#123'}, format='json'
        )
        self.assertEqual(response.status_code, 403)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(PASSWORD))

    def test_manager_cannot_delete_an_admin_account(self):
        response = token_client(self.manager).delete(f'/api/accounts/users/{self.admin.id}/')
        self.assertEqual(response.status_code, 403)
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())

    def test_manager_can_still_manage_ordinary_staff(self):
        # Owner's rule (2026-12-09): managers handle cashiers only. They may still
        # edit a cashier's details, but not give any role other than Cashier.
        response = token_client(self.manager).patch(
            f'/api/accounts/users/{self.cashier.id}/', {'first_name': 'Renamed'}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.cashier.refresh_from_db()
        self.assertEqual(self.cashier.first_name, 'Renamed')
        refused = token_client(self.manager).patch(
            f'/api/accounts/users/{self.cashier.id}/', {'role': User.SALES}, format='json'
        )
        self.assertEqual(refused.status_code, 403)

    def test_admin_can_grant_admin(self):
        response = token_client(self.admin).patch(
            f'/api/accounts/users/{self.manager.id}/', {'role': User.ADMIN}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.manager.refresh_from_db()
        self.assertEqual(self.manager.role, User.ADMIN)

    def test_admin_cannot_change_own_role_or_deactivate_self(self):
        client = token_client(self.admin)
        response = client.patch(
            f'/api/accounts/users/{self.admin.id}/', {'role': User.CASHIER}, format='json'
        )
        self.assertEqual(response.status_code, 403)
        response = client.patch(
            f'/api/accounts/users/{self.admin.id}/', {'is_active': False}, format='json'
        )
        self.assertEqual(response.status_code, 403)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, User.ADMIN)
        self.assertTrue(self.admin.is_active)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class AdminResetPasswordTests(TestCase):
    def setUp(self):
        self.admin = make_user(User.ADMIN)
        self.target = make_user(User.CASHIER)

    def _reset(self):
        response = token_client(self.admin).post(
            f'/api/accounts/users/{self.target.id}/admin_reset_password/', {}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        return response.data['temporary_password']

    def test_reset_password_is_not_a_fixed_value(self):
        first = self._reset()
        second = self._reset()
        self.assertNotEqual(first, 'Willypos#2026')
        self.assertNotEqual(first, second)
        self.assertGreaterEqual(len(first), 12)

    def test_reset_password_works_for_login(self):
        temporary = self._reset()
        response = APIClient().post(
            '/api/accounts/login/', {'email': self.target.email, 'password': temporary}, format='json'
        )
        self.assertEqual(response.status_code, 200)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class BasicAuthDisabledTests(TestCase):
    def test_http_basic_credentials_are_rejected(self):
        user = make_user(User.MANAGER)
        basic = base64.b64encode(f'{user.email}:{PASSWORD}'.encode()).decode()
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Basic {basic}')
        response = client.get('/api/accounts/profile/')
        self.assertEqual(response.status_code, 401)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class BackupPlatformOnlyTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        override = override_settings(BASE_DIR=self._tmp.name)
        override.enable()
        self.addCleanup(override.disable)

    def test_business_manager_and_admin_cannot_use_backups(self):
        for role in (User.MANAGER, User.ADMIN):
            with self.subTest(role=role):
                client = token_client(make_user(role))
                self.assertEqual(client.get('/api/core/backups/status/').status_code, 403)
                self.assertEqual(client.post('/api/core/backups/backup_now/').status_code, 403)
                self.assertEqual(
                    client.post('/api/core/backups/restore_backup/', {}, format='multipart').status_code,
                    403,
                )

    def test_platform_superuser_can_read_backup_status(self):
        superuser = User.objects.create_superuser(
            username='platform', email='platform@example.com', password=PASSWORD,
            first_name='Platform', last_name='Operator',
        )
        response = token_client(superuser).get('/api/core/backups/status/')
        self.assertEqual(response.status_code, 200)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class SyncV1DisabledTests(TestCase):
    V1_ROUTES = [
        ('post', '/api/sync/push/'),
        ('get', '/api/sync/pull/'),
        ('get', '/api/sync/status/'),
        ('get', '/api/sync/changes/'),
        ('post', '/api/sync/sales/'),
        ('post', '/api/sync/payments/'),
        ('post', '/api/sync/stock-movements/'),
    ]

    def test_v1_sync_routes_are_not_served(self):
        client = token_client(make_user(User.MANAGER))
        for method, path in self.V1_ROUTES:
            with self.subTest(path=path):
                response = getattr(client, method)(path, {}, format='json') if method == 'post' \
                    else client.get(path)
                self.assertEqual(response.status_code, 404)

    def test_v2_sync_is_still_mounted(self):
        response = APIClient().get('/api/sync/v2/status/')
        self.assertNotEqual(response.status_code, 404)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class SignupTakeoverTests(TestCase):
    PAYLOAD = {
        'username': 'intruder',
        'email': 'intruder@example.com',
        'first_name': 'In',
        'last_name': 'Truder',
        'password': 'SecurePass123!',
        'password_confirm': 'SecurePass123!',
    }

    def test_no_public_signup_once_any_account_exists(self):
        # A live install whose owner is an ADMIN but not a Django superuser.
        make_user(User.ADMIN)
        client = APIClient()

        status_response = client.get('/api/accounts/registration-status/')
        self.assertFalse(status_response.data['allow_public_signup'])

        response = client.post('/api/accounts/users/', self.PAYLOAD, format='json')
        self.assertIn(response.status_code, (401, 403))
        self.assertFalse(User.objects.filter(email='intruder@example.com').exists())
        self.assertFalse(User.objects.filter(is_superuser=True).exists())

    def test_bootstrap_still_works_on_an_empty_install(self):
        response = APIClient().post('/api/accounts/users/', self.PAYLOAD, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertTrue(User.objects.get(email='intruder@example.com').is_superuser)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class AuditRedactionTests(TestCase):
    SECRET_FIELDS = ('password', 'totp_secret', 'pending_totp_secret', 'recovery_code_hashes')

    def _all_logged_values(self, model_label):
        values = []
        for log in AuditLog.objects.filter(model_label=model_label):
            for field, change in (log.changes or {}).items():
                values.append((field, change.get('from'), change.get('to')))
        return values

    def test_password_hashes_never_reach_the_audit_log(self):
        user = make_user(User.CASHIER)
        user.set_password('Another#Password1')
        user.save()
        for field, old, new in self._all_logged_values('Accounts.User'):
            if field == 'password':
                for value in (old, new):
                    self.assertFalse(
                        isinstance(value, str) and value.startswith(('pbkdf2_', 'argon2', 'bcrypt')),
                        f'password hash recorded in audit log: {value!r}',
                    )
        # The change itself is still visible, without its value.
        self.assertTrue(any(f == 'password' for f, _, _ in self._all_logged_values('Accounts.User')))

    def test_two_factor_secrets_never_reach_the_audit_log(self):
        user = make_user(User.MANAGER)
        security = UserSecurity.objects.create(user=user)
        security.pending_totp_secret = 'gAAAAABencrypted-pending'
        security.save()
        security.totp_secret = 'gAAAAABencrypted-active'
        security.recovery_code_hashes = ['abc123hash']
        security.save()
        for field, old, new in self._all_logged_values('Accounts.UserSecurity'):
            if field in self.SECRET_FIELDS:
                self.assertNotIn(old, ('gAAAAABencrypted-pending', 'gAAAAABencrypted-active', ['abc123hash']))
                self.assertNotIn(new, ('gAAAAABencrypted-pending', 'gAAAAABencrypted-active', ['abc123hash']))

    def test_scrub_removes_secrets_from_existing_entries(self):
        from Core.audit import scrub_audit_changes

        log = AuditLog.objects.create(
            action=AuditLog.UPDATE,
            model_label='Accounts.User',
            object_pk='1',
            object_repr='x',
            changes={
                'password': {'from': 'pbkdf2_sha256$old', 'to': 'pbkdf2_sha256$new'},
                'first_name': {'from': 'A', 'to': 'B'},
            },
        )
        scrub_audit_changes(AuditLog.objects.all())
        log.refresh_from_db()
        self.assertNotIn('pbkdf2', str(log.changes['password']))
        self.assertEqual(log.changes['first_name'], {'from': 'A', 'to': 'B'})


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class AuditActorTests(TestCase):
    def test_token_authenticated_changes_record_the_actor(self):
        cashier = make_user(User.CASHIER)
        AuditLog.objects.all().delete()
        response = token_client(cashier).patch(
            '/api/accounts/profile/', {'first_name': 'Audited'}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        log = AuditLog.objects.filter(model_label='Accounts.User', object_pk=str(cashier.pk)).latest('created_at')
        self.assertEqual(log.actor_id, cashier.pk)


class TwoFactorKeyTests(TestCase):
    KEY = 'dedicated-two-factor-key-for-tests-0123456789'

    def test_secrets_survive_a_secret_key_rotation(self):
        from Accounts import security

        with override_settings(SECRET_KEY='old-django-secret', TWO_FACTOR_ENCRYPTION_KEY=self.KEY):
            token = security.encrypt_secret('JBSWY3DPEHPK3PXP')
            code_hash = security.hash_recovery_code('abcde-fghjk')
        with override_settings(SECRET_KEY='new-django-secret', TWO_FACTOR_ENCRYPTION_KEY=self.KEY):
            self.assertEqual(security.decrypt_secret(token), 'JBSWY3DPEHPK3PXP')
            self.assertEqual(security.consume_recovery_code([code_hash], 'abcde-fghjk'), [])

    def test_legacy_secrets_still_work_after_the_key_is_introduced(self):
        from Accounts import security

        with override_settings(SECRET_KEY='django-secret', TWO_FACTOR_ENCRYPTION_KEY=''):
            legacy_token = security.encrypt_secret('JBSWY3DPEHPK3PXP')
            legacy_hash = security.hash_recovery_code('abcde-fghjk')
        with override_settings(SECRET_KEY='django-secret', TWO_FACTOR_ENCRYPTION_KEY=self.KEY):
            self.assertEqual(security.decrypt_secret(legacy_token), 'JBSWY3DPEHPK3PXP')
            self.assertEqual(security.consume_recovery_code([legacy_hash], 'abcde-fghjk'), [])

    def test_new_secrets_are_not_derived_from_secret_key(self):
        from Accounts import security

        with override_settings(SECRET_KEY='django-secret', TWO_FACTOR_ENCRYPTION_KEY=self.KEY):
            token = security.encrypt_secret('JBSWY3DPEHPK3PXP')
        with override_settings(SECRET_KEY='django-secret', TWO_FACTOR_ENCRYPTION_KEY=''):
            # Without the dedicated key, the SECRET_KEY-derived key cannot read it.
            self.assertEqual(security.decrypt_secret(token), '')
