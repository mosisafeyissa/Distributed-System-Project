"""Run T03 with a fresh Compose project and preserve the evidence."""

import argparse
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def screenshot(browser, evidence):
    with TemporaryDirectory() as profile:
        subprocess.run(
            [
                browser,
                "--headless",
                "--disable-gpu",
                "--no-first-run",
                f"--user-data-dir={profile}",
                "--window-size=1440,900",
                "--virtual-time-budget=8000",
                f"--screenshot={evidence / 'consul.png'}",
                "http://127.0.0.1:18500/ui/dc1/services/stub/instances",
            ],
            check=True,
            timeout=60,
        )


def main():
    started = time.monotonic()
    parser = argparse.ArgumentParser()
    parser.add_argument("--cached", action="store_true", help="Use locally cached images")
    parser.add_argument("--browser", type=Path, help="Chromium executable for Consul UI evidence")
    args = parser.parse_args()
    os.chdir(ROOT)
    project = "freight-t03-smoke-" + uuid.uuid4().hex[:8]
    evidence = ROOT / "results" / project
    evidence.mkdir(parents=True)
    os.environ.update(
        FREIGHT_TEST_PROJECT=project,
        FREIGHT_MONITORING="1",
        FREIGHT_LAB_STUBS="1",
        FREIGHT_FAULT_TESTS="1",
        FREIGHT_HTTP_PORT="18080",
        FREIGHT_HTTPS_PORT="18443",
        FREIGHT_CONSUL_PORT="18500",
        FREIGHT_PROMETHEUS_PORT="19090",
        FREIGHT_GRAFANA_PORT="13000",
    )
    compose = [
        "docker",
        "compose",
        "--parallel",
        "2",
        "-p",
        project,
        "-f",
        "infra/compose/docker-compose.yml",
        "-f",
        "infra/compose/lab-ui.yml",
        "--profile",
        "full",
    ]
    print(f"Evidence directory {evidence}", flush=True)
    os.environ["COMPOSE_PARALLEL_LIMIT"] = "2"
    subprocess.run([sys.executable, "scripts/check_image_pins.py"], check=True)
    subprocess.run([sys.executable, "scripts/prepare_core.py"], check=True)
    pull = 0.0
    if not args.cached:
        start = time.monotonic()
        subprocess.run([*compose, "pull", "--quiet", "--ignore-buildable"], check=True)
        pull = time.monotonic() - start
        print(f"Image pull {pull:.2f}s", flush=True)
    subprocess.run([*compose, "build", "stub", "edge-auth"], check=True)
    start = time.monotonic()
    try:
        subprocess.run(
            [*compose, "up", "-d", "--wait", "--wait-timeout", "360", "--pull", "never"],
            check=True,
            timeout=400,
        )
        startup = time.monotonic() - start
        print(f"Startup {startup:.2f}s", flush=True)
        monitoring = ROOT / "tests/integration/test_monitoring.py"
        integration_tests = sorted(
            path
            for path in (ROOT / "tests/integration").glob("test_*.py")
            if path != monitoring
        )
        with (evidence / "tests.txt").open("w") as log:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-s",
                    "--tb=short",
                    str(monitoring),
                    *(str(path) for path in integration_tests),
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=600 - (time.monotonic() - start),
            )
        elapsed = time.monotonic() - start
        print((evidence / "tests.txt").read_text(), flush=True)
        print(f"Startup and tests {elapsed:.2f}s", flush=True)
        (evidence / "timing.txt").write_text(
            f"Image pull {pull:.2f}s\nStartup {startup:.2f}s\n"
            f"Startup and tests {elapsed:.2f}s\n"
        )
        if args.browser:
            screenshot(args.browser, evidence)
        if result.returncode or elapsed > 600:
            raise SystemExit("T03 smoke checks failed or exceeded 600 seconds")
    except subprocess.CalledProcessError:
        # Keep startup diagnostics available before Compose removes the containers.
        subprocess.run(
            [
                *compose,
                "logs",
                "--no-color",
                "--tail",
                "15",
                "matching-exporter",
                "events-exporter",
                "ledger-exporter",
                "auth-exporter",
                "cadvisor",
            ],
            check=False,
        )
        raise
    finally:
        try:
            ids = subprocess.check_output([*compose, "ps", "-q"], text=True).split()
            if ids:
                with (evidence / "stats.txt").open("w") as output:
                    subprocess.run(
                        ["docker", "stats", "--no-stream", *ids], stdout=output, check=True
                    )
            with (evidence / "services.txt").open("w") as output:
                subprocess.run([*compose, "ps", "-a"], stdout=output, check=True)
        finally:
            try:
                subprocess.run([*compose, "down"], check=True)
            finally:
                total = time.monotonic() - started
                with (evidence / "timing.txt").open("a") as output:
                    print(f"Full smoke workflow {total:.2f}s", file=output)
                print(f"Full smoke workflow {total:.2f}s", flush=True)


if __name__ == "__main__":
    main()
