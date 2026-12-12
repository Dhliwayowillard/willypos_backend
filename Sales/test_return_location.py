from decimal import Decimal

from django.test import TestCase

from Accounts.models import User
from Core.models import Branch
from Inventory.models import Category, Location, Product, Stock
from Sales.return_processor import _return_location


class ReturnLocationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='rl', email='rl@example.com', password='Password#123',
            first_name='R', last_name='L', role=User.ADMIN,
        )
        cat = Category.objects.create(name='Misc', created_by=cls.user, updated_by=cls.user)
        cls.product = Product.objects.create(
            name='Item', category=cat, cost_price=Decimal('1.00'), selling_price=Decimal('2.00'),
            created_by=cls.user, updated_by=cls.user,
        )

    def location(self, name, **kw):
        return Location.objects.create(name=name, created_by=self.user, updated_by=self.user, **kw)

    def test_no_stock_row_gives_none(self):
        self.assertIsNone(_return_location(self.product))

    def test_picks_the_active_location_holding_most_stock(self):
        small, big = self.location('Small'), self.location('Big')
        Stock.objects.create(product=self.product, location=small, quantity=2)
        Stock.objects.create(product=self.product, location=big, quantity=9)
        self.assertEqual(_return_location(self.product), big)

    def test_inactive_locations_are_skipped(self):
        closed, open_ = self.location('Closed', is_active=False), self.location('Open')
        Stock.objects.create(product=self.product, location=closed, quantity=50)
        Stock.objects.create(product=self.product, location=open_, quantity=1)
        self.assertEqual(_return_location(self.product), open_)
