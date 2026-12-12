"""Phase 8 hardening: sweep every API route for leaks between businesses.

Business A's rows carry a unique marker in their names, codes, emails,
barcodes and notification titles. Business B's owner and cashier then call
every API route that takes no path parameter (GET only), plain and with
search-style query parameters. The marker must never appear in an answer.

New routes are picked up automatically: a route added later without
business scoping fails this test.
"""
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import URLResolver, get_resolver

from Accounts.models import User
from Core.models import Branch, CompanyProfile
from Core.tenancy import business_context
from Core.test_phase2_isolation import audit, client_for, make_member
from Inventory.models import Category, Location, Product, Stock, Supplier
from Notifications.models import Notification
from Sales.models import Customer, Sale, SaleItem

MARK = 'QX7LEAKMARK'

# GET routes skipped on purpose: they change state, stream files, or are the API docs.
SKIP = ('logout', 'backup_now', 'restore_backup', 'download', 'generate_today', 'api/docs')
QUERIES = ('', f'?search={MARK}', f'?q={MARK}', f'?barcode={MARK}', f'?name={MARK}', f'?code={MARK}', f'?email={MARK}')


def plain_api_routes():
    def walk(patterns, prefix=''):
        for p in patterns:
            if isinstance(p, URLResolver):
                yield from walk(p.url_patterns, prefix + str(p.pattern))
            else:
                yield prefix + str(p.pattern)

    routes = set()
    for raw in walk(get_resolver().url_patterns):
        path = raw.replace('^', '').replace('$', '')
        if not path.startswith('api/') or '<' in path or '(?P' in path or '\\' in path:
            continue
        if any(s in path for s in SKIP):
            continue
        routes.add('/' + path)
    return sorted(routes)


@override_settings(LICENSE_ENFORCEMENT_ENABLED=False, ANDROID_LICENCE_ENFORCEMENT=False)
class IsolationSweepTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.biz_a = CompanyProfile.objects.create(name=f'Shop {MARK}', email=f'{MARK.lower()}@a.example')
        owner_a = make_member(cls.biz_a, role='OWNER')
        User.objects.filter(pk=owner_a.pk).update(first_name=MARK)
        with business_context(cls.biz_a.pk):
            branch = Branch.objects.create(name=f'Branch {MARK}', code=MARK[:10], **audit(owner_a))
            User.objects.filter(pk=owner_a.pk).update(branch=branch)
            category = Category.objects.create(name=f'Cat {MARK}', **audit(owner_a))
            product = Product.objects.create(
                name=f'Product {MARK}', category=category, barcode=MARK, cost_price=Decimal('1'),
                selling_price=Decimal('2'), **audit(owner_a),
            )
            Supplier.objects.create(name=f'Supplier {MARK}', **audit(owner_a))
            Customer.objects.create(
                name=f'Customer {MARK}', email=f'{MARK.lower()}@c.example', phone='0700',
                address=MARK, **audit(owner_a),
            )
            location = Location.objects.create(name=f'Shelf {MARK}', branch=branch, **audit(owner_a))
            Stock.objects.create(product=product, location=location, quantity=5)
            sale = Sale.objects.create(
                reference=f'S-{MARK}', branch=branch, sold_by=owner_a, amount_received=Decimal('2'),
                status='COMPLETED', **audit(owner_a),
            )
            SaleItem.objects.create(sale=sale, product=product, quantity=1, unit_price=Decimal('2'))
            Notification.objects.create(user=owner_a, title=f'Alert {MARK}', message=MARK)

        cls.biz_b = CompanyProfile.objects.create(name='Shop B')
        cls.owner_b = make_member(cls.biz_b, role='OWNER')
        with business_context(cls.biz_b.pk):
            branch_b = Branch.objects.create(name='Main', code='MAIN', **audit(cls.owner_b))
            User.objects.filter(pk=cls.owner_b.pk).update(branch=branch_b)
        cls.owner_b.refresh_from_db()
        cls.cashier_b = make_member(cls.biz_b, role='CASHIER', branch=branch_b)

        # Business C stays empty: its answers show what is merely the request echoed back.
        cls.biz_c = CompanyProfile.objects.create(name='Shop C')
        cls.owner_c = make_member(cls.biz_c, role='OWNER')
        with business_context(cls.biz_c.pk):
            branch_c = Branch.objects.create(name='Main', code='MAIN', **audit(cls.owner_c))
            User.objects.filter(pk=cls.owner_c.pk).update(branch=branch_c)
        cls.owner_c.refresh_from_db()
        cls.cashier_c = make_member(cls.biz_c, role='CASHIER', branch=branch_c)

    def test_route_list_is_broad(self):
        routes = plain_api_routes()
        # A sanity floor, so a resolver change cannot silently empty the sweep.
        self.assertGreater(len(routes), 60)
        for expected in ('/api/sales/sales/', '/api/inventory/products/', '/api/notifications/notifications/',
                         '/api/core/audit-logs/', '/api/sales/sales/report/'):
            self.assertIn(expected, routes)

    def _sweep(self, user, baseline_user):
        """A hit is a leak when ``user`` gets the marker more often than a user of an
        empty business making the same call (that much is the request echoed back)."""
        client = client_for(user)
        client.raise_request_exception = False
        baseline = client_for(baseline_user)
        baseline.raise_request_exception = False

        def count(response):
            body = b''.join(response.streaming_content) if response.streaming else response.content
            return body.lower().count(MARK.lower().encode())

        leaks, errors = [], []
        for route in plain_api_routes():
            for query in QUERIES:
                response = client.get(route + query)
                if response.status_code >= 500:
                    errors.append(f'{route}{query} -> {response.status_code}')
                    continue
                hits = count(response)
                if hits and hits > count(baseline.get(route + query)):
                    leaks.append(f'{route}{query} -> {response.status_code}')
        return leaks, errors

    def test_other_business_owner_never_sees_the_marker(self):
        leaks, errors = self._sweep(self.owner_b, self.owner_c)
        self.assertEqual(leaks, [], 'business A data reached business B')
        self.assertEqual(errors, [], 'server errors during the sweep')

    def test_other_business_cashier_never_sees_the_marker(self):
        leaks, errors = self._sweep(self.cashier_b, self.cashier_c)
        self.assertEqual(leaks, [], 'business A data reached a business B cashier')
        self.assertEqual(errors, [], 'server errors during the sweep')

    def test_name_used_in_another_business_is_not_a_duplicate(self):
        response = client_for(self.owner_b).get('/api/inventory/products/check-name/', {'name': f'Product {MARK}'})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['is_duplicate'], body)
        self.assertFalse(body['match'], body)
        self.assertFalse(body['matches'], body)

    def test_low_stock_lists_only_products_below_their_reorder_level(self):
        owner_a = User.objects.get(first_name=MARK)
        with business_context(self.biz_a.pk):
            Product.objects.filter(name=f'Product {MARK}').update(reorder_level=10)  # stock is 5
            Product.objects.create(
                name='Plenty', category=Category.objects.first(), barcode='PLENTY1', cost_price=Decimal('1'),
                selling_price=Decimal('2'), reorder_level=0, created_by=owner_a, updated_by=owner_a,
            )
        response = client_for(owner_a).get('/api/inventory/products/low_stock/')
        self.assertEqual(response.status_code, 200)
        names = [row['name'] for row in response.json()]
        self.assertEqual(names, [f'Product {MARK}'])

    def test_marker_is_visible_to_its_own_business(self):
        """Proves the sweep can find the marker: business A's owner does see it."""
        owner_a = User.objects.get(first_name=MARK)
        body = client_for(owner_a).get('/api/inventory/products/').content
        self.assertIn(MARK.encode(), body)
