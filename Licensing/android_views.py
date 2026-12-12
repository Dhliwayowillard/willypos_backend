"""
The business's own licence, for the app (Phase 7, D9/D21).

GET  /api/licensing/business/                   state, signed statement, open renewal request
POST /api/licensing/business/renewal-request/   OWNER only: ask the platform admin to renew
"""
from django.db import IntegrityError, transaction
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from Core.models import BusinessMembership, CompanyProfile
from Core.email_verification import status_for as email_status_for
from Core.tenancy import current_business_id

from .android import current_licence, licence_state, statement_or_none
from .models import License, LicenseRenewalAudit, LicenseRenewalRequest


def _business():
    business_id = current_business_id()
    if business_id is None:
        raise NotFound('No business is associated with this account.')
    return CompanyProfile.objects.get(pk=business_id)


def _request_row(row):
    if row is None:
        return None
    return {'id': row.pk, 'status': row.status, 'requested_plan': row.requested_plan, 'note': row.note,
            'created_at': row.created_at.isoformat()}


class BusinessLicenceView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        business = _business()
        state = licence_state(business.pk)
        open_request = LicenseRenewalRequest.objects.filter(status=LicenseRenewalRequest.OPEN).first()
        return Response({
            **state.as_dict(),
            'business': {'public_id': str(business.public_id), 'name': business.name},
            'signed': statement_or_none(business),
            'renewal_request': _request_row(open_request),
            'email_verification': email_status_for(request.user),  # Phase 8
        })


class RenewalRequestView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        business = _business()
        membership = BusinessMembership.objects.filter(
            user=request.user, business=business, is_active=True).first()
        if membership is None or membership.role != BusinessMembership.OWNER:
            raise PermissionDenied('Only the owner can request a licence renewal.')
        plan = str(request.data.get('plan') or '')
        if plan and plan not in dict(License.PLAN_CHOICES):
            return Response({'error': 'Unknown plan.', 'code': 'bad_plan'}, status=status.HTTP_400_BAD_REQUEST)
        note = str(request.data.get('note') or '')[:1000]
        lic = current_licence(business.pk)
        try:
            with transaction.atomic():
                row = LicenseRenewalRequest.objects.create(
                    business=business, license=lic, requested_by=request.user, requested_plan=plan, note=note)
                if lic is not None:
                    LicenseRenewalAudit.objects.create(
                        license=lic, action=LicenseRenewalAudit.ACTION_RENEWAL_REQUESTED,
                        old_expires_at=lic.expires_at, new_expires_at=lic.expires_at,
                        reason=note, actor=request.user.email, metadata={'request_id': row.pk, 'plan': plan})
        except IntegrityError:
            existing = LicenseRenewalRequest.objects.filter(status=LicenseRenewalRequest.OPEN).first()
            return Response({'error': 'A renewal request is already open.', 'code': 'request_open',
                             'renewal_request': _request_row(existing)}, status=status.HTTP_409_CONFLICT)
        return Response(_request_row(row), status=status.HTTP_201_CREATED)
