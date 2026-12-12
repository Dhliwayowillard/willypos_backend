"""D13 rehearsal: the database itself keeps businesses apart.

These tests run only in the staging rehearsal (scripts/staging/rls_rehearsal.sh,
RLS_REHEARSAL=True, an ordinary database role). They go around the application
layer on purpose: ``.unscoped`` managers and raw SQL.
"""
import unittest
from decimal import Decimal

from django.conf import settings
from django.db import connection, transaction
from django.db.utils import DatabaseError
from django.test import TestCase

from Core.models import CompanyProfile
from Core.rls import business_tables, platform_access
from Core.tenancy import NO_BUSINESS, business_context
from Core.models import PaymentMethod as Category  # a business table with few required columns

needs_rehearsal = unittest.skipUnless(getattr(settings, 'RLS_REHEARSAL', False), 'RLS rehearsal only')


@needs_rehearsal
class RowLevelSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = CompanyProfile.objects.create(name='RLS A')
        cls.b = CompanyProfile.objects.create(name='RLS B')
        with business_context(cls.a.pk):
            Category.objects.create(business=cls.a, name='Only A')
        with business_context(cls.b.pk):
            Category.objects.create(business=cls.b, name='Only B')

    def test_role_is_not_privileged(self):
        with connection.cursor() as c:
            c.execute('select rolsuper, rolbypassrls from pg_roles where rolname = current_user')
            self.assertEqual(c.fetchone(), (False, False))

    def test_every_business_table_has_the_policy(self):
        with connection.cursor() as c:
            c.execute("select relname from pg_class where relrowsecurity and relforcerowsecurity")
            forced = {r[0] for r in c.fetchall()}
        self.assertEqual(set(business_tables()) - forced, set())

    def test_unscoped_manager_still_sees_only_the_current_business(self):
        with business_context(self.a.pk):
            self.assertEqual(list(Category.unscoped.filter(name__startswith='Only').values_list('name', flat=True)),
                             ['Only A'])

    def test_raw_sql_sees_only_the_current_business(self):
        table = Category._meta.db_table
        with business_context(self.b.pk), connection.cursor() as c:
            c.execute(f'select distinct business_id from "{table}"')
            self.assertEqual([r[0] for r in c.fetchall()], [self.b.pk])

    def test_no_business_sees_nothing(self):
        with business_context(NO_BUSINESS):
            self.assertEqual(Category.unscoped.count(), 0)
            with connection.cursor() as c:
                c.execute(f'select count(*) from "{Category._meta.db_table}"')
                self.assertEqual(c.fetchone()[0], 0)

    def test_writing_into_another_business_is_refused_by_the_database(self):
        table = Category._meta.db_table
        insert = (f'insert into "{table}" (name, business_id, kind, is_active, sort_order, created_at, updated_at) '
                  "values (%s, %s, 'OTHER', true, 9, now(), now())")
        with business_context(self.a.pk):
            with connection.cursor() as c:  # control: the same statement works for the own business
                c.execute(insert, ['own row', self.a.pk])
            with self.assertRaisesRegex(DatabaseError, 'row-level security'), transaction.atomic():
                with connection.cursor() as c:
                    c.execute(insert, ['sneaky', self.b.pk])

    def test_platform_access_and_system_context_see_everything(self):
        with business_context(self.a.pk), platform_access():
            self.assertEqual(Category.unscoped.filter(name__startswith='Only').count(), 2)
        # No context (commands, migrations): everything.
        self.assertEqual(Category.unscoped.filter(name__startswith='Only').count(), 2)
