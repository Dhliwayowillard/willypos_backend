from django.urls import path

from .android_views import BusinessLicenceView, RenewalRequestView

# The desktop machine-licence endpoints (get_trial, activate_license, status,
# apply_signed_renewal, extend_expiry, renewal_audits) were removed with D9
# (2026-12-10). Licences are given and renewed in the Django admin and with
# `manage.py grant_business_licence`.
urlpatterns = [
    path('business/', BusinessLicenceView.as_view(), name='business-licence'),
    path('business/renewal-request/', RenewalRequestView.as_view(), name='business-licence-renewal'),
]
