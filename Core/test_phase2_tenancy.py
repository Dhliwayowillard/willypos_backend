"""Phase 2 expand stage: business ownership of every tenant row.

ResolveBusinessTests      business filled from parents; cross-business refused
SoleBusinessFallbackTests single-business fallback, and its absence with two
BulkCreateTests           bulk-created line items inherit their parent's business
BusinessSequenceTests     per-business counters
ChangeLogBusinessTests    the sync trigger records the row's business
MembershipConstraintTests one active owner; employee ids unique per business
MembershipSyncTests       memberships mirror User.role / User.branch (single business)
OwnerCommandTests         create_business_owner / create_platform_admin (D1, D3)
PerBusinessUniquenessTests step 6: per-business names, codes, SKUs, barcodes, emails, numbers
CategorySerializerScopeTests duplicate-name check is scoped to the business
CoverageTests             every tenant model has the column and a parent map
"""
from decimal import Decimal

from django.apps import apps
from django.db import IntegrityError, transaction
from django.test import TestCase

from Accounts.models import User
from Core.models import Branch, BusinessMembership, BusinessSequence, CompanyProfile
from Core.tenancy import TENANT_PARENTS, BusinessNotDetermined, CrossBusinessReference, inherit_business
from Inventory.models import Category, Location, Product
from Sales.models import Customer, Quotation, QuotationItem, Sale, SaleItem
from Sync.models import ChangeLog


VALID = __import__('datetime').date(2030, 1, 1)


def make_admin(tag):
    return User.objects.create_user(
        username=f'p2-{tag}', email=f'p2-{tag}@example.com', password='Password#123',
        first_name='T', last_name='U', role=User.ADMIN,
    )


def audit(user):
    return {'created_by': user, 'updated_by': user}


class TwoBusinessFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_admin('owner')
        cls.biz_a = CompanyProfile.objects.create(name='Business A')
        cls.biz_b = CompanyProfile.objects.create(name='Business B')
        cls.branch_a = Branch.objects.create(name='A main', code='AM', business=cls.biz_a, **audit(cls.user))
        cls.branch_b = Branch.objects.create(name='B main', code='BM', business=cls.biz_b, **audit(cls.user))
        cls.cat_a = Category.objects.create(name='Cat A', business=cls.biz_a, **audit(cls.user))
        cls.cat_b = Category.objects.create(name='Cat B', business=cls.biz_b, **audit(cls.user))
        cls.product_a = Product.objects.create(
            name='Prod A', category=cls.cat_a, cost_price=Decimal('1'), selling_price=Decimal('2'),
            **audit(cls.user),
        )
        cls.product_b = Product.objects.create(
            name='Prod B', category=cls.cat_b, cost_price=Decimal('1'), selling_price=Decimal('2'),
            **audit(cls.user),
        )

    def sale(self, branch, **extra):
        return Sale.objects.create(
            reference=f'P2-{Sale.objects.count() + 1}', branch=branch, sold_by=self.user,
            amount_received=Decimal('2'), **audit(self.user), **extra,
        )


class ResolveBusinessTests(TwoBusinessFixture):
    def test_child_inherits_parent_business(self):
        self.assertEqual(self.product_a.business_id, self.biz_a.pk)
        location = Location.objects.create(name='Shelf', branch=self.branch_b, **audit(self.user))
        self.assertEqual(location.business_id, self.biz_b.pk)

    def test_sale_item_takes_sale_business(self):
        sale = self.sale(self.branch_a)
        item = SaleItem.objects.create(sale=sale, product=self.product_a, quantity=1, unit_price=Decimal('2'))
        self.assertEqual(sale.business_id, self.biz_a.pk)
        self.assertEqual(item.business_id, self.biz_a.pk)

    def test_product_from_other_business_refused_on_sale_item(self):
        sale = self.sale(self.branch_a)
        with self.assertRaises(CrossBusinessReference):
            SaleItem.objects.create(sale=sale, product=self.product_b, quantity=1, unit_price=Decimal('2'))

    def test_explicit_business_conflicting_with_parent_refused(self):
        with self.assertRaises(CrossBusinessReference):
            Location.objects.create(name='Bad', branch=self.branch_a, business=self.biz_b, **audit(self.user))

    def test_product_in_other_business_category_refused(self):
        with self.assertRaises(CrossBusinessReference):
            Product.objects.create(
                name='Mixed', category=self.cat_b, business=self.biz_a,
                cost_price=Decimal('1'), selling_price=Decimal('2'), **audit(self.user),
            )

    def test_moving_row_to_other_business_parent_refused(self):
        location = Location.objects.create(name='Shelf', branch=self.branch_a, **audit(self.user))
        location.branch = self.branch_b
        with self.assertRaises(CrossBusinessReference):
            location.save()


class SoleBusinessFallbackTests(TestCase):
    def test_single_business_fills_root_rows(self):
        user = make_admin('solo')
        only = CompanyProfile.objects.create(name='Only')
        customer = Customer.objects.create(name='C', email='c@example.com', phone='1', address='a', **audit(user))
        self.assertEqual(customer.business_id, only.pk)

    def test_two_businesses_refuse_a_root_row_without_business(self):
        user = make_admin('duo')
        CompanyProfile.objects.create(name='One')
        CompanyProfile.objects.create(name='Two')
        with self.assertRaises(BusinessNotDetermined):
            Customer.objects.create(name='C', email='c2@example.com', phone='1', address='a', **audit(user))

    def test_no_business_yet_creates_the_original_business(self):
        user = make_admin('none')
        category = Category.objects.create(name='First', **audit(user))
        self.assertEqual(category.business_id, CompanyProfile.SINGLETON_PK)
        self.assertEqual(CompanyProfile.objects.count(), 1)

    def test_audit_log_may_stay_without_business(self):
        from Core.models import AuditLog
        CompanyProfile.objects.create(name='One')
        CompanyProfile.objects.create(name='Two')
        log = AuditLog.objects.create(action='CREATE', model_label='x', object_pk='1', object_repr='x')
        self.assertIsNone(log.business_id)


class BulkCreateTests(TwoBusinessFixture):
    def test_inherit_business_sets_bulk_rows(self):
        customer = Customer.objects.create(
            name='Q', email='q@example.com', phone='1', address='a', business=self.biz_b, **audit(self.user)
        )
        quotation = Quotation.objects.create(customer=customer, branch=self.branch_b, valid_until=VALID, **audit(self.user))
        QuotationItem.objects.bulk_create(inherit_business(quotation, [
            QuotationItem(quotation=quotation, product=self.product_b, quantity=1, unit_price=Decimal('2')),
        ]))
        self.assertEqual(
            set(QuotationItem.objects.filter(quotation=quotation).values_list('business_id', flat=True)),
            {self.biz_b.pk},
        )


class BusinessSequenceTests(TwoBusinessFixture):
    def test_counters_are_per_business_and_sequential(self):
        with transaction.atomic():
            a = [BusinessSequence.allocate(self.biz_a.pk, 'sku') for _ in range(3)]
            b = [BusinessSequence.allocate(self.biz_b.pk, 'sku') for _ in range(2)]
        self.assertEqual(a, [1, 2, 3])
        self.assertEqual(b, [1, 2])

    def test_counter_continues_from_seed_past_9999(self):
        BusinessSequence.objects.filter(business=self.biz_a, name='sku').update(next_value=9999)
        with transaction.atomic():
            values = [BusinessSequence.allocate(self.biz_a.pk, 'sku') for _ in range(2)]
        self.assertEqual(values, [9999, 10000])


class ChangeLogBusinessTests(TwoBusinessFixture):
    def test_trigger_records_row_business(self):
        Product.objects.filter(pk=self.product_b.pk).update(name='Prod B renamed')
        row = ChangeLog.objects.filter(entity='product', entity_id=self.product_b.pk).order_by('-seq').first()
        self.assertIsNotNone(row)
        self.assertEqual(row.business_id, self.biz_b.pk)

    def test_delete_records_row_business(self):
        category = Category.objects.create(name='Doomed', business=self.biz_a, **audit(self.user))
        pk = category.pk
        category.delete()
        row = ChangeLog.objects.filter(entity='category', entity_id=pk, action='DELETE').first()
        self.assertEqual(row.business_id, self.biz_a.pk)


class MembershipConstraintTests(TwoBusinessFixture):
    def test_one_active_owner_per_business(self):
        other = make_admin('second-owner')
        BusinessMembership.objects.create(user=self.user, business=self.biz_a, role='OWNER')
        with self.assertRaises(IntegrityError), transaction.atomic():
            BusinessMembership.objects.create(user=other, business=self.biz_a, role='OWNER')
        # A different business may have its own owner.
        BusinessMembership.objects.create(user=other, business=self.biz_b, role='OWNER')

    def test_employee_id_unique_per_business_only(self):
        other = make_admin('emp')
        BusinessMembership.objects.create(user=self.user, business=self.biz_a, role='CASHIER', employee_id='E1')
        BusinessMembership.objects.create(user=other, business=self.biz_b, role='CASHIER', employee_id='E1')
        with self.assertRaises(IntegrityError), transaction.atomic():
            BusinessMembership.objects.create(user=other, business=self.biz_a, role='CASHIER', employee_id='E1')


class CoverageTests(TestCase):
    """A new business-data model must be added to TENANT_PARENTS deliberately."""

    NOT_TENANT = {
        'Core.CompanyProfile', 'Core.BusinessSettings', 'Core.BusinessSequence', 'Core.BusinessMembership',
        # Platform-level (Phase 3): a wizard before its business exists; trial bookkeeping.
        'Core.SetupSession', 'Core.TrialClaim',
        'Accounts.User', 'Accounts.UserSecurity',
        # Per person, reached only through request.user (Phase 8 owner email confirmation).
        'Core.EmailVerification',
        # Inherited ownership (section 1 of the plan): always reached through a parent.
        'Licensing.LicenseRenewalAudit', 'Sales.InvoiceStatusHistory', 'Notifications.NotificationLog',
        # Removed in Phase 7 (D9).
        'Licensing.MachineRegistration',
        # Written by a database trigger.
        'Sync.ChangeLog',
    }
    APPS = ('Core', 'Accounts', 'Inventory', 'Sales', 'Expenses', 'Notifications', 'Licensing', 'Sync')

    def test_every_model_is_classified(self):
        for model in apps.get_models():
            label = model._meta.label
            if model._meta.app_label not in self.APPS or label in self.NOT_TENANT:
                continue
            with self.subTest(model=label):
                self.assertIn(label, TENANT_PARENTS)
                self.assertIn('business', {f.name for f in model._meta.fields})

    def test_parent_paths_exist(self):
        for label, parents in TENANT_PARENTS.items():
            model = apps.get_model(label)
            for attr in parents:
                with self.subTest(model=label, parent=attr):
                    field = model._meta.get_field(attr)
                    self.assertTrue(field.is_relation)
                    self.assertIn('business', {f.name for f in field.related_model._meta.fields})


class MembershipSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.business = CompanyProfile.objects.create(name='Only')
        cls.admin = make_admin('sync-admin')
        cls.branch = Branch.objects.create(name='Main', code='MN', **audit(cls.admin))

    def test_cashier_gets_branch_membership(self):
        cashier = User.objects.create_user(
            username='p2-cashier', email='p2-cashier@example.com', password='Password#123',
            role=User.CASHIER, branch=self.branch,
        )
        m = BusinessMembership.objects.get(user=cashier)
        self.assertEqual((m.business_id, m.role, m.all_branches), (self.business.pk, 'CASHIER', False))
        self.assertEqual(list(m.branches.all()), [self.branch])

    def test_manager_gets_all_branches_and_role_changes_follow(self):
        user = User.objects.create_user(
            username='p2-mgr', email='p2-mgr@example.com', password='Password#123', role=User.MANAGER,
        )
        self.assertTrue(BusinessMembership.objects.get(user=user).all_branches)
        user.role = User.SALES
        user.branch = self.branch
        user.save()
        m = BusinessMembership.objects.get(user=user)
        self.assertEqual((m.role, m.all_branches), ('SALES', False))
        self.assertEqual(list(m.branches.all()), [self.branch])

    def test_auditor_is_not_widened(self):
        user = User.objects.create_user(
            username='p2-aud', email='p2-aud@example.com', password='Password#123', role=User.AUDITOR,
        )
        m = BusinessMembership.objects.get(user=user)
        self.assertFalse(m.all_branches)
        self.assertEqual(m.branches.count(), 0)

    def test_platform_admin_has_no_membership(self):
        user = User.objects.create_user(
            username='p2-plat', email='p2-plat@example.com', password='Password#123', is_platform_admin=True,
        )
        self.assertFalse(BusinessMembership.objects.filter(user=user).exists())

    def test_nothing_guessed_with_two_businesses(self):
        CompanyProfile.objects.create(name='Second')
        user = User.objects.create_user(
            username='p2-two', email='p2-two@example.com', password='Password#123', role=User.CASHIER,
        )
        self.assertFalse(BusinessMembership.objects.filter(user=user).exists())


class OwnerCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.business = CompanyProfile.objects.create(name='Only')

    def call(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command(*args, stdout=out)
        return out.getvalue()

    def test_owner_account_created_without_password(self):
        out = self.call('create_business_owner', '--business', str(self.business.pk),
                        '--email', 'Owner@Example.com', '--first-name', 'Willy', '--last-name', 'Willy')
        user = User.objects.get(email='owner@example.com')
        self.assertFalse(user.has_usable_password())
        self.assertFalse(user.is_superuser)
        self.assertFalse(user.is_platform_admin)
        m = BusinessMembership.objects.get(user=user)
        self.assertEqual((m.role, m.all_branches, m.business_id), ('OWNER', True, self.business.pk))
        self.assertIn('changepassword owner@example.com', out)

    def test_owner_membership_survives_user_save(self):
        self.call('create_business_owner', '--business', str(self.business.pk),
                  '--email', 'o2@example.com', '--first-name', 'A', '--last-name', 'B')
        user = User.objects.get(email='o2@example.com')
        user.first_name = 'Changed'
        user.save()
        self.assertEqual(BusinessMembership.objects.get(user=user).role, 'OWNER')

    def test_existing_email_refused(self):
        from django.core.management.base import CommandError
        make_admin('taken')
        with self.assertRaises(CommandError):
            self.call('create_business_owner', '--business', str(self.business.pk),
                      '--email', 'p2-taken@example.com', '--first-name', 'A', '--last-name', 'B')

    def test_second_owner_refused(self):
        from django.core.management.base import CommandError
        self.call('create_business_owner', '--business', str(self.business.pk),
                  '--email', 'first@example.com', '--first-name', 'A', '--last-name', 'B')
        with self.assertRaises(CommandError):
            self.call('create_business_owner', '--business', str(self.business.pk),
                      '--email', 'second@example.com', '--first-name', 'A', '--last-name', 'B')

    def test_platform_admin_created_without_membership(self):
        self.call('create_platform_admin', '--email', 'admin@example.com', '--first-name', 'W', '--last-name', 'W')
        user = User.objects.get(email='admin@example.com')
        self.assertTrue(user.is_platform_admin and user.is_superuser)
        self.assertFalse(user.has_usable_password())
        self.assertFalse(BusinessMembership.objects.filter(user=user).exists())


class PerBusinessUniquenessTests(TwoBusinessFixture):
    """Step 6: the same names, codes, SKUs, barcodes and emails may exist once per business."""

    def test_same_category_name_in_two_businesses(self):
        Category.objects.create(name='Drinks', business=self.biz_a, **audit(self.user))
        Category.objects.create(name='Drinks', business=self.biz_b, **audit(self.user))

    def test_category_name_unique_case_insensitive_within_business(self):
        Category.objects.create(name='Drinks', business=self.biz_a, **audit(self.user))
        with self.assertRaises(IntegrityError), transaction.atomic():
            Category.objects.create(name='DRINKS', business=self.biz_a, **audit(self.user))

    def test_branch_code_per_business(self):
        Branch.objects.create(name='Second', code='am', business=self.biz_b, **audit(self.user))
        with self.assertRaises(IntegrityError), transaction.atomic():
            Branch.objects.create(name='Third', code='am', business=self.biz_a, **audit(self.user))

    def test_skus_counted_per_business(self):
        cat_a = Category.objects.create(name='Groceries', business=self.biz_a, **audit(self.user))
        cat_b = Category.objects.create(name='Groceries', business=self.biz_b, **audit(self.user))
        a = Product.objects.create(name='Rice', category=cat_a, cost_price=Decimal('1'),
                                   selling_price=Decimal('2'), **audit(self.user))
        b = Product.objects.create(name='Rice', category=cat_b, cost_price=Decimal('1'),
                                   selling_price=Decimal('2'), **audit(self.user))
        # Each business's counter continues from its own highest SKU (the fixture made one product each).
        self.assertEqual(a.sku, 'GRO-0001')
        self.assertEqual(b.sku, 'GRO-0001')

    def test_sku_continues_past_9999(self):
        BusinessSequence.objects.filter(business=self.biz_a, name='sku').update(next_value=9999)
        cat = Category.objects.create(name='Groceries', business=self.biz_a, **audit(self.user))
        first = Product.objects.create(name='P1', category=cat, cost_price=Decimal('1'),
                                       selling_price=Decimal('2'), **audit(self.user))
        second = Product.objects.create(name='P2', category=cat, cost_price=Decimal('1'),
                                        selling_price=Decimal('2'), **audit(self.user))
        self.assertEqual((first.sku, second.sku), ('GRO-9999', 'GRO-10000'))
        self.assertEqual(second.sku_sequence, 10000)

    def test_same_barcode_in_two_businesses(self):
        Product.objects.filter(pk=self.product_a.pk).update(barcode='600100')
        Product.objects.filter(pk=self.product_b.pk).update(barcode='600100')
        with self.assertRaises(IntegrityError), transaction.atomic():
            Product.objects.create(name='Clash', category=self.cat_a, barcode='600100',
                                   cost_price=Decimal('1'), selling_price=Decimal('2'), **audit(self.user))

    def test_customer_email_per_business_case_insensitive(self):
        Customer.objects.create(name='C', email='same@example.com', phone='1', address='a',
                                business=self.biz_a, **audit(self.user))
        Customer.objects.create(name='C', email='same@example.com', phone='1', address='a',
                                business=self.biz_b, **audit(self.user))
        with self.assertRaises(IntegrityError), transaction.atomic():
            Customer.objects.create(name='C', email='SAME@example.com', phone='1', address='a',
                                    business=self.biz_a, **audit(self.user))

    def test_purchase_references_per_business(self):
        from Inventory.utils import generate_purchase_reference
        ref_a = generate_purchase_reference(self.biz_a.pk)
        ref_b = generate_purchase_reference(self.biz_b.pk)
        self.assertEqual(ref_a, ref_b)
        self.assertTrue(ref_a.endswith('-001'))
        self.assertTrue(generate_purchase_reference(self.biz_a.pk).endswith('-002'))

    def test_quotation_numbers_per_business(self):
        cust_a = Customer.objects.create(name='C', email='qa@example.com', phone='1', address='a',
                                         business=self.biz_a, **audit(self.user))
        cust_b = Customer.objects.create(name='C', email='qb@example.com', phone='1', address='a',
                                         business=self.biz_b, **audit(self.user))
        qa = Quotation.objects.create(customer=cust_a, branch=self.branch_a, valid_until=VALID, **audit(self.user))
        qb = Quotation.objects.create(customer=cust_b, branch=self.branch_b, valid_until=VALID, **audit(self.user))
        self.assertTrue(qa.reference.endswith('-0001'))
        self.assertTrue(qb.reference.endswith('-0001'))


class CategorySerializerScopeTests(TwoBusinessFixture):
    def test_name_taken_in_other_business_is_accepted(self):
        from Inventory.serializers import CategorySerializer
        existing = Category.objects.create(name='Shared', business=self.biz_b, **audit(self.user))
        mine = Category.objects.create(name='Mine', business=self.biz_a, **audit(self.user))
        serializer = CategorySerializer(mine, data={'name': 'shared'}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotEqual(existing.business_id, mine.business_id)

    def test_name_taken_in_same_business_is_refused(self):
        from Inventory.serializers import CategorySerializer
        Category.objects.create(name='Shared', business=self.biz_a, **audit(self.user))
        mine = Category.objects.create(name='Mine', business=self.biz_a, **audit(self.user))
        serializer = CategorySerializer(mine, data={'name': 'SHARED'}, partial=True)
        self.assertFalse(serializer.is_valid())


class SkuStartsAtZeroTests(TwoBusinessFixture):
    """Each business has its own SKU numbering, starting at 0000 (confirmed 9 December 2026)."""

    def test_each_new_business_starts_at_0000(self):
        # The fixture created the first product of each business.
        self.assertEqual(self.product_a.sku, 'CAT-0000')
        self.assertEqual(self.product_b.sku, 'CAT-0000')
        biz_c = CompanyProfile.objects.create(name='Business C')
        cat_c = Category.objects.create(name='Hardware', business=biz_c, **audit(self.user))
        first = Product.objects.create(name='Nails', category=cat_c, cost_price=Decimal('1'),
                                       selling_price=Decimal('2'), **audit(self.user))
        second = Product.objects.create(name='Screws', category=cat_c, cost_price=Decimal('1'),
                                        selling_price=Decimal('2'), **audit(self.user))
        self.assertEqual((first.sku, second.sku), ('HAR-0000', 'HAR-0001'))

    def test_other_business_activity_does_not_move_the_counter(self):
        for n in range(3):
            Product.objects.create(name=f'A{n}', category=self.cat_a, cost_price=Decimal('1'),
                                   selling_price=Decimal('2'), **audit(self.user))
        nxt = Product.objects.create(name='B next', category=self.cat_b, cost_price=Decimal('1'),
                                     selling_price=Decimal('2'), **audit(self.user))
        self.assertEqual(nxt.sku, 'CAT-0001')


class AssignOwnerCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.business = CompanyProfile.objects.create(name='Only')
        cls.user = User.objects.create_user(
            username='legacy', email='legacy@example.com', password='Password#123',
            role=User.ADMIN, is_superuser=True, is_staff=True,
        )

    def call(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command(*args, stdout=out)
        return out.getvalue()

    def test_existing_account_becomes_owner_and_keeps_password(self):
        self.call('assign_business_owner', '--business', str(self.business.pk), '--email', 'LEGACY@example.com',
                  '--first-name', 'Willy', '--last-name', 'Willy')
        self.user.refresh_from_db()
        m = BusinessMembership.objects.get(user=self.user, business=self.business)
        self.assertEqual((m.role, m.all_branches), ('OWNER', True))
        self.assertTrue(self.user.check_password('Password#123'))
        self.assertTrue(self.user.is_superuser)  # kept until the platform account is verified (D3)
        self.assertEqual((self.user.first_name, self.user.last_name), ('Willy', 'Willy'))

    def test_remove_superuser_needs_a_platform_admin(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.call('assign_business_owner', '--business', str(self.business.pk),
                      '--email', 'legacy@example.com', '--remove-superuser')
        User.objects.create_user(username='plat', email='plat@example.com', password='Password#123',
                                 is_platform_admin=True, is_superuser=True)
        self.call('assign_business_owner', '--business', str(self.business.pk),
                  '--email', 'legacy@example.com', '--remove-superuser')
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_superuser or self.user.is_staff)
        self.assertEqual(BusinessMembership.objects.get(user=self.user).role, 'OWNER')

    def test_platform_admin_cannot_be_owner(self):
        from django.core.management.base import CommandError
        User.objects.create_user(username='plat2', email='plat2@example.com', password='Password#123',
                                 is_platform_admin=True)
        with self.assertRaises(CommandError):
            self.call('assign_business_owner', '--business', str(self.business.pk), '--email', 'plat2@example.com')

    def test_owner_survives_later_role_sync(self):
        self.call('assign_business_owner', '--business', str(self.business.pk), '--email', 'legacy@example.com')
        self.user.refresh_from_db()
        self.user.phone = '0700'
        self.user.save()
        self.assertEqual(BusinessMembership.objects.get(user=self.user).role, 'OWNER')
