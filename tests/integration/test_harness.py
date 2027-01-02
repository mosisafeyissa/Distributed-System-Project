"""Isolated tests for the T18 experiment harness (no Postgres, RabbitMQ, Docker, or k6)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXPERIMENTS = ROOT / "experiments"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_versions_mod = _load_module("t18_check_versions", EXPERIMENTS / "check_versions.py")
aggregate_mod = _load_module("t18_aggregate", EXPERIMENTS / "aggregate.py")


class _ReadyServer:
    def __init__(self, status: int, body: str | bytes):
        self.status = status
        self.raw_body = body.encode("utf-8") if isinstance(body, str) else body

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):  # noqa: N802
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(outer.raw_body)))
                self.end_headers()
                self.wfile.write(outer.raw_body)

        outer = self
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/ready"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()


def _has_working_bash() -> bool:
    bash = shutil.which("bash")
    if not bash:
        return False
    try:
        result = subprocess.run([bash, "-c", "true"], capture_output=True, timeout=5)
        return result.returncode == 0
    except OSError:
        return False


def _to_posix_path(path: Path) -> str:
    raw = str(path.resolve())
    if os.name == "nt" and len(raw) >= 2 and raw[1] == ":":
        drive = raw[0].lower()
        rest = raw[2:].replace("\\", "/")
        return f"/mnt/{drive}{rest}"
    return raw.replace("\\", "/")


BASH_OK = _has_working_bash()
NEEDS_BASH = pytest.mark.skipif(not BASH_OK, reason="Working bash shell is unavailable")
NEEDS_NODE = pytest.mark.skipif(shutil.which("node") is None, reason="node is unavailable")


@pytest.mark.req("NFR-21")
def test_check_versions_matching_endpoints():
    body_a = json.dumps(
        {"status": "ready", "VERSION": "0.2.0", "CONFIG_VERSION": "abc123", "instance": "r1"}
    )
    body_b = json.dumps(
        {"status": "ready", "VERSION": "0.2.0", "CONFIG_VERSION": "abc123", "instance": "r2"}
    )
    with _ReadyServer(200, body_a) as srv_a, _ReadyServer(200, body_b) as srv_b:
        summary = check_versions_mod.check_versions([srv_a.url, srv_b.url], timeout=2.0)
    assert summary["version"] == "0.2.0"
    assert summary["config_version"] == "abc123"
    assert len(summary["instances"]) == 2


@pytest.mark.req("NFR-21")
@pytest.mark.parametrize(
    ("status", "body", "match"),
    [
        (503, '{"status":"not_ready","VERSION":"0.2.0","CONFIG_VERSION":"abc"}', "HTTP 503"),
        (200, "not-json", "invalid JSON"),
        (200, '["array"]', "JSON object"),
        (200, '{"status":"ready","CONFIG_VERSION":"abc"}', "VERSION"),
        (200, '{"status":"ready","VERSION":"0.2.0","CONFIG_VERSION":"   "}', "CONFIG_VERSION"),
    ],
)
def test_check_versions_rejects_missing_or_malformed_readiness(status, body, match):
    with _ReadyServer(status, body) as srv:
        with pytest.raises(RuntimeError, match=match):
            check_versions_mod.check_versions([srv.url], timeout=2.0)


@pytest.mark.req("NFR-21")
def test_check_versions_detects_version_mismatch():
    body_a = json.dumps(
        {"status": "ready", "VERSION": "0.2.0", "CONFIG_VERSION": "abc123", "instance": "r1"}
    )
    body_b = json.dumps(
        {"status": "ready", "VERSION": "0.3.0", "CONFIG_VERSION": "abc123", "instance": "r2"}
    )
    with _ReadyServer(200, body_a) as srv_a, _ReadyServer(200, body_b) as srv_b:
        with pytest.raises(RuntimeError, match=r"VERSION='0\.3\.0'"):
            check_versions_mod.check_versions([srv_a.url, srv_b.url], timeout=2.0)


@pytest.mark.req("NFR-21")
def test_check_versions_detects_config_version_mismatch():
    body_a = json.dumps(
        {"status": "ready", "VERSION": "0.2.0", "CONFIG_VERSION": "abc123", "instance": "r1"}
    )
    body_b = json.dumps(
        {"status": "ready", "VERSION": "0.2.0", "CONFIG_VERSION": "def456", "instance": "r2"}
    )
    with _ReadyServer(200, body_a) as srv_a, _ReadyServer(200, body_b) as srv_b:
        with pytest.raises(RuntimeError, match=r"CONFIG_VERSION='def456'"):
            check_versions_mod.check_versions([srv_a.url, srv_b.url], timeout=2.0)


def _write_summary(run_dir: Path, *, med, p95, p99=None, rate=None, fail_rate=None, dry_run=False):
    run_dir.mkdir(parents=True, exist_ok=True)
    duration: dict[str, float] = {"med": med, "p(95)": p95}
    if p99 is not None:
        duration["p(99)"] = p99
    metrics: dict[str, object] = {"http_req_duration": {"values": duration}}
    if rate is not None:
        metrics["http_reqs"] = {"values": {"rate": rate}}
    if fail_rate is not None:
        metrics["http_req_failed"] = {"values": {"rate": fail_rate}}
    (run_dir / "k6-summary.json").write_text(json.dumps({"metrics": metrics}), encoding="utf-8")
    (run_dir / "metadata.json").write_text(
        json.dumps({"experiment": "E1", "run": run_dir.name, "dry_run": dry_run}),
        encoding="utf-8",
    )


@pytest.mark.req("T18")
def test_aggregate_fixture_computes_median_and_preserves_none(tmp_path):
    r1 = tmp_path / "run-1"
    r2 = tmp_path / "run-2"
    r3 = tmp_path / "run-3"
    _write_summary(r1, med=10.0, p95=20.0, p99=30.0, rate=100.0, fail_rate=0.0)
    _write_summary(r2, med=12.0, p95=25.0, p99=None, rate=120.0, fail_rate=0.01)
    _write_summary(r3, med=15.0, p95=22.0, p99=40.0, rate=110.0, fail_rate=0.02)

    result = aggregate_mod.aggregate_runs([r1, r2, r3], warmup_seconds=0.0)
    assert result["run_count"] == 3
    assert result["median"] == {
        "p50_ms": 12.0,
        "p95_ms": 22.0,
        "p99_ms": 35.0,
        "throughput_rps": 110.0,
        "error_rate": 0.01,
    }
    assert result["runs"][0]["error_rate"] == 0.0
    assert result["runs"][1]["p99_ms"] is None


@pytest.mark.req("T18")
def test_aggregate_warmup_exclusion_on_ndjson(tmp_path):
    run_dir = tmp_path / "run-ndjson"
    run_dir.mkdir()
    lines = [
        # Warm-up samples at t=0s and t=10s (should be discarded when warmup=30s)
        {
            "type": "Point",
            "metric": "http_req_duration",
            "data": {"time": "2027-01-01T00:00:00Z", "value": 999.0},
        },
        {
            "type": "Point",
            "metric": "http_reqs",
            "data": {"time": "2027-01-01T00:00:10Z", "value": 1},
        },
        {
            "type": "Point",
            "metric": "http_req_failed",
            "data": {"time": "2027-01-01T00:00:10Z", "value": 1},
        },
        # Kept samples at t=30s, t=40s, t=50s (elapsed = 20s)
        {
            "type": "Point",
            "metric": "http_req_duration",
            "data": {"time": "2027-01-01T00:00:30Z", "value": 10.0},
        },
        {
            "type": "Point",
            "metric": "http_req_duration",
            "data": {"time": "2027-01-01T00:00:40Z", "value": 20.0},
        },
        {
            "type": "Point",
            "metric": "http_req_duration",
            "data": {"time": "2027-01-01T00:00:50Z", "value": 30.0},
        },
        {
            "type": "Point",
            "metric": "http_reqs",
            "data": {"time": "2027-01-01T00:00:30Z", "value": 1},
        },
        {
            "type": "Point",
            "metric": "http_reqs",
            "data": {"time": "2027-01-01T00:00:50Z", "value": 1},
        },
        {
            "type": "Point",
            "metric": "http_req_failed",
            "data": {"time": "2027-01-01T00:00:30Z", "value": 0},
        },
        {
            "type": "Point",
            "metric": "http_req_failed",
            "data": {"time": "2027-01-01T00:00:50Z", "value": 0},
        },
    ]
    (run_dir / "k6-samples.ndjson").write_text(
        "\n".join(json.dumps(item) for item in lines) + "\n", encoding="utf-8"
    )
    result = aggregate_mod.aggregate_runs([run_dir], warmup_seconds=30.0)
    run = result["runs"][0]
    assert run["warmup_applied"] is True
    assert run["sample_count"] == 3
    assert run["p50_ms"] == 20.0
    assert run["p95_ms"] == pytest.approx(29.0)
    assert run["p99_ms"] == pytest.approx(29.8)
    assert run["throughput_rps"] == pytest.approx(0.1)
    assert run["error_rate"] == 0.0


@pytest.mark.req("T18")
def test_aggregate_summary_warns_when_warmup_cannot_be_applied(tmp_path):
    run_dir = tmp_path / "run-summary"
    _write_summary(run_dir, med=10.0, p95=20.0, dry_run=True)
    result = aggregate_mod.aggregate_runs([run_dir], warmup_seconds=30.0)
    assert result["runs"][0]["warmup_applied"] is False
    assert any("cannot be excluded retroactively" in w for w in result["warnings"])
    assert any("dry-run outputs" in w for w in result["warnings"])


@pytest.mark.req("T18")
def test_aggregate_rejects_missing_and_malformed_inputs(tmp_path):
    with pytest.raises(ValueError, match="does not exist"):
        aggregate_mod.aggregate_runs([tmp_path / "missing"])

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="expected k6-samples.ndjson or k6-summary.json"):
        aggregate_mod.aggregate_runs([empty_dir])

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "k6-summary.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="valid JSON summary"):
        aggregate_mod.aggregate_runs([bad_dir])


@NEEDS_NODE
@pytest.mark.req("T18")
def test_k6_retry_helper_reuses_same_idempotency_key():
    helper_uri = (EXPERIMENTS / "lib" / "http.js").resolve().as_uri()
    script = f"""
import assert from "node:assert/strict";
import {{ postWithRetry, isValidIdempotencyKey }} from {json.dumps(helper_uri)};

const seenKeys = [];
const statuses = [503, 502, 201];
const fakeHttp = {{
  post(url, body, params) {{
    seenKeys.push(params.headers["Idempotency-Key"]);
    return {{ status: statuses.shift() }};
  }},
}};

const sleeps = [];
const result = postWithRetry(fakeHttp, "http://example/api/v1/loads", {{ a: 1 }}, {{
  maxAttempts: 3,
  backoffMs: 50,
  sleepFn: (s) => sleeps.push(s),
}});

assert.equal(result.attempts, 3);
assert.equal(result.response.status, 201);
assert.equal(seenKeys.length, 3);
assert.ok(isValidIdempotencyKey(result.idempotencyKey));
assert.equal(new Set(seenKeys).size, 1);
assert.equal(seenKeys[0], result.idempotencyKey);
assert.deepEqual(sleeps, [0.05, 0.1]);

assert.throws(() => postWithRetry(fakeHttp, "http://example", {{}}, {{ idempotencyKey: "short" }}));
console.log("OK");
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"


@NEEDS_BASH
@pytest.mark.req("T18")
def test_run_sh_rejects_unsupported_experiments_with_dependencies():
    bash = shutil.which("bash")
    script = _to_posix_path(EXPERIMENTS / "run.sh")
    expected_hints = {
        "E2": "T14",
        "E3": "T07",
        "E4": "T24",
        "E5": "T15",
        "E6": "T09",
        "E7": "Open Question 1",
    }
    for exp, hint in expected_hints.items():
        proc = subprocess.run(
            [bash, script, exp, "test-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 2
        assert hint in proc.stderr


@NEEDS_BASH
@pytest.mark.req("T18")
def test_run_sh_refuses_overwrite_and_writes_dryrun_artifacts(tmp_path):
    bash = shutil.which("bash")
    script = _to_posix_path(EXPERIMENTS / "run.sh")
    results_root = tmp_path / "results"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_k6 = fake_bin / "k6"
    fake_k6.write_text(
        "#!/usr/bin/env bash\n"
        "summary=''\n"
        "while [[ $# -gt 0 ]]; do\n"
        "  if [[ \"$1\" == '--summary-export' ]]; then summary=\"$2\"; shift 2; continue; fi\n"
        "  shift\n"
        "done\n"
        "printf '{\"metrics\":{\"http_req_duration\":{\"values\":{\"med\":5,\"p(95)\":9}}}}\\n' "
        "> \"$summary\"\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_k6.chmod(fake_k6.stat().st_mode | stat.S_IXUSR)

    body = json.dumps(
        {"status": "ready", "VERSION": "0.2.0", "CONFIG_VERSION": "sha1", "instance": "m1"}
    )
    with _ReadyServer(200, body) as srv:
        posix_results = _to_posix_path(results_root)
        posix_bin = _to_posix_path(fake_bin)
        cmd = (
            f"RESULTS_ROOT={json.dumps(posix_results)} "
            f"READY_URLS={json.dumps(srv.url)} "
            f"DRY_RUN=1 "
            f"PATH={json.dumps(posix_bin)}:\"$PATH\" "
            f"bash {json.dumps(script)} E1 dry-1"
        )
        first = subprocess.run(
            [bash, "-c", cmd],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert first.returncode == 0, first.stderr
        run_dir = results_root / "E1" / "dry-1"
        meta = json.loads((run_dir / "metadata.json").read_text(encoding="utf-8"))
        assert meta["status"] == "completed"
        assert meta["dry_run"] is True
        assert meta["version"] == "0.2.0"
        assert meta["config_version"] == "sha1"
        assert (run_dir / "versions.json").is_file()
        assert (run_dir / "k6-summary.json").is_file()

        second = subprocess.run(
            [bash, "-c", cmd],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert second.returncode == 1
        assert "refusing to overwrite" in second.stderr


@NEEDS_BASH
@pytest.mark.req("NFR-22")
def test_rolling_restart_sequence_and_failure_stop(tmp_path):
    bash = shutil.which("bash")
    script = _to_posix_path(EXPERIMENTS / "rolling_restart.sh")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log_file = tmp_path / "docker.log"
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        f"echo \"$*\" >> {_to_posix_path(log_file)!r}\n"
        "if [[ \"$1\" == 'restart' ]]; then\n"
        "  if [[ \"$2\" == 'bad-node' ]]; then exit 1; fi\n"
        "  exit 0\n"
        "fi\n"
        "if [[ \"$1\" == 'inspect' ]]; then echo 'yes|healthy'; exit 0; fi\n"
        "if [[ \"$1\" == 'logs' ]]; then echo 'sample log'; exit 0; fi\n"
        "exit 0\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    posix_docker = _to_posix_path(fake_docker)
    ok_cmd = (
        f"DOCKER_BIN={json.dumps(posix_docker)} HEALTH_TIMEOUT=2 POLL_INTERVAL=1 "
        f"bash {json.dumps(script)} node-1 node-2"
    )
    ok = subprocess.run(
        [bash, "-c", ok_cmd],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert ok.returncode == 0, ok.stderr
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert lines.index("restart node-1") < lines.index("restart node-2")

    log_file.write_text("", encoding="utf-8")
    fail_cmd = (
        f"DOCKER_BIN={json.dumps(posix_docker)} HEALTH_TIMEOUT=2 POLL_INTERVAL=1 "
        f"bash {json.dumps(script)} bad-node node-3"
    )
    fail = subprocess.run(
        [bash, "-c", fail_cmd],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert fail.returncode == 1
    fail_lines = log_file.read_text(encoding="utf-8").splitlines()
    assert "restart bad-node" in fail_lines
    assert "restart node-3" not in fail_lines


@pytest.mark.req("NFR-21")
def test_check_versions_rejects_duplicate_and_equivalent_urls():
    body = json.dumps(
        {"status": "ready", "VERSION": "0.2.0", "CONFIG_VERSION": "abc123", "instance": "r1"}
    )
    with _ReadyServer(200, body) as srv:
        with pytest.raises(ValueError, match="Duplicate readiness URL"):
            check_versions_mod.check_versions([srv.url, f" {srv.url}/ "], timeout=2.0)


@pytest.mark.req("NFR-21")
@pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0])
def test_check_versions_rejects_non_finite_or_non_positive_timeout(bad_timeout):
    with pytest.raises(ValueError, match="finite positive"):
        check_versions_mod.check_versions(["http://127.0.0.1:1/ready"], timeout=bad_timeout)


@pytest.mark.req("NFR-21")
def test_check_versions_rejects_non_http_scheme():
    with pytest.raises(ValueError, match="http:// or https://"):
        check_versions_mod.check_versions(["file:///etc/passwd"], timeout=2.0)


@pytest.mark.req("T18")
@pytest.mark.parametrize("raw_meta", ["[]", '"bad"', "123", "{broken"])
def test_aggregate_rejects_malformed_metadata(tmp_path, raw_meta):
    run_dir = tmp_path / "bad-meta"
    _write_summary(run_dir, med=10.0, p95=20.0)
    (run_dir / "metadata.json").write_text(raw_meta, encoding="utf-8")
    with pytest.raises(ValueError, match="metadata"):
        aggregate_mod.aggregate_runs([run_dir], warmup_seconds=0.0)


@NEEDS_NODE
@pytest.mark.req("T18")
def test_k6_retry_helper_generates_distinct_keys_per_call():
    helper_uri = (EXPERIMENTS / "lib" / "http.js").resolve().as_uri()
    script = f"""
import assert from "node:assert/strict";
import {{ generateIdempotencyKey, isValidIdempotencyKey }} from {json.dumps(helper_uri)};

const keys = new Set();
for (let vu = 1; vu <= 5; vu += 1) {{
  for (let iter = 0; iter < 5; iter += 1) {{
    const k = generateIdempotencyKey("award", {{ vu, iter }});
    assert.ok(isValidIdempotencyKey(k), `Invalid key: ${{k}}`);
    keys.add(k);
  }}
}}
assert.equal(keys.size, 25);
console.log("OK");
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"


@NEEDS_BASH
@pytest.mark.req("T18")
def test_run_sh_ignores_commented_rate_limit_and_tracks_diagnostic_failure(tmp_path):
    bash = shutil.which("bash")
    script = _to_posix_path(EXPERIMENTS / "run.sh")
    results_root = tmp_path / "results"
    rl_file = tmp_path / "rate-limit-active.yml"
    rl_file.write_text(
        "# previously switched to loadtest for Exp-E1\n"
        "http:\n"
        "  middlewares:\n"
        "    token-limit:\n"
        "      chain:\n"
        "        middlewares: [sensitive-default]\n"
        "    sensitive-limit:\n"
        "      chain:\n"
        "        middlewares: [sensitive-user-default]\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_k6 = fake_bin / "k6"
    fake_k6.write_text(
        "#!/usr/bin/env bash\n"
        "summary=''\n"
        "while [[ $# -gt 0 ]]; do\n"
        "  if [[ \"$1\" == '--summary-export' ]]; then summary=\"$2\"; shift 2; continue; fi\n"
        "  shift\n"
        "done\n"
        "printf '{\"metrics\":{\"http_req_duration\":{\"values\":{\"med\":5,\"p(95)\":9}}}}\\n' "
        "> \"$summary\"\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_k6.chmod(fake_k6.stat().st_mode | stat.S_IXUSR)

    body = json.dumps(
        {"status": "ready", "VERSION": "0.2.0", "CONFIG_VERSION": "sha1", "instance": "m1"}
    )
    with _ReadyServer(200, body) as srv:
        cmd = (
            f"RESULTS_ROOT={json.dumps(_to_posix_path(results_root))} "
            f"RATE_LIMIT_FILE={json.dumps(_to_posix_path(rl_file))} "
            f"PROMETHEUS_URL='http://127.0.0.1:1' "
            f"READY_URLS={json.dumps(srv.url)} "
            f"DRY_RUN=1 "
            f"PATH={json.dumps(_to_posix_path(fake_bin))}:\"$PATH\" "
            f"bash {json.dumps(script)} E1 rl-test"
        )
        proc = subprocess.run([bash, "-c", cmd], capture_output=True, text=True, timeout=15)
        assert proc.returncode == 0, proc.stderr
        meta = json.loads((results_root / "E1" / "rl-test" / "metadata.json").read_text("utf-8"))
        assert meta["rate_limit_mode"] == "default"
        assert meta["diagnostics"]["prometheus"] == "failed"
        assert meta["diagnostics"]["docker_stats"] == "skipped"


@NEEDS_BASH
@pytest.mark.req("NFR-22")
def test_rolling_restart_rejects_invalid_consul_service(tmp_path):
    bash = shutil.which("bash")
    script = _to_posix_path(EXPERIMENTS / "rolling_restart.sh")
    log_file = tmp_path / "docker.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        f"#!/usr/bin/env bash\necho \"$*\" >> {_to_posix_path(log_file)!r}\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)
    cmd = (
        f"DOCKER_BIN={json.dumps(_to_posix_path(fake_docker))} "
        f"CONSUL_URL='http://127.0.0.1:8500' "
        f"CONSUL_SERVICE='bad/service?x=1' "
        f"bash {json.dumps(script)} node-1"
    )
    proc = subprocess.run([bash, "-c", cmd], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 2
    assert "Invalid CONSUL_SERVICE" in proc.stderr
    assert not log_file.exists()


@NEEDS_BASH
@pytest.mark.req("NFR-22")
def test_rolling_restart_tolerates_transient_malformed_consul_json(tmp_path):
    bash = shutil.which("bash")
    script = _to_posix_path(EXPERIMENTS / "rolling_restart.sh")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    count_file = tmp_path / "count"
    count_file.write_text("0", encoding="utf-8")

    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$1\" == 'inspect' && \"$3\" == '{{.Config.Hostname}}' ]]; then\n"
        "  echo 'h1'; exit 0\n"
        "fi\n"
        "if [[ \"$1\" == 'inspect' ]]; then echo 'yes|healthy'; exit 0; fi\n"
        "exit 0\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        "#!/usr/bin/env bash\n"
        f"c=$(cat {_to_posix_path(count_file)!r})\n"
        "c=$((c + 1))\n"
        f"echo \"$c\" > {_to_posix_path(count_file)!r}\n"
        "if [[ \"$c\" -eq 1 ]]; then echo '{truncated'; exit 0; fi\n"
        "echo '[{\"Service\":{\"ID\":\"matching-h1\"}}]'\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_curl.chmod(fake_curl.stat().st_mode | stat.S_IXUSR)

    cmd = (
        f"DOCKER_BIN={json.dumps(_to_posix_path(fake_docker))} "
        f"CURL_BIN={json.dumps(_to_posix_path(fake_curl))} "
        f"CONSUL_URL='http://127.0.0.1:8500' "
        f"CONSUL_SERVICE='matching' "
        f"HEALTH_TIMEOUT=5 POLL_INTERVAL=1 "
        f"bash {json.dumps(script)} matching-1"
    )
    ok = subprocess.run([bash, "-c", cmd], capture_output=True, text=True, timeout=15)
    assert ok.returncode == 0, ok.stderr
    assert int(count_file.read_text(encoding="utf-8").strip()) == 2


@NEEDS_BASH
@pytest.mark.req("NFR-22")
def test_rolling_restart_times_out_on_persistent_malformed_consul_json(tmp_path):
    bash = shutil.which("bash")
    script = _to_posix_path(EXPERIMENTS / "rolling_restart.sh")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$1\" == 'inspect' && \"$3\" == '{{.Config.Hostname}}' ]]; then\n"
        "  echo 'h1'; exit 0\n"
        "fi\n"
        "if [[ \"$1\" == 'inspect' ]]; then echo 'yes|healthy'; exit 0; fi\n"
        "exit 0\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    fake_curl = fake_bin / "curl"
    fake_curl.write_text("#!/usr/bin/env bash\necho '{broken'\n", encoding="utf-8", newline="\n")
    fake_curl.chmod(fake_curl.stat().st_mode | stat.S_IXUSR)

    cmd = (
        f"DOCKER_BIN={json.dumps(_to_posix_path(fake_docker))} "
        f"CURL_BIN={json.dumps(_to_posix_path(fake_curl))} "
        f"CONSUL_URL='http://127.0.0.1:8500' "
        f"CONSUL_SERVICE='matching' "
        f"HEALTH_TIMEOUT=2 POLL_INTERVAL=1 "
        f"bash {json.dumps(script)} matching-1"
    )
    fail = subprocess.run([bash, "-c", cmd], capture_output=True, text=True, timeout=15)
    assert fail.returncode == 1
    assert "invalid:json error" in fail.stderr
