import socket
from functools import partial
from unittest.mock import Mock

import pytest
from freight_auth import server
from freight_platform.lifecycle import SharedShutdownState


@pytest.mark.req("T04")
def test_public_registration_is_scoped():
    record = server.registration("replica", "172.18.0.2")
    assert record["ID"] == "auth-service-replica" and record["Port"] == 8000
    assert record["Check"] == {
        "HTTP": "http://172.18.0.2:8000/ready",
        "Interval": "2s",
        "Timeout": "500ms",
        "DeregisterCriticalServiceAfter": "30s",
    }
    tags = record["Tags"]
    assert "freight.auth" in tags and "freight.lab-stub" not in tags
    assert not any("PathPrefix" in tag or "forwardAuth" in tag for tag in tags)
    assert sum("sensitive-default@file" in tag for tag in tags) == 1


@pytest.mark.req("T12")
def test_gateway_mode_registers_only_the_backend(monkeypatch):
    monkeypatch.setenv("FREIGHT_GATEWAY_ROUTES", "1")
    tags = server.registration("replica", "172.18.0.2")["Tags"]
    assert "freight.auth" in tags and "traefik.enable=true" in tags
    assert not any("routers." in tag for tag in tags)


@pytest.mark.req("T04")
def test_consul_recovery_and_shutdown(monkeypatch, tmp_path):
    calls = []
    flag = tmp_path / "shutdown"
    shutdown = SharedShutdownState(flag)
    worker = SharedShutdownState(flag)
    assert not worker.is_shutting_down
    registrar = Mock()
    registrar.start.side_effect = lambda: calls.append("start")

    def deregister(**kwargs):
        assert kwargs["deregister"] and worker.is_shutting_down
        calls.append("deregister")
        return {}

    registrar.stop.side_effect = deregister
    process = Mock()
    process.poll.return_value = None
    process.returncode = 0
    process.terminate.side_effect = lambda: calls.append("terminate")
    stop = server.Event()
    stop.set()
    monkeypatch.setattr(
        server, "build_role_lifecycle", partial(server.build_role_lifecycle, sleep=calls.append)
    )
    assert server.supervise(registrar, shutdown, process, stop) == 0
    assert calls == ["start", "deregister", 5.0, "terminate"]
    process.wait.assert_called_once_with(timeout=32)


@pytest.mark.req("T04")
@pytest.mark.parametrize("failures", [1, 2, 3])
def test_dns_retry_is_bounded(monkeypatch, failures):
    lookup = Mock(side_effect=[socket.gaierror(socket.EAI_AGAIN)] * failures + ["172.18.0.2"])
    sleep = Mock()
    monkeypatch.setattr(server.socket, "gethostbyname", lookup)
    monkeypatch.setattr(server.time, "sleep", sleep)
    if failures == 3:
        with pytest.raises(socket.gaierror):
            server.resolve_address("replica")
    else:
        assert server.resolve_address("replica") == "172.18.0.2"
    assert lookup.call_count == min(failures + 1, 3)
    assert sleep.call_count == min(failures, 2)
