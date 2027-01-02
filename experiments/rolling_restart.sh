#!/usr/bin/env bash
# NFR-22 rolling restart utility (also provisional interpretation of Open Question 1 / Exp-E7).
# Restarts ONLY explicitly named containers one at a time, waiting for Docker health
# and (when configured) Consul passing check before proceeding to the next container.
set -euo pipefail

HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-60}"
POLL_INTERVAL="${POLL_INTERVAL:-1}"
CONSUL_URL="${CONSUL_URL:-}"
CONSUL_SERVICE="${CONSUL_SERVICE:-}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
CURL_BIN="${CURL_BIN:-curl}"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 2>/dev/null || command -v python)}"

if [[ $# -lt 1 ]]; then
  if [[ -n "${TARGET_CONTAINERS:-}" ]]; then
    read -r -a CONTAINERS <<< "${TARGET_CONTAINERS//,/ }"
  else
    echo "Usage: $0 <container1> [<container2> ...]" >&2
    echo "Or set TARGET_CONTAINERS='container1 container2'." >&2
    exit 2
  fi
else
  CONTAINERS=("$@")
fi

if [[ "${#CONTAINERS[@]}" -eq 0 ]]; then
  echo "ERROR: At least one explicit target container is required." >&2
  exit 2
fi

if [[ ! "${HEALTH_TIMEOUT}" =~ ^[0-9]+$ ]] || [[ "${HEALTH_TIMEOUT}" -le 0 ]]; then
  echo "ERROR: HEALTH_TIMEOUT must be a positive integer." >&2
  exit 2
fi

if [[ ! "${POLL_INTERVAL}" =~ ^[0-9]+$ ]] || [[ "${POLL_INTERVAL}" -le 0 ]]; then
  echo "ERROR: POLL_INTERVAL must be a positive integer." >&2
  exit 2
fi

if [[ -n "${CONSUL_URL}" || -n "${CONSUL_SERVICE}" ]]; then
  if [[ -z "${CONSUL_URL}" || -z "${CONSUL_SERVICE}" ]]; then
    echo "ERROR: Both CONSUL_URL and CONSUL_SERVICE must be set together." >&2
    exit 2
  fi
  if [[ ! "${CONSUL_SERVICE}" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
    echo "ERROR: Invalid CONSUL_SERVICE '${CONSUL_SERVICE}'. Expected ^[a-z0-9][a-z0-9-]*$." >&2
    exit 2
  fi
  if ! command -v "${CURL_BIN}" >/dev/null 2>&1; then
    echo "ERROR: '${CURL_BIN}' is required when Consul health checking is enabled." >&2
    exit 2
  fi
fi

for cname in "${CONTAINERS[@]}"; do
  if [[ ! "${cname}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    echo "ERROR: Invalid container name '${cname}'." >&2
    exit 2
  fi
done

wait_for_docker_healthy() {
  local cname="$1"
  local start_ts now info has_hc status
  start_ts="$(date -u +%s)"
  while true; do
    info="$("${DOCKER_BIN}" inspect -f '{{if .State.Health}}yes|{{.State.Health.Status}}{{else}}no|{{.State.Status}}{{end}}' "${cname}" 2>/dev/null || echo "no|missing")"
    IFS='|' read -r has_hc status <<< "${info}"
    if [[ "${has_hc}" == "yes" && "${status}" == "healthy" ]]; then
      return 0
    fi
    if [[ "${has_hc}" == "no" && "${status}" == "running" ]]; then
      return 0
    fi
    now="$(date -u +%s)"
    if (( now - start_ts >= HEALTH_TIMEOUT )); then
      echo "ERROR: ${cname} did not become healthy within ${HEALTH_TIMEOUT}s (last status: ${status})." >&2
      return 1
    fi
    sleep "${POLL_INTERVAL}"
  done
}

wait_for_consul_passing() {
  local cname="$1"
  if [[ -z "${CONSUL_URL}" || -z "${CONSUL_SERVICE}" ]]; then
    return 0
  fi
  local start_ts now payload passing last_reason hostname_val
  hostname_val="$("${DOCKER_BIN}" inspect -f '{{.Config.Hostname}}' "${cname}" 2>/dev/null || true)"
  start_ts="$(date -u +%s)"
  last_reason="not yet checked"
  while true; do
    if payload="$("${CURL_BIN}" -fsS --max-time 3 "${CONSUL_URL%/}/v1/health/service/${CONSUL_SERVICE}?passing=true" 2>/dev/null)"; then
      passing="$(CONSUL_PAYLOAD="${payload}" "${PYTHON_BIN}" - "${CONSUL_SERVICE}" "${hostname_val}" "${cname}" <<'PY'
import json, os, sys
svc, host, cname = sys.argv[1], sys.argv[2], sys.argv[3]
raw = os.environ.get("CONSUL_PAYLOAD", "")
if not raw.strip():
    print("invalid:empty response")
    raise SystemExit(0)
try:
    items = json.loads(raw)
except ValueError as exc:
    print(f"invalid:json error ({exc})")
    raise SystemExit(0)
if not isinstance(items, list):
    print("invalid:expected JSON list")
    raise SystemExit(0)
expected_ids = {cname}
if host:
    expected_ids.add(host)
    expected_ids.add(f"{svc}-{host}")
matched = any(
    isinstance(entry, dict)
    and isinstance(entry.get("Service"), dict)
    and entry["Service"].get("ID", "") in expected_ids
    for entry in items
)
print("yes" if matched else "no:instance not passing")
PY
)" || passing="invalid:parser failed"
      if [[ "${passing}" == "yes" ]]; then
        return 0
      fi
      last_reason="${passing}"
    else
      last_reason="curl request failed"
    fi
    now="$(date -u +%s)"
    if (( now - start_ts >= HEALTH_TIMEOUT )); then
      echo "ERROR: ${cname} did not pass Consul check for service '${CONSUL_SERVICE}' within ${HEALTH_TIMEOUT}s (last reason: ${last_reason})." >&2
      return 1
    fi
    sleep "${POLL_INTERVAL}"
  done
}

print_diagnostics() {
  local cname="$1"
  echo "--- Diagnostics for ${cname} ---" >&2
  "${DOCKER_BIN}" inspect -f '{{json .State}}' "${cname}" >&2 || true
  "${DOCKER_BIN}" logs --tail 25 "${cname}" >&2 || true
}

for cname in "${CONTAINERS[@]}"; do
  echo "Restarting ${cname}..."
  if ! "${DOCKER_BIN}" restart "${cname}"; then
    echo "ERROR: Failed to restart ${cname}." >&2
    print_diagnostics "${cname}"
    exit 1
  fi
  if ! wait_for_docker_healthy "${cname}"; then
    print_diagnostics "${cname}"
    exit 1
  fi
  if ! wait_for_consul_passing "${cname}"; then
    print_diagnostics "${cname}"
    exit 1
  fi
  echo "Healthy: ${cname}"
done

echo "Rolling restart completed for ${#CONTAINERS[@]} container(s)."
