"""Supervise Gunicorn and Consul registration for public or internal Escrow listener."""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from django.core.exceptions import ImproperlyConfigured
from freight_platform.config import PlatformSettings
from freight_platform.consul import ConsulClient, ConsulRegistrar, build_service_registrations
from freight_platform.lifecycle import SharedShutdownState, build_role_lifecycle
from freight_platform.listeners import INTERNAL_LISTENER, PUBLIC_LISTENER

SERVICE = "escrow"
PUBLIC_PORT = 8000
INTERNAL_PORT = 9000


def listener_role_from_env() -> str:
    role = os.environ.get("ESCROW_LISTENER_ROLE", PUBLIC_LISTENER).strip() or PUBLIC_LISTENER
    if role not in {PUBLIC_LISTENER, INTERNAL_LISTENER}:
        raise ImproperlyConfigured("ESCROW_LISTENER_ROLE must be 'public' or 'internal'")
    return role


def registration(role: str, hostname: str, address: str, platform_settings: PlatformSettings):
    if role not in {PUBLIC_LISTENER, INTERNAL_LISTENER}:
        raise ImproperlyConfigured("ESCROW_LISTENER_ROLE must be 'public' or 'internal'")
    public_record, internal_record = build_service_registrations(
        platform_settings,
        service_name=SERVICE,
        instance=hostname,
        address=address,
        public_port=PUBLIC_PORT,
        internal_port=INTERNAL_PORT,
        public_tags=("freight.escrow",),
    )
    return public_record if role == PUBLIC_LISTENER else internal_record


def resolve_address(hostname: str) -> str:
    for attempt in range(3):
        try:
            return socket.gethostbyname(hostname)
        except socket.gaierror:
            if attempt == 2:
                raise
            time.sleep(0.2)
    raise RuntimeError(f"Could not resolve hostname {hostname!r}")


def supervise(registrar, shutdown, process, stop) -> int:
    lifecycle = build_role_lifecycle("web", shutdown, registrar=registrar)
    try:
        registrar.start()
        while not stop.is_set() and process.poll() is None:
            stop.wait(0.25)
    finally:
        try:
            if process.poll() is None:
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


def main() -> int:
    role = listener_role_from_env()
    platform_settings = PlatformSettings.load()
    hostname = socket.gethostname()
    address = resolve_address(hostname)
    record = registration(role, hostname, address, platform_settings)
    port = record["Port"]

    client = ConsulClient(platform_settings.consul_url)
    registrar = ConsulRegistrar(client, [record], reconcile_interval=1, retry_delay=1)
    os.environ["ESCROW_INSTANCE"] = record["ID"]
    os.environ["ESCROW_LISTENER_ROLE"] = role
    os.environ["DJANGO_SETTINGS_MODULE"] = "freight_escrow.settings"

    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    with TemporaryDirectory(prefix="freight-escrow-") as directory:
        flag = Path(directory) / "shutdown"
        os.environ["ESCROW_SHUTDOWN_FILE"] = str(flag)
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "gunicorn",
                "freight_escrow.wsgi:application",
                "--bind",
                f"0.0.0.0:{port}",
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
