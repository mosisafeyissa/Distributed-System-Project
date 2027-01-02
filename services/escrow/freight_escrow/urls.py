import os

from django.urls import path
from freight_platform.health import health_urlpatterns
from freight_platform.lifecycle import SharedShutdownState

from .views import (
    HoldCreateView,
    HoldDetailView,
    InternalHoldLookupView,
    LedgerSummaryView,
    SettlementDetailView,
    SettlementListView,
    WalletDetailView,
    WalletTopupView,
)

shutdown = SharedShutdownState(os.getenv("ESCROW_SHUTDOWN_FILE"))
urlpatterns = [
    *health_urlpatterns(shutdown),
    path("api/v1/escrow/holds", HoldCreateView.as_view(), name="escrow-holds"),
    path("api/v1/escrow/holds/<str:hold_id>", HoldDetailView.as_view(), name="escrow-hold-detail"),
    path("api/v1/escrow/wallets/me", WalletDetailView.as_view(), name="escrow-wallet-me"),
    path(
        "api/v1/escrow/wallets/me/topups",
        WalletTopupView.as_view(),
        name="escrow-wallet-topups",
    ),
    path(
        "api/v1/escrow/ledger/summary",
        LedgerSummaryView.as_view(),
        name="escrow-ledger-summary",
    ),
    path("api/v1/settlements", SettlementListView.as_view(), name="settlement-list"),
    path(
        "api/v1/settlements/<str:settlement_id>",
        SettlementDetailView.as_view(),
        name="settlement-detail",
    ),
    path(
        "internal/v1/holds",
        InternalHoldLookupView.as_view(),
        name="internal-holds",
    ),
]
