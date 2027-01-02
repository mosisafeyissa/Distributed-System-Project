"""T12 acceptance checks through a real HTTPS listener."""

import ssl
import time
from uuid import UUID, uuid4

import httpx
import pytest

pytestmark = pytest.mark.req("T12")
ROOT = "/api/v1/"
SENSITIVE = ["loads/1/award", "escrow/holds", "escrow/wallets/me/topups", "settlements/1/resolve"]


@pytest.mark.parametrize(
    ("prefix", "target"),
    [
        ("auth/logout", "auth"),
        ("users/me", "auth"),
        ("audit/auth", "auth"),
        ("loads", "matching"),
        ("bids", "matching"),
        ("audit/matching", "matching"),
        ("shipments/1", "shipment-event"),
        ("audit/shipments", "shipment-event"),
        ("escrow", "escrow"),
        ("settlements", "escrow"),
        ("reconciliation", "escrow"),
        ("audit/escrow", "escrow"),
    ],
)
def test_protected(gateway, prefix, target):
    path = ROOT + prefix
    method = "POST" if prefix == "auth/logout" else "GET"
    assert gateway.request(path, method, token=False).status_code == 401
    response = gateway.request(
        path,
        method,
        headers={
            "X-User-Id": str(uuid4()),
            "X-User-Roles": "ADMIN",
            "X-Correlation-Id": "t12",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "service": target + "-service",
        "user": gateway.user,
        "role": "SHIPPER",
        "path": path,
    }
    assert response.headers["X-Correlation-Id"] == "t12"


def test_public(gateway):
    for path, method in [
        ("/.well-known/jwks.json", "GET"),
        ("/.well-known/openid-configuration", "GET"),
        (ROOT + "auth/token", "POST"),
        (ROOT + "auth/refresh", "POST"),
    ]:
        response = gateway.request(path, method, token=False, headers={"X-User-Id": "spoof"})
        assert response.status_code == 200
        assert response.json()["service"] == "auth-service"
        assert response.json()["user"] is None
        UUID(response.headers["X-Correlation-Id"])


def test_private_boundary(gateway):
    for path in ("/health", "/ready", "/metrics", "/gateway/error/500", "/gateway/other"):
        assert httpx.get(gateway.verifier_url + path, trust_env=False).status_code == 404
    assert httpx.post(gateway.verifier_url + "/verify", trust_env=False).status_code == 404
    assert gateway.request("/internal/v1/holds", "POST").status_code == 404
    for path in (
        "/internal",
        "/internal/v1/holds",
        "/verify",
        "/health",
        "/metrics",
        "/gateway/correlation",
        "/gateway/error/429",
        "/gateway/error/504",
        "/gateway/error/404",
        "/degraded/shipments/1",
        ROOT + "loadsX",
    ):
        response = gateway.request(path, token=False)
        assert response.status_code == 404
        assert response.json()["error"] == "NOT_FOUND"
        UUID(response.headers["X-Correlation-Id"])
    for token in ("bad", gateway.token(audience="freight-internal")):
        response = gateway.request(ROOT + "loads", token=token)
        assert response.status_code == 401
        UUID(response.headers["X-Correlation-Id"])


@pytest.mark.parametrize("path", SENSITIVE)
def test_limit(gateway, path):
    token = gateway.token(user=str(uuid4()))
    for _ in range(10):
        response = gateway.request(ROOT + path, "POST", token=token)
        assert response.status_code == 200, response.text
    response = gateway.request(
        ROOT + path, "POST", token=token, headers={"X-User-Id": str(uuid4())}
    )
    assert response.status_code == 429
    UUID(response.headers["X-Correlation-Id"])
    second = gateway.token(str(uuid4()))
    assert gateway.request(ROOT + path, "POST", token=second).status_code == 200


def test_client_ip_and_reload(gateway):
    path = ROOT + "auth/token"
    active = gateway.dynamic / "rate-limit-active.yml"
    default = active.read_text()
    pid = gateway.traefik.pid
    count = gateway.backends["auth"].calls["POST", path]
    for _ in range(10 - count):
        assert gateway.request(path, "POST", token=False).status_code == 200
    assert gateway.request(path, "POST", token=False).status_code == 429
    with httpx.Client(
        base_url=gateway.client.base_url,
        transport=httpx.HTTPTransport(
            local_address="127.0.0.2",
            verify=ssl.create_default_context(cafile=str(gateway.directory / "cert.pem")),
        ),
    ) as other:
        assert gateway.request(path, "POST", token=False, client=other).status_code == 200

    def switch(text):
        tmp = gateway.directory / "rate-limit.tmp"
        tmp.write_text(text)
        tmp.replace(active)

    def wait_for_policy(profile, expected):
        start = time.monotonic()
        while time.monotonic() - start < 10:
            token = gateway.token(str(uuid4()))
            statuses = [
                gateway.request(ROOT + "loads/1/award", "POST", token=token).status_code
                for _ in range(11)
            ]
            if statuses == expected:
                print(f"{profile} reload: {time.monotonic() - start:.3f}s")
                assert gateway.traefik.pid == pid and gateway.traefik.poll() is None
                return
            assert set(statuses) <= {200, 429}
            time.sleep(0.2)
        pytest.fail(f"{profile} rate policy did not take effect")

    try:
        switch(default.replace("-default", "-loadtest"))
        wait_for_policy("loadtest", [200] * 11)
    finally:
        switch(default)
    wait_for_policy("default", [200] * 10 + [429])


@pytest.mark.parametrize(
    ("method", "attempts"),
    [
        ("GET", 2),
        ("POST", 1),
        ("PUT", 1),
        ("PATCH", 1),
        ("DELETE", 1),
    ],
)
def test_retry(isolated_gateway, method, attempts):
    backend = isolated_gateway.backends["matching"]
    path = ROOT + "loads/1"
    backend.status[path] = 503
    response = isolated_gateway.request(path, method)
    assert response.status_code == 503
    UUID(response.headers["X-Correlation-Id"])
    assert backend.calls[method, path] == attempts


def test_timeout(isolated_gateway):
    start = time.monotonic()
    response = isolated_gateway.request(ROOT + "settlements/slow")
    elapsed = time.monotonic() - start
    print(f"Timeout: {elapsed:.3f}s")
    assert response.status_code == 504
    assert 0.75 <= elapsed <= 1.2
    UUID(response.headers["X-Correlation-Id"])


def test_breaker(isolated_gateway):
    gateway = isolated_gateway
    path = ROOT + "reconciliation/run"
    backend = gateway.backends["escrow"]
    backend.status[path] = 500
    for _ in range(10):
        before = backend.calls["POST", path]
        response = gateway.request(path, "POST")
        if response.status_code == 503:
            assert backend.calls["POST", path] == before
            UUID(response.headers["X-Correlation-Id"])
            break
        assert response.status_code == 500
        time.sleep(0.15)
    else:
        pytest.fail("Circuit breaker never opened")
    del backend.status[path]
    start = time.monotonic()
    response = gateway.request(path, "POST")
    while response.status_code == 503:
        assert time.monotonic() - start < 6
        time.sleep(0.15)
        response = gateway.request(path, "POST")
    assert response.status_code == 200
    print(f"Breaker recovery: {time.monotonic() - start:.3f}s")
    assert backend.calls["POST", path] > before


def test_edge_helpers_skip_unhealthy_replica(gateway):
    with gateway.unhealthy_edge() as replica:
        for _ in range(3):
            assert gateway.request("/verify").status_code == 404
            assert gateway.request("/.well-known/jwks.json", token=False).status_code == 200
            assert gateway.request(ROOT + "users/me").status_code == 200
            assert gateway.request(ROOT + "loads", token=False).status_code == 401
        assert not replica.calls


def test_slow_shipment_exhausts_shared_deadline(isolated_gateway):
    gateway = isolated_gateway
    path = ROOT + "shipments/slow"
    start = time.monotonic()
    response = gateway.request(path, headers={"X-Correlation-Id": "slow-shipment"})
    elapsed = time.monotonic() - start
    print(f"Slow shipment: {elapsed:.3f}s")
    assert sum(server.calls["GET", path] for server in gateway.shipments) == 1
    assert 0.75 <= elapsed <= 1.2
    assert response.status_code == 504
    assert response.json()["error"] == "GATEWAY_TIMEOUT"
    assert "tracking" not in response.json()
    assert (
        response.json()["correlationId"] == response.headers["X-Correlation-Id"] == "slow-shipment"
    )


def test_degraded(gateway):
    path = ROOT + "shipments/1"
    for backend in gateway.shipments:
        backend.status[path] = 404
    assert gateway.request(path).status_code == 404
    for backend in gateway.shipments:
        backend.shutdown()
        backend.server_close()
    deadline = time.monotonic() + 10
    while gateway.request(path + "/history").status_code != 404:
        assert time.monotonic() < deadline
        time.sleep(0.2)
    start = time.monotonic()
    response = gateway.request(path)
    elapsed = time.monotonic() - start
    print(f"Offline tracking: {elapsed:.3f}s")
    assert response.status_code == 503, response.text
    assert response.json()["tracking"] == "DELAYED"
    assert elapsed < 1
    UUID(response.headers["X-Correlation-Id"])
    assert gateway.request(path, token=False).status_code == 401
    assert gateway.request(path + "/history").status_code == 404


def test_hung_forward_auth_does_not_bypass_verification(gateway):
    path = ROOT + "users/me"
    backend = gateway.backends["auth"]
    before = backend.calls["GET", path]
    gateway.resume_edge.clear()
    try:
        assert httpx.get(gateway.edge_url + "/ready", trust_env=False).status_code == 200
        start = time.monotonic()
        response = gateway.request(path, headers={"X-Correlation-Id": "stalled"})
        elapsed = time.monotonic() - start
        print(f"Verification deadline: {elapsed:.3f}s")
        assert response.status_code == 504
        assert elapsed < 0.95
        assert response.headers["X-Correlation-Id"] == "stalled"
        assert response.json()["correlationId"] == "stalled"
        assert backend.calls["GET", path] == before
    finally:
        gateway.resume_edge.set()
    assert gateway.request(path).status_code == 200
    assert backend.calls["GET", path] == before + 1


def test_verification_and_backend_share_the_deadline(isolated_gateway):
    gateway = isolated_gateway
    gateway.verify_delay = 0.25
    path = ROOT + "loads/budget"
    start = time.monotonic()
    response = gateway.request(path)
    elapsed = time.monotonic() - start
    print(f"Shared deadline: {elapsed:.3f}s")
    assert response.status_code == 504
    assert 0.75 <= elapsed < 0.95
    assert gateway.backends["matching"].calls["GET", path] == 1
    assert response.json()["correlationId"] == response.headers["X-Correlation-Id"]
    UUID(response.headers["X-Correlation-Id"])
