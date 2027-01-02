"""One private HTTP listener per replica. No public Traefik tags."""

import os
import socket
import time

from freight_platform.consul import ConsulClient, ConsulRegistrar


def resolve_address(hostname):
    for attempt in range(3):
        try:
            return socket.gethostbyname(hostname)
        except socket.gaierror:
            if attempt == 2:
                raise
            time.sleep(0.2)


def make_registrar(config):
    hostname = socket.gethostname()
    address = resolve_address(hostname)
    tags = []
    if os.getenv("FREIGHT_GATEWAY_ROUTES") == "1":
        tags = [
            "freight.edge",
            "traefik.enable=true",
            "traefik.http.services.edge-auth.loadbalancer.serverstransport=verify@file",
            "traefik.http.routers.edge-verifier.entrypoints=verifier",
            "traefik.http.routers.edge-verifier.rule=Method(`GET`) && "
            "(Path(`/verify`) || Path(`/gateway/correlation`) || "
            "PathRegexp(`^/gateway/error/(404|429|502|503|504)$`) || "
            "PathRegexp(`^/degraded/shipments/[^/]+$`))",
            "traefik.http.routers.edge-verifier.service=edge-auth",
        ]
    record = {
        "Name": "edge-auth",
        "ID": f"edge-auth-{hostname}",
        "Address": address,
        "Port": 8000,
        "Tags": tags,
        "Check": {
            "HTTP": f"http://{address}:8000/ready",
            "Interval": "2s",
            "Timeout": "500ms",
            "DeregisterCriticalServiceAfter": "30s",
        },
    }
    return ConsulRegistrar(ConsulClient(config.consul_url), [record], reconcile_interval=1)
