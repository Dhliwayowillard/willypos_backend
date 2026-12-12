from django.urls import path

from .device_views import (
    DeviceReleaseView, OwnerJoinView,
    ActivateView, ActivationCodeCancelView, ActivationCodeView, DeviceListView, DeviceRevokeView,
)

urlpatterns = [
    path('', DeviceListView.as_view(), name='devices'),
    path('<int:pk>/revoke/', DeviceRevokeView.as_view(), name='device-revoke'),
    path('activation-codes/', ActivationCodeView.as_view(), name='device-activation-codes'),
    path('activation-codes/<int:pk>/', ActivationCodeCancelView.as_view(), name='device-activation-code'),
    path('activate/', ActivateView.as_view(), name='device-activate'),
    path('owner-join/', OwnerJoinView.as_view(), name='device-owner-join'),
    path('release/', DeviceReleaseView.as_view(), name='device-release'),
]
