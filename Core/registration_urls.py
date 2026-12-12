from django.urls import path

from .registration_views import (
    EmailVerificationResendView, EmailVerificationStatusView, EmailVerificationVerifyView,
    RegistrationStatusView, SetupSessionCompleteView, SetupSessionCreateView, SetupSessionDetailView,
)

urlpatterns = [
    path('status/', RegistrationStatusView.as_view(), name='registration-open-status'),
    path('email/', EmailVerificationStatusView.as_view(), name='email-verification-status'),
    path('email/verify/', EmailVerificationVerifyView.as_view(), name='email-verification-verify'),
    path('email/resend/', EmailVerificationResendView.as_view(), name='email-verification-resend'),
    path('sessions/', SetupSessionCreateView.as_view(), name='setup-session-create'),
    path('sessions/<str:setup_id>/', SetupSessionDetailView.as_view(), name='setup-session-detail'),
    path('sessions/<str:setup_id>/complete/', SetupSessionCompleteView.as_view(), name='setup-session-complete'),
]
