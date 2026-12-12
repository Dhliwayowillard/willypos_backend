"""Product naming standardisation and duplicate prevention."""
import threading
from decimal import Decimal

from django.db import IntegrityError, connection
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from Accounts.models import User
from Inventory import naming
from Inventory.models import Category, Product


def make_user(role=User.ADMIN, username='admin'):
    return User.objects.create_user(
        username=username, email=f'{username}@example.com', password='secret123',
        first_name='T', last_name='U', role=role,
    )


def make_product(user, category, name, *, is_active=True, barcode=None, price='2.00'):
    return Product.objects.create(
        name=name, category=category, cost_price=Decimal('1.00'), selling_price=Decimal(price),
        reorder_level=1, barcode=barcode, is_active=is_active, created_by=user, updated_by=user,
    )


class NamingServiceTests(TestCase):
    """Pure normalisation / comparison rules (Tests I-L)."""

    def key(self, name):
        return naming.build_name_key(name)

    def test_case_differences_share_a_key(self):
        for a, b in [('Plate', 'plate'), ('Plate', 'PLATE'), ('Cooking Oil', 'cooking oil')]:
            self.assertEqual(self.key(a), self.key(b))

    def test_plural_and_singular_share_a_key(self):
        pairs = [
            ('Plate', 'Plates'), ('Tomato', 'Tomatoes'), ('Box', 'Boxes'),
            ('Exercise Book', 'Exercise Books'), ('Cup', 'Cups'), ('Candy', 'Candies'),
            ('Cookie', 'Cookies'), ('Knife', 'Knives'),
        ]
        for singular, plural in pairs:
            self.assertEqual(self.key(singular), self.key(plural), f'{singular} / {plural}')

    def test_internal_spaces_and_punctuation_are_ignored(self):
        self.assertEqual(self.key('Cooking  Oil'), self.key('Cooking Oil'))
        self.assertEqual(self.key('Coca-Cola 500ml'), self.key('Coca Cola 500 ml'))

    def test_size_variations_stay_distinct(self):
        pairs = [
            ('Sugar 500g', 'Sugar 1kg'), ('Cooking Oil 2L', 'Cooking Oil 5L'),
            ('Coca-Cola 500ml', 'Coca-Cola 1L'), ('Exercise Book 96 Pages', 'Exercise Book 200 Pages'),
        ]
        for a, b in pairs:
            self.assertNotEqual(self.key(a), self.key(b), f'{a} / {b}')

    def test_equal_sizes_written_differently_match(self):
        self.assertEqual(self.key('Sugar 1kg'), self.key('Sugar 1 KG'))
        self.assertEqual(self.key('Juice 1.50L'), self.key('Juice 1.5 litres'))

    def test_format_rules(self):
        self.assertEqual(naming.validate_format(' Plate').code, naming.EDGE_SPACES)
        self.assertEqual(naming.validate_format('Plate ').code, naming.EDGE_SPACES)
        self.assertEqual(naming.validate_format('   ').code, naming.EMPTY)
        self.assertEqual(naming.validate_format('').code, naming.EMPTY)
        self.assertEqual(naming.validate_format(None).code, naming.EMPTY)
        self.assertEqual(naming.validate_format('A').code, naming.TOO_SHORT)
        self.assertEqual(naming.validate_format('x' * 256).code, naming.TOO_LONG)
        self.assertEqual(naming.validate_format('---').code, naming.INVALID_CHARACTERS)
        ok = naming.validate_format('Cooking   Oil')
        self.assertEqual(ok.code, naming.OK)
        self.assertEqual(ok.name, 'Cooking Oil')


class ProductModelGuardTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.category = Category.objects.create(name='Kitchen', created_by=self.user, updated_by=self.user)

    def test_duplicates_rejected_before_a_sku_is_consumed(self):
        make_product(self.user, self.category, 'Plate')
        last_sequence = Product.objects.latest('sku_sequence').sku_sequence
        for duplicate in ['Plate', 'plate', 'PLATE', 'Plates']:
            with self.assertRaises(naming.DuplicateProductError, msg=duplicate):
                make_product(self.user, self.category, duplicate)
        self.assertEqual(Product.objects.count(), 1)
        # The next legitimate product receives the very next SKU: nothing was burned.
        nxt = make_product(self.user, self.category, 'Cup')
        self.assertEqual(nxt.sku_sequence, last_sequence + 1)

    def test_internal_spaces_are_normalised_and_saved(self):
        product = make_product(self.user, self.category, 'Cooking   Oil')
        product.refresh_from_db()
        self.assertEqual(product.name, 'Cooking Oil')
        with self.assertRaises(naming.DuplicateProductError):
            make_product(self.user, self.category, 'cooking  oil')

    def test_edge_spaces_rejected(self):
        for bad in [' Plate', 'Plate ', '   ']:
            with self.assertRaises(naming.DuplicateProductError):
                make_product(self.user, self.category, bad)
        self.assertEqual(Product.objects.count(), 0)

    def test_variations_allowed(self):
        for name in ['Sugar 500g', 'Sugar 1kg', 'Cooking Oil 2L', 'Cooking Oil 5L']:
            make_product(self.user, self.category, name)
        self.assertEqual(Product.objects.count(), 4)

    def test_editing_a_product_does_not_conflict_with_itself(self):
        product = make_product(self.user, self.category, 'Plate')
        product.selling_price = Decimal('3.00')
        product.save()
        product.name = 'Plate'
        product.save()
        product.name = 'PLATES'            # re-casing / pluralising its own name is fine
        product.save()
        self.assertEqual(Product.objects.count(), 1)

    def test_rename_to_another_products_name_rejected(self):
        make_product(self.user, self.category, 'Plate')
        cup = make_product(self.user, self.category, 'Cup')
        cup.name = 'plates'
        with self.assertRaises(naming.DuplicateProductError):
            cup.save()

    def test_inactive_duplicate_allowed_and_activation_blocked(self):
        make_product(self.user, self.category, 'Plate')
        old = make_product(self.user, self.category, 'plate', is_active=False)
        old.is_active = True
        with self.assertRaises(naming.DuplicateProductError):
            old.save()

    def test_database_constraint_blocks_bypass(self):
        make_product(self.user, self.category, 'Plate')
        with self.assertRaises(IntegrityError):
            Product.objects.bulk_create([Product(
                name='Plate', name_key=naming.build_name_key('Plate'), category=self.category,
                cost_price=Decimal('1'), selling_price=Decimal('2'), sku='ZZZ-9999', sku_sequence=9999,
                created_by=self.user, updated_by=self.user,
            )])


class ProductNameApiTests(TestCase):
    def setUp(self):
        self.admin = make_user()
        self.cashier = make_user(User.CASHIER, 'cashier')
        self.category = Category.objects.create(name='Kitchen', created_by=self.admin, updated_by=self.admin)
        self.plate = make_product(self.admin, self.category, 'Plate')
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def payload(self, name, **extra):
        data = {'name': name, 'category_id': self.category.id, 'cost_price': '1.00', 'selling_price': '2.00'}
        data.update(extra)
        return data

    def create(self, name, **extra):
        return self.client.post(reverse('product-list'), self.payload(name, **extra), format='json')

    # -- create -----------------------------------------------------------
    def test_create_rejects_case_and_plural_duplicates(self):
        for name in ['plate', 'PLATE', 'Plates']:
            response = self.create(name)
            self.assertEqual(response.status_code, 400, name)
            self.assertIn('name', response.json())
        self.assertEqual(Product.objects.count(), 1)

    def test_create_rejects_leading_and_trailing_spaces_without_trimming(self):
        for name in [' Cup', 'Cup ', '   ']:
            response = self.create(name)
            self.assertEqual(response.status_code, 400, repr(name))
        self.assertFalse(Product.objects.filter(name__icontains='cup').exists())

    def test_create_normalises_internal_spaces(self):
        response = self.create('Cooking   Oil')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['name'], 'Cooking Oil')

    def test_create_allows_size_variations(self):
        self.assertEqual(self.create('Sugar 500g').status_code, 201)
        self.assertEqual(self.create('Sugar 1kg').status_code, 201)

    def test_rejected_duplicate_does_not_consume_sku(self):
        before = Product.objects.latest('sku_sequence').sku_sequence
        self.assertEqual(self.create('plates').status_code, 400)
        created = self.create('Cup')
        self.assertEqual(created.status_code, 201)
        self.assertEqual(Product.objects.get(pk=created.json()['id']).sku_sequence, before + 1)

    # -- edit -------------------------------------------------------------
    def test_edit_without_changing_name_succeeds(self):
        url = reverse('product-detail', args=[self.plate.id])
        response = self.client.patch(url, {'selling_price': '2.50'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.put(url, self.payload('Plate', selling_price='2.75'), format='json')
        self.assertEqual(response.status_code, 200, response.content)

    def test_edit_to_another_products_name_rejected(self):
        cup = make_product(self.admin, self.category, 'Cup')
        url = reverse('product-detail', args=[cup.id])
        response = self.client.patch(url, {'name': 'plates'}, format='json')
        self.assertEqual(response.status_code, 400)
        cup.refresh_from_db()
        self.assertEqual(cup.name, 'Cup')

    def test_activate_blocked_when_active_duplicate_exists(self):
        old = make_product(self.admin, self.category, 'plate', is_active=False)
        response = self.client.post(reverse('product-activate', args=[old.id]))
        self.assertEqual(response.status_code, 400)
        old.refresh_from_db()
        self.assertFalse(old.is_active)

    # -- check-name -------------------------------------------------------
    def check(self, name, **params):
        return self.client.get(reverse('product-check-name'), {'name': name, **params})

    def test_check_name_reports_duplicates_with_match(self):
        body = self.check('plates').json()
        self.assertFalse(body['valid'])
        self.assertEqual(body['severity'], 'error')
        self.assertTrue(body['is_duplicate'])
        self.assertEqual(body['match']['id'], self.plate.id)

    def test_check_name_ok_and_variation(self):
        make_product(self.admin, self.category, 'Sugar 500g')
        self.assertEqual(self.check('Cup').json()['severity'], 'ok')
        body = self.check('Sugar 1kg').json()
        self.assertTrue(body['valid'])
        self.assertFalse(body['is_duplicate'])

    def test_check_name_edge_spaces_and_missing_param(self):
        body = self.check(' Cup').json()
        self.assertEqual(body['code'], naming.EDGE_SPACES)
        self.assertEqual(self.client.get(reverse('product-check-name')).status_code, 400)

    def test_check_name_excludes_the_product_being_edited(self):
        self.assertEqual(self.check('Plate', exclude_id=self.plate.id).json()['severity'], 'ok')
        self.assertEqual(self.check('Plate').json()['severity'], 'error')

    def test_check_name_available_to_cashiers_but_requires_login(self):
        self.client.force_authenticate(self.cashier)
        self.assertEqual(self.check('Plate').status_code, 200)
        self.client.force_authenticate(None)
        self.assertIn(self.check('Plate').status_code, (401, 403))


class ProductImportTests(TestCase):
    HEADER = 'name,category,cost_price,selling_price,barcode\n'

    def setUp(self):
        self.admin = make_user()
        self.cashier = make_user(User.CASHIER, 'cashier')
        self.category = Category.objects.create(name='Kitchen', created_by=self.admin, updated_by=self.admin)
        make_product(self.admin, self.category, 'Plate', barcode='111')
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def upload(self, text, name='products.csv', **extra):
        file = SimpleUploadedFile(name, text.encode('utf-8'), content_type='text/csv')
        return self.client.post(reverse('product-import'), {'file': file, **extra}, format='multipart')

    def test_import_summary_and_row_outcomes(self):
        csv_text = self.HEADER + '\n'.join([
            'Cup,Kitchen,1,2,',                 # 2  new
            'plates,Kitchen,1,2,',              # 3  duplicate of existing (case + plural)
            'CUPS,Kitchen,1,2,',                # 4  duplicate of row 2 inside the file
            ' Bowl,Kitchen,1,2,',               # 5  edge space
            'Spoon,Nowhere,1,2,',               # 6  unknown category
            'Fork,Kitchen,5,2,',                # 7  selling < cost
            'Knife,Kitchen,1,2,111',            # 8  barcode already used
            'Sugar 500g,Kitchen,1,2,',          # 9  new
            'Sugar 1kg,Kitchen,1,2,',           # 10 legitimate variation
            'Cooking   Oil,Kitchen,1,2,',       # 11 new, internal spaces normalised
        ]) + '\n'
        body = self.upload(csv_text).json()
        self.assertEqual(body['total_rows'], 10)
        self.assertEqual(body['imported'], 4)
        self.assertEqual(body['duplicates'], 3)
        self.assertEqual(body['invalid'], 3)
        by_row = {r['row']: r for r in body['rows']}
        self.assertEqual(by_row[2]['status'], 'imported')
        self.assertEqual(by_row[3]['status'], 'duplicate')
        self.assertEqual(by_row[4]['status'], 'duplicate')
        self.assertEqual(by_row[5]['status'], 'invalid')
        self.assertEqual(by_row[6]['status'], 'invalid')
        self.assertEqual(by_row[7]['status'], 'invalid')
        self.assertEqual(by_row[8]['status'], 'duplicate')
        self.assertEqual(by_row[11]['name'], 'Cooking Oil')
        names = set(Product.objects.values_list('name', flat=True))
        self.assertEqual(names, {'Plate', 'Cup', 'Sugar 500g', 'Sugar 1kg', 'Cooking Oil'})

    def test_dry_run_writes_nothing_but_reports_the_same(self):
        csv_text = self.HEADER + 'Cup,Kitchen,1,2,\nCups,Kitchen,1,2,\nplate,Kitchen,1,2,\n'
        body = self.upload(csv_text, dry_run='true').json()
        self.assertTrue(body['dry_run'])
        self.assertEqual((body['imported'], body['duplicates']), (1, 2))
        self.assertEqual(Product.objects.count(), 1)

    def test_reimporting_the_same_file_creates_nothing_new(self):
        csv_text = self.HEADER + 'Cup,Kitchen,1,2,\nBowl,Kitchen,1,2,\n'
        self.assertEqual(self.upload(csv_text).json()['imported'], 2)
        again = self.upload(csv_text).json()
        self.assertEqual((again['imported'], again['duplicates']), (0, 2))
        self.assertEqual(Product.objects.count(), 3)

    def test_header_aliases_semicolons_and_blank_lines(self):
        csv_text = 'Product Name;Category;Cost Price;Selling Price\nCup;kitchen;1;2\n\n'
        body = self.upload(csv_text).json()
        self.assertEqual(body['imported'], 1)

    def test_similar_rows_need_review_unless_included(self):
        make_product(self.admin, self.category, 'Cooking Oil Fortune')
        csv_text = self.HEADER + 'Fortune Cooking Oil,Kitchen,1,2,\n'
        body = self.upload(csv_text).json()
        self.assertEqual((body['needs_review'], body['imported']), (1, 0))
        body = self.upload(csv_text, include_review='true').json()
        self.assertEqual(body['imported'], 1)

    def test_excel_file(self):
        import io
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(['name', 'category', 'cost_price', 'selling_price', 'barcode'])
        sheet.append(['Cup', 'Kitchen', 1, 2.5, 123456789])
        sheet.append(['plates', 'Kitchen', 1, 2, None])
        stream = io.BytesIO()
        workbook.save(stream)
        file = SimpleUploadedFile('p.xlsx', stream.getvalue())
        body = self.client.post(reverse('product-import'), {'file': file}, format='multipart').json()
        self.assertEqual((body['imported'], body['duplicates']), (1, 1))
        self.assertEqual(Product.objects.get(name='Cup').barcode, '123456789')

    def test_bad_files_are_rejected_cleanly(self):
        self.assertEqual(self.upload('a,b\n1,2\n').status_code, 400)                       # missing columns
        self.assertEqual(self.upload('x', name='p.pdf').status_code, 400)                  # type
        self.assertEqual(self.client.post(reverse('product-import'), {}, format='multipart').status_code, 400)

    def test_cashier_cannot_import(self):
        self.client.force_authenticate(self.cashier)
        self.assertEqual(self.upload(self.HEADER + 'Cup,Kitchen,1,2,\n').status_code, 403)


class ConcurrentCreateTests(TransactionTestCase):
    """Two simultaneous creations of the same name must yield exactly one product."""

    def test_parallel_creation_of_same_name(self):
        user = make_user()
        category = Category.objects.create(name='Kitchen', created_by=user, updated_by=user)
        barrier = threading.Barrier(4)
        outcomes = []

        def worker(name):
            try:
                barrier.wait(timeout=10)
                make_product(user, category, name)
                outcomes.append('created')
            except (naming.DuplicateProductError, IntegrityError):
                outcomes.append('rejected')
            except Exception as exc:               # pragma: no cover - surfaced by the assertion below
                outcomes.append(f'error: {exc!r}')
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(n,)) for n in ['Plate', 'plate', 'Plates', 'PLATE']]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(sorted(outcomes), ['created', 'rejected', 'rejected', 'rejected'], outcomes)
        self.assertEqual(Product.objects.filter(is_active=True).count(), 1)
