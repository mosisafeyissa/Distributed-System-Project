"""Aggregate experiment run directories into per-run and median metrics.

Supports two input artifacts inside each run directory:
1. ``k6-samples.ndjson`` (preferred for warm-up exclusion): timestamped k6 JSON
   metric points (``http_req_duration``, ``http_reqs``, ``http_req_failed``).
2. ``k6-summary.json`` (k6 ``--summary-export``): aggregate summary written at the
   end of a run. Because k6 summary exports do not carry per-sample timestamps,
   warm-up exclusion cannot be applied retroactively to summary-only data; the
   output explicitly reports ``warmup_applied: false`` and emits a warning when
   ``warmup_seconds > 0``.

Unavailable metrics are represented as ``None`` (JSON ``null``), never coerced to 0.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _percentile(sorted_values: Sequence[float], pct: float) -> float | None:
    """Linear-interpolation percentile matching standard k6/numpy convention."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def _median_or_none(values: Sequence[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    if not present:
        return None
    return float(statistics.median(present))


def _parse_iso_timestamp(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _load_ndjson_metrics(path: Path, warmup_seconds: float) -> dict[str, Any]:
    points: list[tuple[str, float, float]] = []
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno}: invalid JSON ({exc})") from None
            if not isinstance(record, dict):
                raise ValueError(f"{path}:{lineno}: expected JSON object")
            if record.get("type") != "Point":
                continue
            metric = record.get("metric")
            data = record.get("data")
            if not isinstance(metric, str) or not isinstance(data, dict):
                continue
            if metric not in {"http_req_duration", "http_reqs", "http_req_failed"}:
                continue
            ts = _parse_iso_timestamp(data.get("time"))
            value = _as_finite_float(data.get("value"))
            if ts is None or value is None:
                raise ValueError(f"{path}:{lineno}: missing valid time or value for {metric}")
            points.append((metric, ts, value))

    if not points:
        raise ValueError(f"{path}: no usable k6 Point samples found")

    start_ts = min(ts for _, ts, _ in points)
    cutoff = start_ts + warmup_seconds
    kept = [(m, ts, v) for m, ts, v in points if ts >= cutoff]
    if not kept:
        raise ValueError(
            f"{path}: warm-up exclusion ({warmup_seconds}s) discarded all metric samples"
        )

    durations = sorted(v for m, _, v in kept if m == "http_req_duration")
    req_values = [v for m, _, v in kept if m == "http_reqs"]
    fail_values = [v for m, _, v in kept if m == "http_req_failed"]
    window_start = min(ts for _, ts, _ in kept)
    window_end = max(ts for _, ts, _ in kept)
    elapsed = window_end - window_start

    throughput = None
    if req_values and elapsed > 0:
        throughput = sum(req_values) / elapsed

    error_rate = None
    if fail_values:
        error_rate = sum(fail_values) / len(fail_values)

    return {
        "source": path.name,
        "warmup_seconds": warmup_seconds,
        "warmup_applied": warmup_seconds > 0,
        "sample_count": len(durations),
        "p50_ms": _percentile(durations, 50),
        "p95_ms": _percentile(durations, 95),
        "p99_ms": _percentile(durations, 99),
        "throughput_rps": throughput,
        "error_rate": error_rate,
        "warnings": [],
    }


def _load_summary_metrics(path: Path, warmup_seconds: float) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: failed to read valid JSON summary ({exc})") from None
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: summary root must be a JSON object")
    metrics = payload.get("metrics")
    if not isinstance(metrics, dict):
        raise ValueError(f"{path}: missing 'metrics' object")

    def _metric_values(name: str) -> dict[str, Any]:
        entry = metrics.get(name)
        if not isinstance(entry, dict):
            return {}
        values = entry.get("values")
        if isinstance(values, dict):
            return values
        return entry

    dur = _metric_values("http_req_duration")
    reqs = _metric_values("http_reqs")
    failed = _metric_values("http_req_failed")

    if not dur and not reqs and not failed:
        raise ValueError(f"{path}: summary contains none of http_req_duration/reqs/failed")

    warnings: list[str] = []
    if warmup_seconds > 0:
        warnings.append(
            f"{path.name} is an aggregate summary export; warm-up of {warmup_seconds}s "
            "cannot be excluded retroactively"
        )

    # Note: k6 --summary-export emits 'rate' for http_req_failed (0..1) and http_reqs (req/s).
    # p50 corresponds to 'med' (or 'p(50)' if present). Missing keys stay None, never 0.
    p50 = _as_finite_float(dur.get("p(50)"))
    if p50 is None:
        p50 = _as_finite_float(dur.get("med"))

    error_rate = _as_finite_float(failed.get("rate"))
    if error_rate is None:
        error_rate = _as_finite_float(failed.get("value"))

    return {
        "source": path.name,
        "warmup_seconds": warmup_seconds,
        "warmup_applied": False,
        "sample_count": None,
        "p50_ms": p50,
        "p95_ms": _as_finite_float(dur.get("p(95)")),
        "p99_ms": _as_finite_float(dur.get("p(99)")),
        "throughput_rps": _as_finite_float(reqs.get("rate")),
        "error_rate": error_rate,
        "warnings": warnings,
    }


def load_run_metrics(run_dir: Path, *, warmup_seconds: float = 30.0) -> dict[str, Any]:
    """Load metrics from a single run directory."""
    if not run_dir.is_dir():
        raise ValueError(f"{run_dir}: run directory does not exist")

    metadata: dict[str, Any] = {}
    meta_path = run_dir / "metadata.json"
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{meta_path}: invalid metadata JSON ({exc})") from None
        if not isinstance(loaded, dict):
            raise ValueError(f"{meta_path}: metadata root must be a JSON object")
        metadata = loaded

    ndjson_path = run_dir / "k6-samples.ndjson"
    summary_path = run_dir / "k6-summary.json"
    if ndjson_path.is_file():
        result = _load_ndjson_metrics(ndjson_path, warmup_seconds)
    elif summary_path.is_file():
        result = _load_summary_metrics(summary_path, warmup_seconds)
    else:
        raise ValueError(
            f"{run_dir}: expected k6-samples.ndjson or k6-summary.json"
        )

    return {
        "run_dir": str(run_dir),
        "run": metadata.get("run", run_dir.name),
        "experiment": metadata.get("experiment"),
        "version": metadata.get("version"),
        "config_version": metadata.get("config_version"),
        "dry_run": bool(metadata.get("dry_run", False)),
        **result,
    }


def aggregate_runs(
    run_dirs: Sequence[Path], *, warmup_seconds: float = 30.0
) -> dict[str, Any]:
    """Aggregate one or more run directories and compute median metrics across runs."""
    if warmup_seconds < 0 or not math.isfinite(warmup_seconds):
        raise ValueError("warmup_seconds must be a finite non-negative number")
    if not run_dirs:
        raise ValueError("At least one run directory is required")

    runs = [load_run_metrics(Path(d), warmup_seconds=warmup_seconds) for d in run_dirs]
    warnings: list[str] = []
    for run in runs:
        warnings.extend(run["warnings"])
    if any(run["dry_run"] for run in runs):
        warnings.append("One or more inputs are dry-run outputs, not measured experiment data")

    return {
        "run_count": len(runs),
        "warmup_seconds": warmup_seconds,
        "median": {
            "p50_ms": _median_or_none([r["p50_ms"] for r in runs]),
            "p95_ms": _median_or_none([r["p95_ms"] for r in runs]),
            "p99_ms": _median_or_none([r["p99_ms"] for r in runs]),
            "throughput_rps": _median_or_none([r["throughput_rps"] for r in runs]),
            "error_rate": _median_or_none([r["error_rate"] for r in runs]),
        },
        "runs": runs,
        "warnings": warnings,
    }


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _fmt(value: float | None, suffix: str = "") -> str:
    return "n/a" if value is None else f"{value:.3f}{suffix}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dirs", nargs="+", type=Path, help="One or more run result dirs")
    parser.add_argument(
        "--warmup-seconds",
        type=float,
        default=30.0,
        help="Warm-up duration to discard from timestamped samples (default: 30)",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument("--output", type=Path, help="Atomically write JSON output to file")
    args = parser.parse_args(argv)

    try:
        result = aggregate_runs(args.run_dirs, warmup_seconds=args.warmup_seconds)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    rendered_json = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        _atomic_write_text(args.output, rendered_json)

    for warning in result["warnings"]:
        print(f"WARNING: {warning}", file=sys.stderr)

    if args.json:
        print(rendered_json, end="")
    else:
        med = result["median"]
        print(
            f"Aggregated {result['run_count']} run(s) "
            f"(warmup={result['warmup_seconds']}s): "
            f"p50={_fmt(med['p50_ms'], 'ms')} "
            f"p95={_fmt(med['p95_ms'], 'ms')} "
            f"p99={_fmt(med['p99_ms'], 'ms')} "
            f"throughput={_fmt(med['throughput_rps'], 'rps')} "
            f"error_rate={_fmt(med['error_rate'])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
