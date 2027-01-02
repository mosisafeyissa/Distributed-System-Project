"""T03 contract checks. Set FREIGHT_TEST_PROJECT=freight-t03 for the isolated live stack."""

import json
import os
import ssl
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "infra/compose/docker-compose.yml"
PROJECT = os.getenv("FREIGHT_TEST_PROJECT", "")
LIVE = pytest.mark.skipif(
    PROJECT != "freight-t03" and not PROJECT.startswith("freight-t03-smoke-"),
    reason="Requires an isolated freight-t03 Compose project",
)


def compose(*args, stdin=None):
    return subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            PROJECT or "freight-t03",
            "-f",
            COMPOSE,
            "--profile",
            "core",
            *args,
        ],
        cwd=ROOT,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    ).stdout


@pytest.mark.req("T03")
def test_core_profile():
    services = json.loads(compose("config", "--format", "json"))["services"]
    for name in ("matching", "events", "ledger", "auth"):
        db = services[f"{name}-db"]
        assert db["environment"]["POSTGRES_DB"] == f"{name}_db"
        assert db["environment"]["POSTGRES_PASSWORD_FILE"] == f"/run/secrets/{name}_password"
        assert db["secrets"][0]["source"] == f"{name}_password"
        job = services[f"{name}-migrate"]
        assert job["depends_on"][f"{name}-db"]["condition"] == "service_healthy"
        if name != "auth":
            assert services["stub"]["depends_on"][f"{name}-migrate"]["condition"] == (
                "service_completed_successfully"
            )
    edge = services["edge-auth"]
    assert edge["scale"] == 2
    assert not edge.get("depends_on") and not edge.get("secrets")
    assert services["stub"]["environment"]["FREIGHT_ENV"] == "lab"
    assert "prometheus" not in services
    assert services["stub"]["scale"] == 3
    assert {s for s in services if services[s].get("ports")} == {"traefik"}
    assert {p["target"] for p in services["traefik"]["ports"]} == {80, 443}
    assert all(p["host_ip"] == "127.0.0.1" for p in services["traefik"]["ports"])
    assert "docker.sock" not in json.dumps(services)


@pytest.mark.req("LLD-8.1")
def test_broker_contract():
    definitions = json.loads((COMPOSE.parent / "definitions.json").read_text())
    assert {x["name"] for x in definitions["exchanges"]} == {
        "matching.events",
        "shipment.events",
        "escrow.events",
        "dlx.events",
    }
    assert all(x["type"] == "topic" and x["durable"] for x in definitions["exchanges"])
    queues = {q["name"]: q for q in definitions["queues"]}
    main = {"matching.q.in", "shipment-event.q.in", "shipment-event.q.projector", "escrow.q.in"}
    assert set(queues) == {q + suffix for q in main for suffix in ("", ".retry", ".dlq")}
    for name in main:
        assert queues[name]["durable"]
        assert queues[name]["arguments"] == {
            "x-queue-type": "quorum",
            "x-dead-letter-exchange": "dlx.events",
            "x-dead-letter-routing-key": name,
        }
        retry = queues[name + ".retry"]["arguments"]
        assert retry["x-message-ttl"] == 2000
        assert retry["x-dead-letter-exchange"] == ""
        assert retry["x-dead-letter-routing-key"] == name
    bindings = {(b["source"], b["routing_key"], b["destination"]) for b in definitions["bindings"]}
    assert bindings == {
        ("escrow.events", "escrow.refunded", "matching.q.in"),
        ("matching.events", "load.matched", "shipment-event.q.in"),
        ("escrow.events", "escrow.released", "shipment-event.q.in"),
        ("escrow.events", "escrow.refunded", "shipment-event.q.in"),
        ("shipment.events", "shipment.milestone.recorded", "shipment-event.q.projector"),
        ("matching.events", "load.matched", "escrow.q.in"),
        ("matching.events", "load.cancelled", "escrow.q.in"),
        ("shipment.events", "delivery.*", "escrow.q.in"),
        *(("dlx.events", name, name + ".dlq") for name in main),
    }


def in_network(code, stdin=None):
    return json.loads(compose("exec", "-T", "stub", "python", "-c", code, stdin=stdin))


def _format_consul_diagnostics(snapshot):
    lines = []
    for name in ("stub", "stub-internal"):
        entries = snapshot.get(name, [])
        lines.append(f"{name} ({len(entries)} registered):")
        if not entries:
            lines.append("  <none>")
            continue
        for entry in entries:
            service = entry.get("Service", {})
            checks = [
                f"{check.get('CheckID', '?')}={check.get('Status', '?')}"
                for check in entry.get("Checks", [])
            ]
            lines.append(
                f"  id={service.get('ID')} address={service.get('Address')} "
                f"port={service.get('Port')} tags={service.get('Tags')} "
                f"checks=[{', '.join(checks)}]"
            )
    return "\n".join(lines)


def wait_for_consul_services(
    fetch_passing,
    fetch_snapshot,
    *,
    expected=3,
    timeout=45.0,
    interval=0.5,
):
    """Poll Consul until exactly ``expected`` public and internal instances pass checks.

    ``timeout`` is approximate because each poll call uses its own subprocess/HTTP timeout.
    """
    deadline = time.monotonic() + timeout
    last_public = []
    last_internal = []
    last_error = None
    while True:
        try:
            public, internal = fetch_passing()
            last_public, last_internal = public, internal
            last_error = None
            if len(public) == expected and len(internal) == expected:
                return public, internal
        # OSError covers urllib URLError/HTTPError, ConnectionError, and TimeoutError.
        except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
            last_error = exc
        if time.monotonic() >= deadline:
            break
        time.sleep(interval)
    details = [
        f"Timed out after ~{timeout:.1f}s waiting for exactly {expected} passing stub and "
        f"{expected} passing stub-internal Consul registrations "
        f"(last passing counts: stub={len(last_public)}, stub-internal={len(last_internal)})"
    ]
    if last_error is not None:
        details.append(f"Last error: {last_error}")
    try:
        details.append(_format_consul_diagnostics(fetch_snapshot()))
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        details.append(f"Failed to fetch Consul diagnostics: {exc}")
    pytest.fail("\n".join(details))


def test_wait_for_consul_services_polls_until_converged():
    attempts = [
        ([], []),
        ([{"ID": "stub-1"}], [{"ID": "stub-internal-1"}]),
        (
            [{"ID": f"stub-{i}"} for i in range(3)],
            [{"ID": f"stub-internal-{i}"} for i in range(3)],
        ),
    ]
    calls = 0

    def fetch_passing():
        nonlocal calls
        result = attempts[calls]
        calls += 1
        return result

    public, internal = wait_for_consul_services(
        fetch_passing,
        lambda: pytest.fail("snapshot should not be called on success"),
        timeout=1.0,
        interval=0.0,
    )
    assert calls == 3
    assert len(public) == len(internal) == 3


def test_wait_for_consul_services_reports_diagnostics_on_timeout():
    snapshot = {
        "stub": [
            {
                "Service": {
                    "ID": "stub-a",
                    "Address": "172.18.0.10",
                    "Port": 8000,
                    "Tags": ["traefik.enable=true"],
                },
                "Checks": [{"CheckID": "service:stub-a", "Status": "critical"}],
            }
        ],
        "stub-internal": [],
    }
    with pytest.raises(pytest.fail.Exception) as exc_info:
        wait_for_consul_services(
            lambda: ([], []),
            lambda: snapshot,
            timeout=0.0,
            interval=0.0,
        )
    message = str(exc_info.value)
    assert "stub=0, stub-internal=0" in message
    assert "id=stub-a" in message
    assert "address=172.18.0.10" in message
    assert "port=8000" in message
    assert "tags=['traefik.enable=true']" in message
    assert "service:stub-a=critical" in message
    assert "stub-internal (0 registered):" in message


def test_wait_for_consul_services_retries_transient_errors():
    calls = 0

    def fetch_passing():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("connection refused")
        return (
            [{"ID": f"stub-{i}"} for i in range(3)],
            [{"ID": f"stub-internal-{i}"} for i in range(3)],
        )

    public, internal = wait_for_consul_services(
        fetch_passing,
        lambda: pytest.fail("snapshot should not be called on success"),
        timeout=1.0,
        interval=0.0,
    )
    assert calls == 2
    assert len(public) == len(internal) == 3


def test_wait_for_consul_services_does_not_swallow_value_error():
    def fetch_passing():
        raise ValueError("unexpected unpack error")

    with pytest.raises(ValueError, match="unexpected unpack error"):
        wait_for_consul_services(
            fetch_passing,
            lambda: pytest.fail("snapshot should not be called on programming error"),
            timeout=1.0,
            interval=0.0,
        )


@LIVE
@pytest.mark.req("LLD-8.6")
def test_consul_and_gateway():
    def fetch_passing():
        return in_network("""
import json
from urllib.request import urlopen
def passing(name):
    url = f"http://consul:8500/v1/health/service/{name}?passing=true"
    return [item["Service"] for item in json.load(urlopen(url, timeout=3))]
print(json.dumps([passing("stub"), passing("stub-internal")]))
""")

    def fetch_snapshot():
        return in_network("""
import json
from urllib.request import urlopen
def entries(name):
    url = f"http://consul:8500/v1/health/service/{name}"
    return json.load(urlopen(url, timeout=3))
print(json.dumps({"stub": entries("stub"), "stub-internal": entries("stub-internal")}))
""")

    public, internal = wait_for_consul_services(fetch_passing, fetch_snapshot)
    assert len(public) == len(internal) == 3
    compose(
        "exec",
        "-T",
        "stub",
        "python",
        "-c",
        """
import json, sys
from urllib.error import HTTPError
from urllib.request import urlopen
for service in json.load(sys.stdin):
    ready = json.load(urlopen(f"http://{service['Address']}:9000/ready", timeout=3))
    assert ready["status"] == "ready"
    assert ready["VERSION"] and ready["CONFIG_VERSION"] and ready["instance"]
    try:
        urlopen(f"http://{service['Address']}:9000/internal/v1/holds", timeout=3)
    except HTTPError as err:
        assert err.code == 401
    else:
        raise AssertionError("internal listener must reject unauthenticated requests")
try:
    urlopen("http://edge-auth:8000/verify", timeout=3)
except HTTPError as error:
    assert error.code == 401 and json.load(error)["error"] == "INVALID_TOKEN"
    assert "X-User-Roles" not in error.headers and error.headers["X-Correlation-Id"]
else:
    raise AssertionError("edge-auth accepted an unauthenticated request")
""",
        stdin=json.dumps(internal),
    )
    assert {s["Address"] for s in public} == {s["Address"] for s in internal}
    assert all(s["Port"] == 8000 and "traefik.enable=true" in s["Tags"] for s in public)
    assert all(s["Port"] == 9000 and not s["Tags"] for s in internal)
    port = os.getenv("FREIGHT_HTTPS_PORT", "443")
    base = f"https://127.0.0.1:{port}"
    tls = ssl.create_default_context(cafile=str(ROOT / "run/secrets/gateway.pem"))
    instances = set()
    for prefix in (
        "loads",
        "shipments",
        "escrow",
        "bids",
        "settlements",
        "reconciliation",
        "audit/matching",
        "audit/shipments",
        "audit/escrow",
    ):
        with urlopen(f"{base}/_lab/api/v1/{prefix}", context=tls, timeout=4) as response:
            result = json.load(response)
            assert result["stub"] and result["port"] == 8000
            instances.add(result["instance"])
    assert instances == {s["ID"].removeprefix("stub-") for s in public}
    for path in ("/internal/v1/holds", "/api/v1/loads", "/api/v1/escrow", "/verify"):
        with pytest.raises(HTTPError) as error:
            urlopen(base + path, context=tls, timeout=3)
        assert error.value.code == 404
    for line in compose("ps", "--format", "json").splitlines():
        container = json.loads(line)
        ports = container.get("Publishers") or []
        allowed = {
            "traefik": (80, 443),
            "grafana": (3000,),
            "prometheus": (9090,),
            "consul": (8500,),
        }
        for port in ports:
            if port["PublishedPort"]:
                assert port["TargetPort"] in allowed[container["Service"]]
                assert port["URL"] == "127.0.0.1"


@LIVE
@pytest.mark.req("LLD-8.9")
def test_redis():
    assert compose("exec", "-T", "redis", "redis-cli", "config", "get", "maxmemory").split() == [
        "maxmemory",
        "67108864",
    ]
    assert "allkeys-lru" in compose(
        "exec", "-T", "redis", "redis-cli", "config", "get", "maxmemory-policy"
    )


@LIVE
@pytest.mark.req("T03")
def test_databases():
    for name in ("matching", "events", "ledger", "auth"):
        result = compose(
            "exec",
            "-T",
            name + "-db",
            "psql",
            "-U",
            "postgres",
            "-d",
            name + "_db",
            "-Atc",
            "SELECT current_database()",
        )
        assert result.strip() == name + "_db"
        role = compose(
            "exec",
            "-T",
            name + "-db",
            "psql",
            "-U",
            "postgres",
            "-d",
            name + "_db",
            "-Atc",
            "SELECT rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR "
            "rolreplication OR rolbypassrls) AND pg_has_role(oid, 'pg_monitor', 'member') "
            "FROM pg_roles WHERE rolname='freight_monitor'",
        )
        assert role.strip() == "t"


def broker_request(code):
    password = (ROOT / "run/secrets/rabbitmq.secret").read_text().strip()
    return in_network(
        """
import base64, json, sys, time, uuid
from urllib.request import Request, urlopen
auth = base64.b64encode(("freight:" + sys.stdin.read()).encode()).decode()
def request(path, payload=None):
    data = json.dumps(payload).encode() if payload else None
    headers = {"Authorization": "Basic " + auth, "Content-Type": "application/json"}
    url = "http://rabbitmq:15672/api/" + path
    with urlopen(Request(url, data, headers), timeout=5) as response:
        return json.load(response)
"""
        + code,
        password,
    )


@LIVE
@pytest.mark.req("LLD-8.1")
def test_broker_restart_and_retry():
    expected = json.loads((COMPOSE.parent / "definitions.json").read_text())
    for stage in ("before", "after"):
        if stage == "after":
            compose("restart", "rabbitmq")
        deadline = time.monotonic() + 120
        while True:
            try:
                state = broker_request("""
print(json.dumps({key: request(key + "/%2F") for key in ("queues", "bindings", "exchanges")}))
""")
                break
            except subprocess.CalledProcessError as error:
                if (
                    stage == "before"
                    or time.monotonic() >= deadline
                    or "HTTP Error 4" in error.stderr
                ):
                    pytest.fail(error.stderr)
                time.sleep(1)
        for key in ("queues", "bindings", "exchanges"):
            for item in expected[key]:
                assert any(
                    all(actual.get(k) == v for k, v in item.items()) for actual in state[key]
                ), (stage, key, item)
    elapsed = broker_request("""
token = uuid.uuid4().hex
start = time.monotonic()
result = request("exchanges/%2F/amq.default/publish", {
    "properties": {}, "routing_key": "matching.q.in.retry",
    "payload": token, "payload_encoding": "string",
})
assert result["routed"]
while time.monotonic() - start < 10:
    messages = request("queues/%2F/matching.q.in/get", {
        "count": 1, "ackmode": "ack_requeue_false", "encoding": "auto"
    })
    if messages:
        assert messages[0]["payload"] == token
        print(time.monotonic() - start)
        break
    time.sleep(0.1)
else:
    raise AssertionError("Retry did not return to matching.q.in")
""")
    assert 2 <= elapsed < 10
    print(f"Retry returned in {elapsed:.3f} s")
