"""Supervise Gunicorn and the single Consul registration for this replica."""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from freight_platform.consul import ConsulClient, ConsulRegistrar
from freight_platform.lifecycle import SharedShutdownState, build_role_lifecycle

SERVICE = "auth-service"
PORT = 8000
ROUTES = {
    "auth-token": "Method(`POST`) && Path(`/api/v1/auth/token`)",
    "auth-session": "Method(`POST`) && (Path(`/api/v1/auth/refresh`) || "
    "Path(`/api/v1/auth/logout`))",
    "auth-read": "Method(`GET`) && (Path(`/api/v1/users/me`) || Path(`/.well-known/jwks.json`) || "
    "Path(`/.well-known/openid-configuration`))",
}


def registration(hostname, address):
    tags = [
        "freight.auth",
        "traefik.enable=true",
        f"traefik.http.services.{SERVICE}.loadbalancer.server.port={PORT}",
    ]
    # T12 owns the complete routing table. Avoid lower-priority bypass routes.
    routes = {} if os.getenv("FREIGHT_GATEWAY_ROUTES") == "1" else ROUTES
    if routes:
        tags.append("traefik.http.routers.auth-token.middlewares=sensitive-default@file")
    for router, rule in routes.items():
        prefix = f"traefik.http.routers.{router}"
        tags.extend(
            [
                f"{prefix}.rule={rule}",
                f"{prefix}.service={SERVICE}",
                f"{prefix}.entrypoints=websecure",
            ]
        )
    return {
        "Name": SERVICE,
        "ID": f"{SERVICE}-{hostname}",
        "Address": address,
        "Port": PORT,
        "Tags": tags,
        "Check": {
            "HTTP": f"http://{address}:{PORT}/ready",
            "Interval": "2s",
            "Timeout": "500ms",
            "DeregisterCriticalServiceAfter": "30s",
        },
    }


def resolve_address(hostname):
    for attempt in range(3):
        try:
            return socket.gethostbyname(hostname)
        except socket.gaierror:
            if attempt == 2:
                raise
            time.sleep(0.2)


def supervise(registrar, shutdown, process, stop):
    lifecycle = build_role_lifecycle("web", shutdown, registrar=registrar)
    try:
        registrar.start()
        while not stop.is_set() and process.poll() is None:
            stop.wait(0.25)
    finally:
        try:
            if process.poll() is None:
                # The flag is visible across workers. Gunicorn owns the actual
                # request drain, so the supervisor needs no process-local gate.
                lifecycle.shutdown()
            else:
                registrar.stop()
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=32)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
    return process.returncode


def main():
    hostname = socket.gethostname()
    address = resolve_address(hostname)
    record = registration(hostname, address)
    client = ConsulClient(os.environ["INFRA_CONSUL_URL"])
    registrar = ConsulRegistrar(client, [record], reconcile_interval=1, retry_delay=1)
    os.environ["AUTH_INSTANCE"] = record["ID"]
    os.environ["DJANGO_SETTINGS_MODULE"] = "freight_auth.settings"
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with TemporaryDirectory(prefix="freight-auth-") as directory:
        flag = Path(directory) / "shutdown"
        os.environ["AUTH_SHUTDOWN_FILE"] = str(flag)
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "gunicorn",
                "freight_auth.wsgi:application",
                "--bind",
                f"0.0.0.0:{PORT}",
                "--worker-class",
                "gthread",
                "--workers",
                "4",
                "--threads",
                "5",
                "--graceful-timeout",
                "30",
            ]
        )
        return supervise(registrar, SharedShutdownState(flag), process, stop)


if __name__ == "__main__":
    sys.exit(main())
