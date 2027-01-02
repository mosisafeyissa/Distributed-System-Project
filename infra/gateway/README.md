# T12 Gateway

Load `infra/compose/gateway.yml` after `docker-compose.yml`, `auth-migrate.yml`
and `auth.yml`. Use `FREIGHT_LAB_STUBS=0`. The overlay mounts the T12 routing
table into the read-only dynamic directory and disables the legacy Auth
routers. Use this overlay separately from the T05 profile and smoke overlays.

The Consul catalog accepts passing public services tagged `freight.auth` or
`freight.gateway` with `traefik.enable=true` and port 8000. Register domain
backends as `matching-service`, `shipment-event-service` and `escrow-service`.
The internal listeners use port 9000 without Traefik tags. The overlay's
default rule cannot match a request. The explicit routes own the public paths.

## Request handling

A1 token issuance, A2 refresh, A4 JWKS and A10 discovery use the public
chain. It strips incoming identity headers and obtains a correlation ID
from Edge Auth. All other API routes use ForwardAuth, including logout
and profile. The backend verifies credentials and enforces its own roles.
Unknown and internal paths return 404 through the private Edge Auth error
handler. The HTTPS gateway forwards correlation IDs to the backend, which
must echo them in its responses.

The default policy allows 10 requests per minute with a burst of 10 on
each sensitive router. A1 uses the peer IP. M8 award, E1 holds, E5 topups
and E9 resolve use the verified user ID. Each protected router also has
a general per-user ceiling of 1,000 requests per second. The general
ceiling and circuit breaker settings are initial lab values. The breaker
opens when the recent 5xx fraction exceeds 50%. The pinned Traefik build
rejects `RequestThreshold()`, so a single failure can open a quiet router.

Only GET uses the retry middleware, with two total attempts for 502/503
and eligible network errors. The local Traefik deadline middleware shares
800 ms across verification, retry delays and upstream calls. It cancels
the request context and returns a correlated 504 if the deadline expires
before response headers are committed. The middleware runs from the
read-only `/plugins-local` mount.

T12 uses the private listener on `127.0.0.1:8181` inside Traefik for
verification, correlation, 404 responses, gateway errors and degraded
tracking. Only these GET handlers are routed to passing Edge Auth replicas
from Consul. The listener is unpublished and the public routers return 404
for these paths. Each call has a 200 ms dial timeout and a 350 ms response
header limit within the shared budget. A stalled verification fails closed
before the backend is called. A passing readiness probe can still miss a
stalled request. The T05 overlay continues to use Docker DNS.

S2 uses an error handler for transport failures and an authenticated
lower-priority fallback for when Consul removes the last shipment replica.
The latter forwards the shipment ID to `/degraded/shipments/{id}`. The
response is 503 with tracking `DELAYED`. A registered shipment replica
that takes longer than the remaining request budget causes Traefik to return
a correlated 504 `GATEWAY_TIMEOUT`. The deadline cancels the request, leaving no time
for a second call to Edge Auth. The error handler can still produce
`DELAYED` for transport failures received before that deadline. Shipment
history and ordinary domain responses such as 404 keep their own behavior.

## Switching rate profiles

In the trusted load-test environment, change both references in
`rate-limit-active.yml` from `-default` to `-loadtest` in one atomic file
replacement in the host directory. Restore the default file after testing.
Traefik watches the directory and reloads without a restart. The test suite
modifies a temporary copy.

## Testing without domain services

Install the Edge Auth test dependencies and PyYAML. Set `TRAEFIK_BIN` and
`CONSUL_BIN` to absolute paths for Traefik 3.7.14 and Consul 1.20.6. OpenSSL
is required for a temporary HTTPS certificate. Run from the repository root.

```sh
python -m pip install -r services/edge-auth/requirements-test.txt PyYAML==6.0.3
python -m pytest -q -s tests/gateway
```

The live suite starts both binaries on loopback, runs Edge Auth with
generated signing keys and registers disposable backends in Consul. It
tests routing, rate limits, retries, timeouts, the circuit breaker and
shipment outages. Without the binaries, pytest runs the configuration
checks and skips the live cases. The gateway CI job installs both binaries
and verifies their release checksums. The full Flow A demonstration requires
the actual domain services and the demo script.

For real Auth grants on a trusted Linux host, install the Auth requirements
and run `python -u scripts/gateway_smoke.py`. This starts a fresh Compose
project and measures both grants without retrying failed requests. The
runner enables `FREIGHT_AUTH_TIMINGS` to record worker startup, credential
verification, signing-key lookup and signing in milliseconds. It prints
only stage names, worker IDs and durations. It stops the project and retains
its volumes. The gateway workflow runs this check separately from the stub
suite.
