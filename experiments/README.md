# T18 Experiment Harness (`experiments/`)

Reusable tooling for Sprint 2 performance and resilience experiments (`Exp-E1`–`Exp-E6`), version-consistency verification (**NFR-21**), and sequential rolling restarts (**NFR-22**).

## Prerequisites

- **Python 3.12** (standard library only; no extra pip packages required for harness scripts)
- **Bash** (Linux / Codespaces / CI)
- **k6** (for executing `exp_e1.js` and future experiment scripts)
- **curl** (for Prometheus range exports and Consul health checks)
- **Docker** (optional for remote/second-machine runs; required for `docker stats`, resource limits, container logs, and `rolling_restart.sh`)

## Experiment Availability

Only real, backed experiments are registered in `experiments/run.sh`. Missing upstream dependencies fail fast with exit code `2` instead of running placeholder scripts.

| ID | Description | Status | Blocker / Notes |
|---|---|---|---|
| **E1** (`Exp-E1`) | Matching `M2` open-loads list (`GET /api/v1/loads`) with `POLICY_CACHE_ENABLED` on vs. off | **Runnable** | Requires running Auth + Matching + Gateway (`TARGET_URL`, `AUTH_TOKEN`, `READY_URLS`). DB query count and Redis cache hit ratio are **not** yet exported by Matching metrics. |
| **E2** (`Exp-E2`) | Matching scaling (1, 2, 3 replicas) | **Blocked** | Requires `T14` (load/bid generators) and `T15` (per-container CPU limits). |
| **E3** (`Exp-E3`) | 150 ms notifier inline vs. broker projector | **Blocked** | Requires `T07` (Shipment-event service) and `T14` (milestone generator). |
| **E4** (`Exp-E4`) | Escrow latency & breaker | **Blocked** | Requires `T08` (`I1`), `T24` (`ServiceClient`), `T06` M8 (award), and `T15` (Toxiproxy `faults` profile). |
| **E5** (`Exp-E5`) | Fault-injection suite | **Blocked** | Requires `T14`, `T15`, `T07`, `T08`/`T09`, and `T24`. |
| **E6** (`Exp-E6`) | 200 duplicate release triggers | **Blocked** | Requires `T09` (Escrow settlement) and `T07` (`delivery.confirmed`). |
| **E7** (`Exp-E7`) | *Provisional* (Sprint Plan v0.3 §11 Open Question 1) | **Unconfirmed** | Not defined in LLD v0.2. Rolling restart (**NFR-22**) is implemented as `experiments/rolling_restart.sh`. |

## Running an Experiment

```bash
export TARGET_URL="https://127.0.0.1:443"
export INSECURE_TLS=1                               # required for self-signed lab gateway certs
export READY_URLS="http://127.0.0.1:8001/ready,http://127.0.0.1:8002/ready"
export AUTH_TOKEN="<jwt-for-shipper-truck-owner-broker-or-finance>"
export PROMETHEUS_URL="http://127.0.0.1:19090"      # optional
export LOG_CONTAINERS="matching-1,matching-2,traefik-1"  # optional
export LOG_LINES=200                                # default: 200

bash experiments/run.sh E1 run-1
```

Re-running the same `<exp>` and `<run>` fails immediately without overwriting existing files. Use a new run ID (e.g., `run-2`, `run-3`) to repeat runs.

### Second-Machine Load Generator

Set `TARGET_URL`, `READY_URLS`, and (optionally) `PROMETHEUS_URL` to the host running the platform stack. `docker stats` and container logs are skipped automatically when `docker` is unavailable or `LOG_CONTAINERS` is unset.

## Configuration Switches

The harness **records** configuration explicitly and does **not** silently mutate shared Compose or gateway files:

- **Cache (`POLICY_CACHE_ENABLED`):** Configured on the Matching service environment (`true` / `false`). Pass the same value in your shell so `metadata.json` records it accurately.
- **Rate-limit mode:** `run.sh` reads `infra/gateway/rate-limit-active.yml` (read-only) and records `default`, `loadtest`, or `unknown`. To switch Traefik's active profile, explicitly perform the atomic file replacement documented in `infra/gateway/README.md`.
- **Notifier mode / `faults` profile:** Not yet implemented in the repository (`T07` / `T15`).

## Result Directory Structure

Each run writes to `results/<exp>/<run>/`:

- `metadata.json` — UTC timestamps, `experiment`, `run`, `status`, `failure_stage`, `dry_run`, `target_url`, `profile`, `version`, `config_version`, `cache_enabled`, `rate_limit_mode`, `log_lines`, `ready_urls`.
- `versions.json` — Verified readiness payload summary (or `version-check.err` on failure).
- `k6-summary.json` — `k6 --summary-export` output.
- `k6-samples.ndjson` — Timestamped `k6` JSON metric points (supports warm-up exclusion).
- `k6.log` — Standard output/error from `k6`.
- `prometheus.json` — Optional Prometheus `/api/v1/query_range` export.
- `docker-stats.txt`, `resource-limits.txt`, `logs/<container>.log` — Optional Docker diagnostics.

Partial diagnostics are preserved when a run fails.

## Aggregation & Warm-Up Exclusion

```bash
python3 experiments/aggregate.py results/E1/run-1 results/E1/run-2 results/E1/run-3 \
  --warmup-seconds 30 \
  --output results/E1/aggregate.json
```

- When `k6-samples.ndjson` is present, samples earlier than `start + warmup_seconds` are discarded before computing `p50_ms`, `p95_ms`, `p99_ms`, `throughput_rps`, and `error_rate`.
- When only `k6-summary.json` is present, warm-up cannot be removed retroactively; the tool reports `warmup_applied: false` and prints a warning when `--warmup-seconds > 0`.
- Unavailable metrics are emitted as `null` (`n/a`), never coerced to `0`.

## Rolling Restart (NFR-22)

```bash
CONSUL_URL="http://127.0.0.1:8500" \
CONSUL_SERVICE="matching-service" \
HEALTH_TIMEOUT=60 \
POLL_INTERVAL=1 \
bash experiments/rolling_restart.sh matching-1 matching-2 matching-3
```

Explicit container names are required (the script never guesses containers). It restarts **one container at a time**, waits for Docker health and the Consul passing check, and stops immediately with diagnostics on failure.

## Dry-Run Support (`make exp-dryrun`)

`make exp-dryrun` runs the isolated harness unit tests (`tests/integration/test_harness.py`). If `k6`, `READY_URLS`, and `AUTH_TOKEN` are all set, it also executes a 10-second `DRY_RUN=1` of **Exp-E1** into a unique timestamped directory. Set `INSECURE_TLS=1` when targeting the self-signed lab gateway certificate.

Dry-run outputs are marked `"dry_run": true` in `metadata.json` and **must never be reported as real experiment measurements**. Full 7-experiment dry-runs cannot pass until `T14`, `T15`, `T07`, `T08`/`T09`, `T24`, and `T06` M8 merge.

## Stage 6 Nightly Integration (Recommendation)

Once `k6` is installed on the nightly runner and upstream services merge, add a Stage 6 workflow that runs:
1. `python3 -m pytest -q tests/integration/test_harness.py`
2. `DRY_RUN=1` 10-second runs for each implemented experiment (`E1` now; `E2`–`E6` as each blocker merges)
3. `experiments/aggregate.py` validation on the generated `k6-samples.ndjson` artifacts.
