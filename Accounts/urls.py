from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .device_session_views import (
    DeviceLoginCompleteView, DeviceLoginView, SessionCheckView, SessionListView, SessionRevokeView,
    SignInRequestAnswerView,
)
from .views import (
    UserViewSet, LoginView, LogoutView, UserProfileView, RegistrationStatusView, ChangePasswordView,
    SecuritySettingsView, TwoFactorSetupView, TwoFactorEnableView, TwoFactorDisableView,
)

router = DefaultRouter()
router.register(r'users', UserViewSet, basename='user')

urlpatterns = [
    path('', include(router.urls)),
    path('registration-status/', RegistrationStatusView.as_view(), name='registration-status'),
    path('login/', LoginView.as_view(), name='api-login'),
    path('logout/', LogoutView.as_view(), name='api-logout'),
    path('device-login/', DeviceLoginView.as_view(), name='api-device-login'),
    path('device-login/complete/', DeviceLoginCompleteView.as_view(), name='api-device-login-complete'),
    path('sign-in-requests/<int:pk>/answer/', SignInRequestAnswerView.as_view(),
         name='api-sign-in-request-answer'),
    path('session-check/', SessionCheckView.as_view(), name='api-session-check'),
    path('sessions/', SessionListView.as_view(), name='api-sessions'),
    path('sessions/<int:pk>/revoke/', SessionRevokeView.as_view(), name='api-session-revoke'),
    path('profile/', UserProfileView.as_view(), name='api-profile'),
    path('change-password/', ChangePasswordView.as_view(), name='api-change-password'),
    path('security/', SecuritySettingsView.as_view(), name='api-security'),
    path('security/2fa/setup/', TwoFactorSetupView.as_view(), name='api-2fa-setup'),
    path('security/2fa/enable/', TwoFactorEnableView.as_view(), name='api-2fa-enable'),
    path('security/2fa/disable/', TwoFactorDisableView.as_view(), name='api-2fa-disable'),
]
