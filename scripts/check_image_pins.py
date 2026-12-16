#!/usr/bin/env python3
"""Verify all Dockerfiles and Compose files use pinned image tags (no :latest)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", ".venv", "venv", "node_modules"}

DOCKERFILE_FROM_RE = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)", re.IGNORECASE)
COMPOSE_IMAGE_RE = re.compile(r"^\s*image\s*:\s*['\"]?([^'\"\s#]+)", re.IGNORECASE)


def check_image_ref(ref: str, path: Path, line_no: int) -> str | None:
    if ref.lower() == "scratch" or ref.startswith("${"):
        return None
    # Allow digest-pinned images or explicit version tags (not :latest)
    if "@sha256:" in ref:
        return None
    last_segment = ref.rsplit("/", 1)[-1]
    if ":" not in last_segment:
        return f"{path}:{line_no}: unpinned image '{ref}' (missing tag)"
    tag = last_segment.split(":", 1)[1]
    if tag.lower() == "latest":
        return f"{path}:{line_no}: ':latest' tag is forbidden ('{ref}')"
    return None


def main() -> int:
    errors: list[str] = []

    for path in ROOT.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts) or not path.is_file():
            continue

        is_dockerfile = path.name == "Dockerfile" or path.name.startswith("Dockerfile.")
        is_compose = (
            path.parent.name == "compose"
            and path.suffix in {".yml", ".yaml"}
        )

        if not (is_dockerfile or is_compose):
            continue

        pattern = DOCKERFILE_FROM_RE if is_dockerfile else COMPOSE_IMAGE_RE
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = pattern.match(line)
            if match:
                err = check_image_ref(match.group(1), path.relative_to(ROOT), idx)
                if err:
                    errors.append(err)

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print("Image pin check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
