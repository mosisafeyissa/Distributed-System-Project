"""Check the T12 routing boundary even when the live binaries are absent."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "infra/compose"
GATEWAY = ROOT / "infra/gateway"


@pytest.mark.req("T12")
def test_router_scope():
    config = yaml.safe_load((COMPOSE / "gateway-routes.yml").read_text())["http"]
    routers = config["routers"]
    assert routers["internal"]["priority"] > max(
        router["priority"] for name, router in routers.items() if name != "internal"
    )
    for name, router in routers.items():
        assert router["middlewares"][0] == "deadline"
        chain = router["middlewares"][1:]
        assert router["entryPoints"] == ["websecure"]
        if name in {"internal", "unknown"}:
            assert chain == ["not-found"]
        elif name in {"token", "refresh", "discovery"}:
            assert chain[:2] == ["public-headers", "correlation"]
        else:
            assert chain[:2] == ["gateway-errors", "verify-user"]
            assert "per-user" in chain
        is_read = router["rule"].startswith("Method(`GET`)") and name != "tracking-offline"
        assert ("retry-get" in chain) == is_read

    assert routers["tracking-offline"]["priority"] < routers["tracking"]["priority"]
    assert routers["tracking-offline"]["rule"] == routers["tracking"]["rule"]
    assert routers["tracking-offline"]["middlewares"][-1] == "degraded-path"


@pytest.mark.req("T12")
def test_edge_helpers_use_private_listener():
    config = yaml.safe_load((COMPOSE / "gateway-routes.yml").read_text())["http"]
    private = "http://127.0.0.1:8181"
    for name, path in (
        ("verify-user", "/verify"),
        ("not-found", "/gateway/error/404"),
        ("correlation", "/gateway/correlation"),
    ):
        assert config["middlewares"][name]["forwardAuth"]["address"] == private + path
    errors = config["services"]["gateway-errors"]["loadBalancer"]
    assert errors["servers"] == [{"url": private}]
    assert errors["serversTransport"] == "verify"
    assert config["serversTransports"]["verify"]["forwardingTimeouts"] == {
        "dialTimeout": "200ms",
        "responseHeaderTimeout": "350ms",
    }


@pytest.mark.req("T12")
def test_gateway_overlay_isolated_from_lab():
    overlay = yaml.load((COMPOSE / "gateway.yml").read_text(), Loader=yaml.BaseLoader)["services"]
    assert overlay["auth-service"]["environment"]["FREIGHT_GATEWAY_ROUTES"] == "1"
    command = overlay["traefik"]["command"]
    assert "--entrypoints.verifier.address=127.0.0.1:8181" in command
    assert overlay["edge-auth"]["environment"]["FREIGHT_GATEWAY_ROUTES"] == "1"
    assert "--providers.consulcatalog.strictchecks=passing" in command
    assert "--providers.consulcatalog.exposedbydefault=false" in command
    assert not any("freight.lab-stub" in arg for arg in command)
    assert "--serversTransport.forwardingTimeouts.responseHeaderTimeout=800ms" in command
    assert yaml.safe_load((GATEWAY / "gateway-routes.yml").read_text()) is None
    assert "gateway-routes.yml" not in (COMPOSE / "docker-compose.yml").read_text()
