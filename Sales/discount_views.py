"""
Manager approval for a discount beyond the limit, given at the till
(decision 2026-12-11). The approver types their email and password on the
till; the answer is a short-lived token the sale carries
(``discount_approval_token``). The approver must be a manager, admin or owner
of the same business. Offline sales carry the approver's id instead (checked
on upload, Sync/v2_ingest.py).
"""
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from Accounts.views import check_login_credentials
from Core.tenancy import current_business_id

from .pricing import APPROVAL_MAX_AGE_SECONDS, can_approve_discounts, make_approval_token


class DiscountApprovalView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'

    def post(self, request):
        approver, refusal = check_login_credentials(request)
        if refusal is not None:
            return refusal
        business_id = current_business_id()
        if not can_approve_discounts(approver, business_id):
            return Response(
                {'error': 'Only a manager, admin or the owner of this business can approve this discount.',
                 'code': 'not_an_approver'},
                status=status.HTTP_403_FORBIDDEN,
            )
        return Response({
            'token': make_approval_token(approver, business_id),
            'approver': {'id': approver.pk, 'name': approver.full_name or approver.email},
            'expires_in': APPROVAL_MAX_AGE_SECONDS,
        })
