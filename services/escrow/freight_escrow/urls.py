import os

from django.urls import path
from freight_platform.health import health_urlpatterns
from freight_platform.lifecycle import SharedShutdownState

from .views import HoldCreateView

shutdown = SharedShutdownState(os.getenv("ESCROW_SHUTDOWN_FILE"))
urlpatterns = [
    *health_urlpatterns(shutdown),
    path("api/v1/escrow/holds", HoldCreateView.as_view(), name="escrow-holds"),
]
