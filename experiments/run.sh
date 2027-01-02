#!/usr/bin/env bash
# T18 experiment runner: experiments/run.sh <exp> <run>
# Refuses to overwrite existing results, checks VERSION/CONFIG_VERSION before k6,
# and preserves diagnostic artifacts on failure.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
RESULTS_ROOT="${RESULTS_ROOT:-${REPO_ROOT}/results}"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 2>/dev/null || command -v python)}"
LOG_LINES="${LOG_LINES:-200}"
PROFILE="${PROFILE:-full}"
TARGET_URL="${TARGET_URL:-https://127.0.0.1:443}"
PROMETHEUS_URL="${PROMETHEUS_URL:-}"
DRY_RUN="${DRY_RUN:-0}"
RATE_LIMIT_FILE="${RATE_LIMIT_FILE:-${REPO_ROOT}/infra/gateway/rate-limit-active.yml}"

usage() {
  echo "Usage: $0 <exp> <run>" >&2
  echo "Supported experiments: E1" >&2
  exit 2
}

if [[ $# -ne 2 ]]; then
  usage
fi

RAW_EXP="$1"
RUN_ID="$2"
EXP="${RAW_EXP#Exp-}"

if [[ ! "${EXP}" =~ ^E[1-7]$ ]]; then
  echo "ERROR: Invalid experiment identifier '${RAW_EXP}'. Expected E1..E7 or Exp-E1..Exp-E7." >&2
  exit 2
fi

if [[ ! "${RUN_ID}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || [[ "${RUN_ID}" == *".."* ]]; then
  echo "ERROR: Invalid run identifier '${RUN_ID}'." >&2
  exit 2
fi

if [[ ! "${LOG_LINES}" =~ ^[0-9]+$ ]] || [[ "${LOG_LINES}" -eq 0 ]]; then
  echo "ERROR: LOG_LINES must be a positive integer." >&2
  exit 2
fi

resolve_experiment() {
  case "$1" in
    E1)
      echo "${SCRIPT_DIR}/exp_e1.js"
      ;;
    E2)
      echo "ERROR: E2 (Matching scaling) is blocked by T14 (load/bid generators) and T15 (per-container CPU limits)." >&2
      return 2
      ;;
    E3)
      echo "ERROR: E3 (inline vs broker notifier) is blocked by T07 (Shipment-event service) and T14 (milestone generator)." >&2
      return 2
      ;;
    E4)
      echo "ERROR: E4 (Escrow latency & breaker) is blocked by T08 (Escrow I1), T24 (ServiceClient), T06 M8 (award), and T15 (Toxiproxy faults profile)." >&2
      return 2
      ;;
    E5)
      echo "ERROR: E5 (fault injection suite) is blocked by T14 (generators), T15 (faults profile), T07, T08/T09, and T24." >&2
      return 2
      ;;
    E6)
      echo "ERROR: E6 (duplicate settlement release) is blocked by T09 (Escrow settlement) and T07 (delivery.confirmed)." >&2
      return 2
      ;;
    E7)
      echo "ERROR: E7 is not officially defined in LLD v0.2 (Sprint Plan v0.3 Open Question 1). Use experiments/rolling_restart.sh for NFR-22 rolling restart." >&2
      return 2
      ;;
  esac
}

if ! K6_SCRIPT="$(resolve_experiment "${EXP}")"; then
  exit 2
fi

if [[ ! -f "${K6_SCRIPT}" ]]; then
  echo "ERROR: Registered script not found: ${K6_SCRIPT}" >&2
  exit 1
fi

if [[ -z "${READY_URLS:-}" ]]; then
  echo "ERROR: READY_URLS is required (comma- or space-separated /ready endpoint URLs)." >&2
  exit 2
fi

mkdir -p "${RESULTS_ROOT}/${EXP}"
RUN_DIR="${RESULTS_ROOT}/${EXP}/${RUN_ID}"
if ! mkdir "${RUN_DIR}" 2>/dev/null; then
  echo "ERROR: Result directory already exists (refusing to overwrite): ${RUN_DIR}" >&2
  exit 1
fi

STARTED_UTC="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
STARTED_EPOCH="$(date -u +%s)"
VERSION=""
CONFIG_VERSION=""
DIAG_PROMETHEUS="skipped"
DIAG_DOCKER_STATS="skipped"
DIAG_RESOURCE_LIMITS="skipped"
DIAG_LOGS="skipped"

detect_rate_limit_mode() {
  local file_path="$1"
  if [[ ! -f "${file_path}" ]]; then
    echo "unknown"
    return 0
  fi
  "${PYTHON_BIN}" - "${file_path}" <<'PY'
import re, sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8")
active_lines = []
for raw in text.splitlines():
    line = raw.split("#", 1)[0].strip()
    if line:
        active_lines.append(line)

refs = set()
for line in active_lines:
    match = re.search(r"middlewares\s*:\s*\[([^\]]*)\]", line)
    if match:
        for item in match.group(1).split(","):
            name = item.strip().strip("'\"")
            if name:
                refs.add(name)
    elif line.startswith("- "):
        name = line[2:].strip().strip("'\"")
        if name:
            refs.add(name)

has_loadtest = any(name in {"sensitive-loadtest", "sensitive-user-loadtest"} for name in refs)
has_default = any(name in {"sensitive-default", "sensitive-user-default"} for name in refs)
if has_loadtest and has_default:
    print("mixed")
elif has_loadtest:
    print("loadtest")
elif has_default:
    print("default")
else:
    print("unknown")
PY
}

RATE_LIMIT_MODE="$(detect_rate_limit_mode "${RATE_LIMIT_FILE}")"

write_metadata() {
  local status="$1"
  local failure_stage="${2:-}"
  local ended_utc
  ended_utc="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  local tmp_file="${RUN_DIR}/.metadata.json.tmp"
  "${PYTHON_BIN}" - "$tmp_file" "$EXP" "$RUN_ID" "$status" "$failure_stage" \
    "$DRY_RUN" "$STARTED_UTC" "$ended_utc" "$TARGET_URL" "$PROFILE" \
    "$VERSION" "$CONFIG_VERSION" "${POLICY_CACHE_ENABLED:-unset}" \
    "$RATE_LIMIT_MODE" "$LOG_LINES" "${READY_URLS}" \
    "$DIAG_PROMETHEUS" "$DIAG_DOCKER_STATS" "$DIAG_RESOURCE_LIMITS" "$DIAG_LOGS" <<'PY'
import json, os, sys
(
    out_path, exp, run_id, status, failure_stage, dry_run,
    started_utc, ended_utc, target_url, profile, version,
    config_version, cache_enabled, rate_limit_mode, log_lines, ready_urls,
    diag_prom, diag_stats, diag_limits, diag_logs,
) = sys.argv[1:]
payload = {
    "experiment": exp,
    "run": run_id,
    "status": status,
    "failure_stage": failure_stage or None,
    "dry_run": dry_run == "1",
    "started_utc": started_utc,
    "ended_utc": ended_utc,
    "target_url": target_url,
    "profile": profile,
    "version": version or None,
    "config_version": config_version or None,
    "cache_enabled": cache_enabled,
    "rate_limit_mode": rate_limit_mode,
    "log_lines": int(log_lines),
    "ready_urls": ready_urls.replace(",", " ").split(),
    "diagnostics": {
        "prometheus": diag_prom,
        "docker_stats": diag_stats,
        "resource_limits": diag_limits,
        "logs": diag_logs,
    },
}
try:
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(out_path, os.path.join(os.path.dirname(out_path), "metadata.json"))
except Exception:
    if os.path.exists(out_path):
        os.unlink(out_path)
    raise
PY
}

collect_diagnostics() {
  local ended_epoch
  ended_epoch="$(date -u +%s)"

  if [[ -n "${PROMETHEUS_URL}" ]]; then
    local prom_query="${PROMETHEUS_QUERY:-http_requests_total}"
    local prom_tmp="${RUN_DIR}/.prometheus.json.tmp"
    local encoded_query
    encoded_query="$("${PYTHON_BIN}" -c "import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1]))" "${prom_query}")"
    if curl -fsS --max-time 10 \
      "${PROMETHEUS_URL%/}/api/v1/query_range?query=${encoded_query}&start=${STARTED_EPOCH}&end=${ended_epoch}&step=5s" \
      > "${prom_tmp}" 2>> "${RUN_DIR}/diagnostics.err"; then
      mv "${prom_tmp}" "${RUN_DIR}/prometheus.json"
      DIAG_PROMETHEUS="ok"
    else
      rm -f "${prom_tmp}"
      DIAG_PROMETHEUS="failed"
    fi
  fi

  local containers="${LOG_CONTAINERS:-}"
  if [[ -n "${containers}" ]]; then
    if command -v docker >/dev/null 2>&1; then
      local -a container_list=()
      read -r -a container_list <<< "${containers//,/ }"
      if docker stats --no-stream "${container_list[@]}" > "${RUN_DIR}/docker-stats.txt" 2>> "${RUN_DIR}/diagnostics.err"; then
        DIAG_DOCKER_STATS="ok"
      else
        DIAG_DOCKER_STATS="failed"
      fi
      if docker inspect --format '{{.Name}} cpu_quota={{.HostConfig.CpuQuota}} cpu_period={{.HostConfig.CpuPeriod}} memory={{.HostConfig.Memory}}' \
        "${container_list[@]}" > "${RUN_DIR}/resource-limits.txt" 2>> "${RUN_DIR}/diagnostics.err"; then
        DIAG_RESOURCE_LIMITS="ok"
      else
        DIAG_RESOURCE_LIMITS="failed"
      fi
      mkdir -p "${RUN_DIR}/logs"
      local log_failures=0
      for cname in "${container_list[@]}"; do
        if [[ "${cname}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
          if ! docker logs --tail "${LOG_LINES}" "${cname}" > "${RUN_DIR}/logs/${cname}.log" 2>&1; then
            log_failures=$((log_failures + 1))
          fi
        else
          echo "ERROR: Skipping invalid container name in LOG_CONTAINERS: ${cname}" >> "${RUN_DIR}/diagnostics.err"
          log_failures=$((log_failures + 1))
        fi
      done
      if [[ "${log_failures}" -eq 0 ]]; then
        DIAG_LOGS="ok"
      else
        DIAG_LOGS="failed"
      fi
    else
      DIAG_DOCKER_STATS="unavailable"
      DIAG_RESOURCE_LIMITS="unavailable"
      DIAG_LOGS="unavailable"
    fi
  fi
}

# Step 1: Verify VERSION and CONFIG_VERSION consistency across all readiness endpoints.
read -r -a READY_LIST <<< "${READY_URLS//,/ }"
if ! VERSION_JSON="$("${PYTHON_BIN}" "${SCRIPT_DIR}/check_versions.py" --json "${READY_LIST[@]}" 2> "${RUN_DIR}/version-check.err")"; then
  cat "${RUN_DIR}/version-check.err" >&2
  collect_diagnostics
  write_metadata "failed" "version_check"
  exit 1
fi
printf '%s\n' "${VERSION_JSON}" > "${RUN_DIR}/versions.json"
IFS=$'\t' read -r VERSION CONFIG_VERSION < <(
  "${PYTHON_BIN}" -c "import json, sys; d = json.load(sys.stdin); print(d['version'] + '\t' + d['config_version'])" <<< "${VERSION_JSON}"
)

# Step 2: Run k6.
if ! command -v k6 >/dev/null 2>&1; then
  echo "ERROR: k6 is required to execute ${EXP}." >&2
  collect_diagnostics
  write_metadata "failed" "k6_missing"
  exit 1
fi

write_metadata "running" ""
K6_EXIT=0
k6 run \
  --summary-export "${RUN_DIR}/k6-summary.json" \
  --out "json=${RUN_DIR}/k6-samples.ndjson" \
  "${K6_SCRIPT}" \
  > "${RUN_DIR}/k6.log" 2>&1 || K6_EXIT=$?

collect_diagnostics

if [[ "${K6_EXIT}" -ne 0 ]]; then
  write_metadata "failed" "k6_exit_${K6_EXIT}"
  echo "ERROR: k6 exited with status ${K6_EXIT}. Diagnostics saved in ${RUN_DIR}." >&2
  exit "${K6_EXIT}"
fi

write_metadata "completed" ""
echo "Completed ${EXP} run ${RUN_ID}: ${RUN_DIR}"
