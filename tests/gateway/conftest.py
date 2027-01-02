"""Disposable loopback services for the real Traefik and Consul integration tests."""

import asyncio
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections import Counter
from contextlib import ExitStack, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from uuid import uuid4

import httpx
import jwt
import pytest
import uvicorn
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "libs/platform"))
sys.path.insert(0, str(ROOT / "services/edge-auth"))
from freight_edge.app import create_app  # noqa: E402
from freight_edge.config import Config  # noqa: E402
from freight_edge.registration import make_registrar  # noqa: E402
from freight_platform.consul import ConsulClient  # noqa: E402
from freight_platform.jwt import JwksCache  # noqa: E402

HOST = "127.0.0.1"


def port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


@contextmanager
def process(args, directory):
    with (directory / (Path(args[0]).stem + ".log")).open("w") as log:
        proc = subprocess.Popen(args, cwd=directory, stdout=log, stderr=subprocess.STDOUT)
        try:
            yield proc
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def wait_for(check, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (OSError, httpx.TransportError):
            pass
        time.sleep(0.1)
    pytest.fail("Timed out waiting for " + check.__name__)


class Backend(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        if self.path == "/ready":
            status = server.status.get(self.path, 200)
        else:
            server.calls[self.command, self.path] += 1
            status = server.status.get(self.path, 200)
            if self.path.endswith("/slow"):
                time.sleep(2)
            elif self.path.endswith("/budget"):
                time.sleep(0.65)
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.dumps(
            {
                "service": server.name,
                "user": self.headers.get("X-User-Id"),
                "role": self.headers.get("X-User-Roles"),
                "path": self.path,
            }
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Correlation-Id", self.headers.get("X-Correlation-Id", ""))
        self.end_headers()
        # The timeout test intentionally closes the connection before the reply.
        with suppress(ConnectionError):
            self.wfile.write(body)

    do_POST = do_PUT = do_PATCH = do_DELETE = do_GET


@contextmanager
def backend(name):
    with ThreadingHTTPServer((HOST, 0), Backend) as server:
        server.name = name
        server.calls = Counter()
        server.status = {}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class Gateway:
    def __init__(self, stack, directory):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.user = str(uuid4())
        self.directory = directory
        self.dynamic = directory / "dynamic"
        self.backends = {}
        consul_port = port()
        consul = stack.enter_context(
            process(
                [
                    os.environ["CONSUL_BIN"],
                    "agent",
                    "-dev",
                    "-bind=" + HOST,
                    "-client=" + HOST,
                    f"-http-port={consul_port}",
                    "-dns-port=-1",
                    "-grpc-port=-1",
                    "-grpc-tls-port=-1",
                    f"-serf-lan-port={port()}",
                    f"-serf-wan-port={port()}",
                    f"-server-port={port()}",
                ],
                directory,
            )
        )
        origin = f"http://{HOST}:{consul_port}"
        self.consul = ConsulClient(origin)

        def consul_ready():
            assert consul.poll() is None, (directory / "consul.log").read_text()[-1000:]
            return httpx.get(origin + "/v1/status/leader", trust_env=False).json()

        wait_for(consul_ready)
        self.shipments = []
        for service in ("auth", "matching", "shipment-event", "shipment-event", "escrow"):
            name = service + "-service"
            server = stack.enter_context(backend(name))
            self.backends[service] = server
            if service == "shipment-event":
                self.shipments.append(server)
            self.consul.register(
                {
                    "Name": name,
                    "ID": f"{name}-{server.server_port}",
                    "Address": HOST,
                    "Port": server.server_port,
                    "Tags": [
                        "freight.auth" if service == "auth" else "freight.gateway",
                        "traefik.enable=true",
                    ],
                    "Check": {
                        "HTTP": f"http://{HOST}:{server.server_port}/ready",
                        "Interval": "1s",
                    },
                }
            )
        self.start_edge(stack, origin)
        self.start_gateway(stack, consul_port)

    def start_edge(self, stack, origin):
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        jwk["kid"] = "test"
        keys = JwksCache("mock", fetch=lambda _: {"keys": [jwk]})
        app = create_app(
            Config("http://localhost/.well-known/jwks.json", origin), registrar=Mock(), keys=keys
        )
        self.resume_edge = threading.Event()
        self.resume_edge.set()
        self.verify_delay = 0

        async def edge(scope, receive, send):
            if scope.get("path") == "/verify" and not self.resume_edge.is_set():
                await asyncio.to_thread(self.resume_edge.wait, 5)
            if scope.get("path") == "/verify" and self.verify_delay:
                await asyncio.sleep(self.verify_delay)
            await app(scope, receive, send)

        edge_port = port()
        server = uvicorn.Server(
            uvicorn.Config(edge, host=HOST, port=edge_port, log_level="warning", access_log=False)
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(setattr, server, "should_exit", True)
        wait_for(lambda: server.started)
        self.edge_url = f"http://{HOST}:{edge_port}"
        with pytest.MonkeyPatch.context() as env:
            env.setenv("FREIGHT_GATEWAY_ROUTES", "1")
            registrar = make_registrar(Config("http://localhost/.well-known/jwks.json", origin))
        entry = registrar._services[0]
        entry.update(Address=HOST, Port=edge_port)
        entry["Check"]["HTTP"] = self.edge_url + "/ready"
        self.consul.register(entry)
        self.edge_record = entry

    @contextmanager
    def unhealthy_edge(self):
        with backend("unhealthy-edge") as replica:
            replica.status["/ready"] = 503
            record = {
                **self.edge_record,
                "ID": "edge-auth-unhealthy",
                "Port": replica.server_port,
                "Check": {
                    "HTTP": f"http://{HOST}:{replica.server_port}/ready",
                    "Interval": "1s",
                },
            }
            self.consul.register(record)
            try:

                def marked_critical():
                    checks = httpx.get(
                        self.consul.base_url + "/v1/health/checks/edge-auth", trust_env=False
                    ).json()
                    return any(
                        check["ServiceID"] == record["ID"] and check["Status"] == "critical"
                        for check in checks
                    )

                wait_for(marked_critical)
                # Allow a catalog refresh before exercising the registered replica.
                time.sleep(1.1)
                yield replica
            finally:
                self.consul.deregister(record["ID"])

    def start_gateway(self, stack, consul_port):
        directory = self.directory
        dynamic = self.dynamic
        shutil.copytree(ROOT / "infra/gateway/plugins-local", directory / "plugins-local")
        dynamic.mkdir()
        cert = directory / "cert.pem"
        key = directory / "key.pem"
        openssl = shutil.which("openssl") or r"C:\Program Files\Git\mingw64\bin\openssl.exe"
        subprocess.run(
            [
                openssl,
                "req",
                "-config",
                os.devnull,
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:" + HOST,
                "-keyout",
                key,
                "-out",
                cert,
            ],
            check=True,
            capture_output=True,
        )
        files = {source.name: source for source in (ROOT / "infra/gateway").glob("*.yml")}
        files["gateway-routes.yml"] = ROOT / "infra/compose/gateway-routes.yml"
        verifier = f"{HOST}:{port()}"
        self.verifier_url = "http://" + verifier
        for source in files.values():
            text = source.read_text()
            text = text.replace("127.0.0.1:8181", verifier)
            text = text.replace("/run/secrets/gateway_cert", cert.as_posix())
            text = text.replace("/run/secrets/gateway_key", key.as_posix())
            (dynamic / source.name).write_text(text)
        command = yaml.load(
            (ROOT / "infra/compose/gateway.yml").read_text(), Loader=yaml.BaseLoader
        )["services"]["traefik"]["command"]
        https_port = port()
        args = [os.environ["TRAEFIK_BIN"]]
        for arg in command:
            if arg.startswith("--entrypoints.web.") or arg.startswith("--ping"):
                continue
            arg = arg.replace("address=:443", f"address={HOST}:{https_port}")
            arg = arg.replace("127.0.0.1:8181", verifier)
            arg = arg.replace("consul:8500", f"{HOST}:{consul_port}")
            args.append(arg.replace("/etc/traefik/dynamic", str(dynamic)))
        self.traefik = stack.enter_context(process(args, directory))
        self.client = stack.enter_context(
            httpx.Client(
                base_url=f"https://{HOST}:{https_port}",
                trust_env=False,
                verify=ssl.create_default_context(cafile=str(cert)),
                timeout=5,
            )
        )

        def gateway_ready():
            assert self.traefik.poll() is None, (directory / "traefik.log").read_text()[-1500:]
            if self.client.get("/.well-known/jwks.json").status_code != 200:
                return False
            for path, expected in (
                ("users/me", "auth"),
                ("loads", "matching"),
                ("shipments/1", "shipment-event"),
                ("escrow", "escrow"),
            ):
                response = self.request("/api/v1/" + path)
                if (
                    response.status_code != 200
                    or response.json()["service"] != expected + "-service"
                ):
                    return False
            return True

        try:
            wait_for(gateway_ready)
        except pytest.fail.Exception:
            pytest.fail((directory / "traefik.log").read_text()[-1600:])

    def token(self, user=None, audience="freight-api"):
        now = int(time.time())
        return jwt.encode(
            {
                "sub": user or self.user,
                "roles": ["SHIPPER"],
                "aud": audience,
                "iss": "freight-auth",
                "iat": now,
                "exp": now + 900,
                "jti": str(uuid4()),
            },
            self.key,
            algorithm="RS256",
            headers={"kid": "test"},
        )

    def request(self, path, method="GET", *, token=None, headers=None, client=None):
        headers = dict(headers or {})
        if token is not False:
            headers["Authorization"] = "Bearer " + (token or self.token())
        return (client or self.client).request(method, path, headers=headers)


@contextmanager
def live_gateway():
    if not os.getenv("TRAEFIK_BIN") or not os.getenv("CONSUL_BIN"):
        pytest.skip("Requires TRAEFIK_BIN and CONSUL_BIN for live T12 checks")
    with TemporaryDirectory(prefix="freight-t12-") as directory, ExitStack() as stack:
        yield Gateway(stack, Path(directory))


@pytest.fixture(scope="module")
def gateway():
    with live_gateway() as instance:
        yield instance


@pytest.fixture
def isolated_gateway():
    # Traefik keeps breaker state per router. Fault tests need a fresh instance.
    with live_gateway() as instance:
        yield instance
