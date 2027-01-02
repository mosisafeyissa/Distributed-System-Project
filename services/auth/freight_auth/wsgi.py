import os

from django.core.wsgi import get_wsgi_application
from django.urls import get_resolver

from .keys import active_issuer
from .timing import stage

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "freight_auth.settings")
with stage("worker_startup"):
    application = get_wsgi_application()
    # Resolve the DRF views in every worker before its first request.
    get_resolver().resolve("/api/v1/auth/token")
    active_issuer()
