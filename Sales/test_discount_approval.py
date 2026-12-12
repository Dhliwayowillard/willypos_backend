"""Discount limit and manager approval at the till (decision 2026-12-11).

Anyone who may sell can give up to 20% off, never below the bundle price. A
bigger discount needs a manager, admin or owner: the seller themself, or one
who approves on the till (token online, approver id on offline uploads).
"""
from decimal import Decimal
from unittest import mock

from django.core import signing
from rest_framework import status
from rest_framework.test import APIClient

from Core.models import AuditLog
from Sales.models import Sale
from Sales.pricing import APPROVAL_SALT, make_approval_token
from Sales import test_price_override as _price_tests
from Sync import test_v2_upload as _upload_tests

APPROVE = '/api/sales/discount-approval/'


class OnlineDiscountTests(_price_tests.SellingPriceOverrideTests):
    # Reuse the fixture only; the parent's tests already run in their own class.
    def _approve(self, seller, email, password):
        client = APIClient()
        client.force_authenticate(seller)
        return client.post(APPROVE, {'email': email, 'password': password}, format='json')

    def _post_with_token(self, user, items, token):
        # Through the full stack (tenant middleware), like the approval call.
        client = APIClient()
        client.force_authenticate(user)
        return client.post('/api/sales/sales/', {
            'branch': self.branch.id, 'pos_terminal': self.terminal.id, 'payment_method': 'CASH',
            'items': items, 'discount_approval_token': token,
        }, format='json')

    def _business_id(self):
        from Core.models import BusinessMembership
        m = BusinessMembership.objects.filter(user=self.cashier).first()
        return m.business_id if m else None

    def test_cashier_may_give_up_to_twenty_percent(self):
        response = self._post(self.cashier, [self._item(self.plain, '0.80')])
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_cashier_may_go_down_to_the_bundle_price(self):
        response = self._post(self.cashier, [self._item(self.exact, '2.50')])
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_more_than_twenty_percent_needs_approval(self):
        response = self._post(self.cashier, [self._item(self.plain, '0.79')])
        self._assert_rejected(response, 'discount_needs_approval', status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.data['items'][0]['minimum_price'], '0.80')

    def test_below_bundle_needs_approval_even_within_twenty_percent(self):
        response = self._post(self.cashier, [self._item(self.exact, '2.49')])
        self._assert_rejected(response, 'discount_needs_approval', status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.data['items'][0]['minimum_price'], '2.50')

    def test_cashier_still_may_not_raise_a_price(self):
        response = self._post(self.cashier, [self._item(self.plain, '1.10')])
        self._assert_rejected(response, 'price_override_forbidden', status.HTTP_403_FORBIDDEN)

    def test_manager_may_give_a_bigger_discount_alone(self):
        response = self._post(self.manager, [self._item(self.exact, '1.00')])
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_manager_approves_on_the_till_and_it_is_audited(self):
        approval = self._approve(self.cashier, 'mgr@example.com', 'x')
        self.assertEqual(approval.status_code, 200, approval.data)
        self.assertEqual(approval.data['approver']['id'], self.manager.pk)
        response = self._post_with_token(
            self.cashier, [self._item(self.exact, '2.00')], approval.data['token'])
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        item = Sale.objects.get().items.get()
        entry = AuditLog.objects.get(object_pk=str(item.pk), object_repr__startswith='Price override')
        self.assertEqual(entry.actor, self.cashier)
        self.assertEqual(entry.changes['discount_approved_by_id']['to'], self.manager.pk)

    def test_wrong_password_gives_no_token(self):
        approval = self._approve(self.cashier, 'mgr@example.com', 'wrong')
        self.assertEqual(approval.status_code, 401)
        self.assertNotIn('token', approval.data)

    def test_a_cashier_cannot_approve(self):
        approval = self._approve(self.cashier, 'cash@example.com', 'x')
        self.assertEqual(approval.status_code, 403)
        self.assertEqual(approval.data['code'], 'not_an_approver')

    def test_forged_or_expired_token_is_refused(self):
        forged = signing.dumps({'a': self.manager.pk, 'b': None}, salt='something-else')
        response = self._post_with_token(self.cashier, [self._item(self.exact, '2.00')], forged)
        self._assert_rejected(response, 'discount_needs_approval', status.HTTP_403_FORBIDDEN)
        token = make_approval_token(self.manager, self._business_id())
        with mock.patch('Sales.pricing.APPROVAL_MAX_AGE_SECONDS', -1):
            response = self._post_with_token(self.cashier, [self._item(self.exact, '2.00')], token)
        self._assert_rejected(response, 'discount_needs_approval', status.HTTP_403_FORBIDDEN)

    def test_token_of_another_business_is_refused(self):
        token = signing.dumps({'a': self.manager.pk, 'b': 999999}, salt=APPROVAL_SALT)
        response = self._post_with_token(self.cashier, [self._item(self.exact, '2.00')], token)
        self._assert_rejected(response, 'discount_needs_approval', status.HTTP_403_FORBIDDEN)

    def test_token_of_a_cashier_is_refused(self):
        token = make_approval_token(self.cashier, self._business_id())
        response = self._post_with_token(self.cashier, [self._item(self.exact, '2.00')], token)
        self._assert_rejected(response, 'discount_needs_approval', status.HTTP_403_FORBIDDEN)


# Only the new tests above run here, not the inherited ones a second time.
for _name in [n for n in dir(_price_tests.SellingPriceOverrideTests) if n.startswith('test_')]:
    if _name not in OnlineDiscountTests.__dict__:
        setattr(OnlineDiscountTests, _name, None)


class OfflineDiscountTests(_upload_tests.UploadBase):
    """Product: 10.50, bundle 3 for 28.00 (floor 9.34); 20% floor 8.40."""

    def _codes(self, op):
        res = self.upload(op).json()['results'][0]
        self.assertEqual(res['status'], 'ACKED', res)
        return [f['code'] for f in res['result']['flags']]

    def _approved(self, op, approver_id):
        op['payload']['sale']['discount_approved_by'] = approver_id
        return op

    def test_small_discount_by_cashier_is_not_a_problem(self):
        codes = self._codes(self.sale_op(unit_cents=1000))
        self.assertIn('price_override', codes)
        self.assertNotIn('price_override_forbidden', codes)
        self.assertNotIn('discount_not_approved', codes)

    def test_big_discount_without_approval_is_flagged(self):
        codes = self._codes(self.sale_op(unit_cents=800))
        self.assertIn('discount_not_approved', codes)
        self.assertIn('price_below_minimum', codes)

    def test_approved_big_discount_is_clean_and_audited(self):
        codes = self._codes(self._approved(self.sale_op(unit_cents=800), self.manager.pk))
        self.assertNotIn('discount_not_approved', codes)
        self.assertNotIn('price_below_minimum', codes)
        self.assertNotIn('discount_approver_invalid', codes)
        item = Sale.objects.get().items.get()
        entry = AuditLog.objects.get(object_pk=str(item.pk), object_repr__startswith='Price override')
        self.assertEqual(entry.changes['discount_approved_by_id']['to'], self.manager.pk)

    def test_cashier_named_as_approver_does_not_count(self):
        codes = self._codes(self._approved(self.sale_op(unit_cents=800), self.foreign_cashier.pk))
        self.assertIn('discount_approver_invalid', codes)
        self.assertIn('discount_not_approved', codes)

    def test_raise_by_cashier_is_still_flagged(self):
        codes = self._codes(self.sale_op(unit_cents=1100))
        self.assertIn('price_override_forbidden', codes)

    def test_malformed_approver_is_rejected(self):
        res = self.upload(self._approved(self.sale_op(unit_cents=800), 'boss')).json()['results'][0]
        self.assertEqual(res['code'], 'malformed', res)
