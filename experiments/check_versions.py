"""Verify that all configured /ready endpoints report identical VERSION and CONFIG_VERSION."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen


def _nonempty_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _validate_timeout(timeout: float) -> None:
    if not isinstance(timeout, int | float) or isinstance(timeout, bool):
        raise ValueError("timeout must be a finite positive number")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite positive number")


def _normalize_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{raw!r}: readiness URL must use http:// or https:// scheme")
    return url


def fetch_readiness(url: str, *, timeout: float = 3.0) -> dict[str, Any]:
    """Fetch and validate a single /ready JSON response."""
    _validate_timeout(timeout)
    normalized = _normalize_url(url)
    try:
        with urlopen(normalized, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            body = response.read()
    except HTTPError as exc:
        raise RuntimeError(f"{normalized}: HTTP {exc.code}") from None
    except (URLError, OSError) as exc:
        raise RuntimeError(f"{normalized}: unreachable ({exc})") from None

    if status != 200:
        raise RuntimeError(f"{normalized}: unexpected HTTP {status}")

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{normalized}: invalid JSON response ({exc})") from None

    if not isinstance(payload, dict):
        raise RuntimeError(f"{normalized}: readiness response must be a JSON object")

    version = _nonempty_str(payload.get("VERSION"))
    config_version = _nonempty_str(payload.get("CONFIG_VERSION"))
    if version is None:
        raise RuntimeError(f"{normalized}: missing or empty VERSION")
    if config_version is None:
        raise RuntimeError(f"{normalized}: missing or empty CONFIG_VERSION")

    return {
        "url": normalized,
        "instance": _nonempty_str(payload.get("instance")) or normalized,
        "VERSION": version,
        "CONFIG_VERSION": config_version,
        "status": _nonempty_str(payload.get("status")) or "unknown",
    }


def check_versions(urls: Sequence[str], *, timeout: float = 3.0) -> dict[str, Any]:
    """Check readiness across URLs and return the agreed version summary."""
    _validate_timeout(timeout)
    cleaned: list[str] = []
    seen: set[str] = set()
    duplicates: list[str] = []
    for raw in urls:
        if not raw.strip():
            continue
        normalized = _normalize_url(raw)
        if normalized in seen:
            duplicates.append(normalized)
        else:
            seen.add(normalized)
            cleaned.append(normalized)
    if duplicates:
        raise ValueError(
            "Duplicate readiness URL(s) detected: " + ", ".join(duplicates)
        )
    if not cleaned:
        raise ValueError("At least one readiness URL is required")

    observations = [fetch_readiness(url, timeout=timeout) for url in cleaned]
    first = observations[0]
    mismatches: list[str] = []
    for item in observations[1:]:
        if item["VERSION"] != first["VERSION"]:
            mismatches.append(
                f"{item['instance']} ({item['url']}): VERSION={item['VERSION']!r} "
                f"!= {first['instance']}: VERSION={first['VERSION']!r}"
            )
        if item["CONFIG_VERSION"] != first["CONFIG_VERSION"]:
            mismatches.append(
                f"{item['instance']} ({item['url']}): CONFIG_VERSION={item['CONFIG_VERSION']!r} "
                f"!= {first['instance']}: CONFIG_VERSION={first['CONFIG_VERSION']!r}"
            )
    if mismatches:
        raise RuntimeError("Version mismatch detected:\n  " + "\n  ".join(mismatches))

    return {
        "version": first["VERSION"],
        "config_version": first["CONFIG_VERSION"],
        "instances": observations,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs="+", help="One or more /ready endpoint URLs")
    parser.add_argument("--timeout", type=float, default=3.0, help="Per-request timeout (s)")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args(argv)

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print("--timeout must be a finite positive number", file=sys.stderr)
        return 2

    try:
        summary = check_versions(args.urls, timeout=args.timeout)
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(
            f"OK: {len(summary['instances'])} instance(s) report "
            f"VERSION={summary['version']} CONFIG_VERSION={summary['config_version']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
