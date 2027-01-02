"""Cold T12 Auth grants through the real gateway in an isolated Linux Compose project."""

import json
import os
import sys
import time
from uuid import uuid4

import auth_smoke as lab
from edge_smoke import wait_for_keys, wait_for_pair

STAGES = {
    "worker_startup",
    "password_verification",
    "client_verification",
    "signing_key",
    "signing",
}


def timings():
    observed = set()
    for line in lab.compose("logs", "--no-color", "--no-log-prefix", "auth-service").splitlines():
        if not line.startswith('{"authStage":'):
            continue
        event = json.loads(line)
        stage = event["authStage"]
        if stage in STAGES:
            observed.add(stage)
            print(f"{stage} worker={event['worker']} elapsed={event['elapsedMs']:.3f}ms")
    return observed


def grants():
    verifiers = lab.verifiers(lab.ORIGIN)
    responses = {}
    failures = []
    for name, service, audience in (
        ("shipper", False, "freight-api"),
        ("matching-service", True, "freight-internal"),
    ):
        payload = lab.grant(name, service=service)
        start = time.monotonic()
        status, body, _ = lab.request(lab.TOKEN, payload)
        print(f"{payload['grant_type']} status={status} elapsed={time.monotonic() - start:.3f}s")
        if status != 200:
            failures.append(payload["grant_type"])
            continue
        verifiers[audience].verify(body["accessToken"])
        responses[audience] = body
    assert not failures, f"Cold grant failure: {failures}"
    return responses


def check_routes(tokens):
    user = tokens["freight-api"]
    service = tokens["freight-internal"]["accessToken"]
    wait_for_keys(user["accessToken"])
    for path, body in ((lab.PROFILE, None), (lab.LOGOUT, {})):
        for token in (None, service):
            assert lab.request(path, body, token)[0] == 401
    assert lab.request(lab.PROFILE, token=user["accessToken"])[0] == 200
    assert lab.request("/internal/v1/holds")[0] == 404
    assert lab.request("/verify")[0] == 404
    status, refreshed, _ = lab.request(lab.REFRESH, {"refreshToken": user["refreshToken"]})
    assert status == 200
    body = {"refreshToken": refreshed["refreshToken"]}
    assert (
        lab.request(lab.LOGOUT, body, refreshed["accessToken"], {"Idempotency-Key": str(uuid4())})[
            0
        ]
        == 204
    )
    assert lab.request(lab.REFRESH, body)[0] == 401
    print("Profile, logout, refresh and private route boundary: PASS")


def main():
    os.chdir(lab.ROOT)
    os.umask(0o077)
    os.environ.update(
        FREIGHT_ENV="lab",
        FREIGHT_LAB_STUBS="0",
        FREIGHT_AUTH_TIMINGS="1",
        FREIGHT_HTTP_PORT="28080",
        FREIGHT_HTTPS_PORT="28443",
        AUTH_PUBLIC_ORIGIN=lab.ORIGIN,
        AUTH_UID=str(os.getuid()),
        AUTH_GID=str(os.getgid()),
    )
    lab.PROJECT = "freight-t12-" + uuid4().hex[:8]
    lab.COMPOSE[lab.COMPOSE.index("-p") + 1] = lab.PROJECT
    lab.COMPOSE.extend(["-f", "infra/compose/gateway.yml"])
    lab.run(sys.executable, "scripts/prepare_core.py")
    lab.run(sys.executable, "scripts/prepare_auth.py")
    try:
        lab.compose("build", "auth-schema", "edge-auth")
        lab.compose(
            "up", "-d", "--wait", "--wait-timeout", "120", "auth-service", "edge-auth", "traefik"
        )
        lab.wait_ready()
        wait_for_pair()
        lab.seed()
        try:
            tokens = grants()
        finally:
            observed = timings()
        assert STAGES <= observed, f"Missing timings: {STAGES - observed}"
        check_routes(tokens)
    finally:
        lab.compose("down")


if __name__ == "__main__":
    main()
