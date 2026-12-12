from django.conf import settings
from django.urls import path
from .v2_views import (
    ChangesView, DeviceRegisterView, ReconcileView, SnapshotBeginView,
    SnapshotPageView, StatusView, UploadView,
)
from .views import (
    SyncPushView, SyncPullView, SyncStatusView, SyncChangesView,
    SyncSalesView, SyncPaymentsView, SyncStockMovementsView
)

# v1 sync trusted a client-supplied device id and wrote straight to the
# database with only a user token. It is not mounted unless SYNC_V1_ENABLED
# is set (rollback only); the app uses v2.
v1_urlpatterns = [
    path('push/', SyncPushView.as_view(), name='sync_push'),
    path('pull/', SyncPullView.as_view(), name='sync_pull'),
    path('status/', SyncStatusView.as_view(), name='sync_status'),
    path('changes/', SyncChangesView.as_view(), name='sync_changes'),
    path('sales/', SyncSalesView.as_view(), name='sync_sales'),
    path('payments/', SyncPaymentsView.as_view(), name='sync_payments'),
    path('stock-movements/', SyncStockMovementsView.as_view(), name='sync_stock_movements'),
]

urlpatterns = (v1_urlpatterns if settings.SYNC_V1_ENABLED else []) + [
    path('v2/devices/register/', DeviceRegisterView.as_view(), name='sync_v2_device_register'),
    path('v2/snapshot/begin/', SnapshotBeginView.as_view(), name='sync_v2_snapshot_begin'),
    path('v2/snapshot/', SnapshotPageView.as_view(), name='sync_v2_snapshot'),
    path('v2/upload/', UploadView.as_view(), name='sync_v2_upload'),
    path('v2/changes/', ChangesView.as_view(), name='sync_v2_changes'),
    path('v2/status/', StatusView.as_view(), name='sync_v2_status'),
    path('v2/reconcile/', ReconcileView.as_view(), name='sync_v2_reconcile'),
]
