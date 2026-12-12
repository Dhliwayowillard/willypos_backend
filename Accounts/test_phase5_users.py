"""Phase 5: "a manager adds a cashier from the app".

The app sends no password: the server makes a random temporary one and shows
it once (no shared default password). A manager adds staff to their own
branch only and never an administrator; the owner and admins add anyone.
New staff belong to the business of the person who adds them.
"""
import itertools

from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from Accounts.models import User
from Core.models import Branch, BusinessMembership, CompanyProfile
from Core.tenancy import business_context

_n = itertools.count(1)


def member(business, role, branch=None, all_branches=False):
    i = next(_n)
    user = User.objects.create_user(
        username=f'u5-{i}', email=f'u5-{i}@example.com', password='Password#123',
        first_name='U', last_name=str(i), role='ADMIN' if role == 'OWNER' else role, branch=branch,
    )
    BusinessMembership.objects.update_or_create(
        user=user, business=business, defaults={'role': role, 'all_branches': all_branches or role == 'OWNER'},
    )
    return user


def api(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Token {Token.objects.get_or_create(user=user)[0].key}')
    return client


def app_body(email, role='CASHIER', branch=None):
    """What app/users.tsx sends (no password)."""
    body = {'email': email, 'username': email.split('@')[0], 'first_name': 'New', 'last_name': 'Cashier',
            'role': role}
    if branch is not None:
        body['branch'] = branch
    return body


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class ManagerAddsCashierTests(TestCase):
    def setUp(self):
        self.business = CompanyProfile.objects.create(name='Shop A')
        self.owner = member(self.business, 'OWNER')
        with business_context(self.business.pk):
            self.main = Branch.objects.create(name='Main', code='MAIN', created_by=self.owner, updated_by=self.owner)
            self.east = Branch.objects.create(name='East', code='EAST', created_by=self.owner, updated_by=self.owner)
        self.manager = member(self.business, 'MANAGER', branch=self.main)

    def test_manager_adds_a_cashier_with_a_one_time_password(self):
        response = api(self.manager).post('/api/accounts/users/', app_body('cash@example.com', branch=self.main.pk),
                                          format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        temporary = response.json()['temporary_password']
        self.assertGreaterEqual(len(temporary), 10)
        cashier = User.objects.get(email='cash@example.com')
        self.assertEqual((cashier.role, cashier.branch_id), ('CASHIER', self.main.pk))
        self.assertTrue(cashier.check_password(temporary))
        self.assertFalse(cashier.check_password('TempPass123!'))
        membership = BusinessMembership.objects.get(user=cashier)
        self.assertEqual((membership.business_id, membership.role, membership.is_active),
                         (self.business.pk, 'CASHIER', True))
        login = APIClient().post('/api/accounts/login/', {'email': 'cash@example.com', 'password': temporary},
                                 format='json')
        self.assertEqual(login.status_code, 200)

    def test_each_new_user_gets_a_different_password(self):
        a = api(self.owner).post('/api/accounts/users/', app_body('a@example.com', branch=self.main.pk), format='json')
        b = api(self.owner).post('/api/accounts/users/', app_body('b@example.com', branch=self.main.pk), format='json')
        self.assertNotEqual(a.json()['temporary_password'], b.json()['temporary_password'])

    def test_manager_without_a_branch_choice_adds_to_their_own_branch(self):
        response = api(self.manager).post('/api/accounts/users/', app_body('c@example.com'), format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(User.objects.get(email='c@example.com').branch_id, self.main.pk)

    def test_manager_limits(self):
        manager = api(self.manager)
        other_branch = manager.post('/api/accounts/users/', app_body('d@example.com', branch=self.east.pk),
                                    format='json')
        self.assertEqual(other_branch.status_code, 403)
        admin = manager.post('/api/accounts/users/', app_body('e@example.com', role='ADMIN', branch=self.main.pk),
                             format='json')
        self.assertEqual(admin.status_code, 403)
        self.assertFalse(User.objects.filter(email__in=['d@example.com', 'e@example.com']).exists())

    def test_manager_adds_cashiers_only(self):
        manager = api(self.manager)
        for i, role in enumerate(['MANAGER', 'SALES', 'INVENTORY', 'AUDITOR']):
            response = manager.post('/api/accounts/users/', app_body(f'r{i}@example.com', role=role), format='json')
            self.assertEqual(response.status_code, 403, role)
        body = app_body('norole@example.com')
        body.pop('role')
        self.assertEqual(manager.post('/api/accounts/users/', body, format='json').status_code, 201)
        self.assertEqual(User.objects.get(email='norole@example.com').role, 'CASHIER')

    def test_manager_cannot_promote_a_cashier(self):
        manager = api(self.manager)
        created = manager.post('/api/accounts/users/', app_body('c9@example.com'), format='json')
        self.assertEqual(created.status_code, 201)
        response = manager.patch(f"/api/accounts/users/{User.objects.get(email='c9@example.com').pk}/", {'role': 'MANAGER'}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(User.objects.get(email='c9@example.com').role, 'CASHIER')

    def test_owner_adds_to_any_branch(self):
        response = api(self.owner).post('/api/accounts/users/',
                                        app_body('f@example.com', role='MANAGER', branch=self.east.pk), format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])

    def test_cashier_cannot_add_users(self):
        cashier = member(self.business, 'CASHIER', branch=self.main)
        response = api(cashier).post('/api/accounts/users/', app_body('g@example.com', branch=self.main.pk),
                                     format='json')
        self.assertEqual(response.status_code, 403)

    def test_a_chosen_password_still_needs_confirmation(self):
        body = app_body('h@example.com', branch=self.main.pk)
        body['password'] = 'Chosen#Pass123'
        self.assertEqual(api(self.owner).post('/api/accounts/users/', body, format='json').status_code, 400)
        body['password_confirm'] = 'Chosen#Pass123'
        response = api(self.owner).post('/api/accounts/users/', body, format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertNotIn('temporary_password', response.json())

    def test_new_staff_belong_to_the_adders_business(self):
        other = CompanyProfile.objects.create(name='Shop B')
        other_owner = member(other, 'OWNER')
        with business_context(other.pk):
            other_main = Branch.objects.create(name='Main', code='MAIN', created_by=other_owner,
                                               updated_by=other_owner)
        response = api(other_owner).post('/api/accounts/users/', app_body('i@example.com', branch=other_main.pk),
                                         format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(BusinessMembership.objects.get(user__email='i@example.com').business_id, other.pk)
        # Another business's branch cannot be chosen.
        response = api(other_owner).post('/api/accounts/users/', app_body('j@example.com', branch=self.main.pk),
                                         format='json')
        self.assertEqual(response.status_code, 400)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class TillStaffNeedABranchTests(TestCase):
    """Phone test 2026-12-10: a cashier added with no branch could not sign in at any till."""

    def setUp(self):
        self.business = CompanyProfile.objects.create(name='Shop T')
        self.owner = member(self.business, 'OWNER')
        with business_context(self.business.pk):
            self.main = Branch.objects.create(name='Main', code='MAIN', created_by=self.owner, updated_by=self.owner)

    def test_one_branch_is_used_when_none_is_chosen(self):
        for i, role in enumerate(('CASHIER', 'SALES')):
            response = api(self.owner).post('/api/accounts/users/', app_body(f't{i}@example.com', role=role),
                                            format='json')
            self.assertEqual(response.status_code, 201, response.content[:300])
            self.assertEqual(User.objects.get(email=f't{i}@example.com').branch_id, self.main.pk)

    def test_several_branches_need_a_choice(self):
        with business_context(self.business.pk):
            Branch.objects.create(name='East', code='EAST', created_by=self.owner, updated_by=self.owner)
        response = api(self.owner).post('/api/accounts/users/', app_body('t9@example.com'), format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('branch', response.json())
        self.assertFalse(User.objects.filter(email='t9@example.com').exists())

    def test_office_roles_may_have_no_branch(self):
        response = api(self.owner).post('/api/accounts/users/', app_body('t8@example.com', role='MANAGER'),
                                        format='json')
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertIsNone(User.objects.get(email='t8@example.com').branch_id)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False)
class OwnerResetsPasswordTests(TestCase):
    """The app's Reset password button: owner/admin only, new password shown once, old one stops working."""

    def setUp(self):
        self.business = CompanyProfile.objects.create(name='Shop R')
        self.owner = member(self.business, 'OWNER')
        with business_context(self.business.pk):
            self.main = Branch.objects.create(name='Main', code='MAIN', created_by=self.owner, updated_by=self.owner)
        self.manager = member(self.business, 'MANAGER', branch=self.main)
        self.cashier = member(self.business, 'CASHIER', branch=self.main)

    def test_owner_resets_a_cashier(self):
        response = api(self.owner).post(f'/api/accounts/users/{self.cashier.pk}/admin_reset_password/', {},
                                        format='json')
        self.assertEqual(response.status_code, 200, response.content[:300])
        temporary = response.json()['temporary_password']
        self.cashier.refresh_from_db()
        self.assertTrue(self.cashier.check_password(temporary))
        self.assertFalse(self.cashier.check_password('Password#123'))

    def test_manager_cannot_reset(self):
        response = api(self.manager).post(f'/api/accounts/users/{self.cashier.pk}/admin_reset_password/', {},
                                          format='json')
        self.assertEqual(response.status_code, 403)
