import os

from freight_platform.health import health_urlpatterns
from freight_platform.lifecycle import SharedShutdownState

shutdown = SharedShutdownState(os.getenv("ESCROW_SHUTDOWN_FILE"))
urlpatterns = [*health_urlpatterns(shutdown)]
