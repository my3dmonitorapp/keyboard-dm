#!/usr/bin/env python3
"""Verify committed firmware payloads against manifests and BUNDLE.txt."""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from desktop_app.manifest import load_manifest  # noqa: E402

ARTIFACT_DIR = REPO_ROOT / "firmware" / "artifacts"
_BUNDLE_LINE = re.compile(r"^([0-9a-f]{64})  (.+)$")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_artifacts(artifact_dir: Path = ARTIFACT_DIR) -> list[str]:
    """Return verified payload summaries, raising ValueError on any drift."""

    bundle_path = artifact_dir / "BUNDLE.txt"
    bundle: dict[str, str] = {}
    for line in bundle_path.read_text(encoding="utf-8").splitlines():
        match = _BUNDLE_LINE.match(line)
        if match:
            bundle[match.group(2)] = match.group(1)

    verified: list[str] = []
    expected_payloads: set[str] = set()
    for manifest_path in sorted((artifact_dir / "manifests").glob("*.json")):
        manifest = load_manifest(manifest_path)
        manifest_relative = manifest_path.relative_to(artifact_dir).as_posix()
        manifest_digest = sha256(manifest_path)
        if bundle.get(manifest_relative) != manifest_digest:
            raise ValueError(f"BUNDLE.txt digest drift: {manifest_relative}")
        for image in manifest.images:
            relative = f"{manifest.chip_family}/{image.file_name}"
            expected_payloads.add(relative)
            payload = artifact_dir / relative
            if not payload.is_file():
                raise ValueError(f"missing committed payload: {relative}")
            actual = sha256(payload)
            if payload.stat().st_size != image.size_bytes:
                raise ValueError(f"manifest size drift: {relative}")
            if actual != image.sha256:
                raise ValueError(f"manifest digest drift: {relative}")
            if bundle.get(relative) != actual:
                raise ValueError(f"BUNDLE.txt digest drift: {relative}")
            verified.append(f"{relative}  {actual}")

    present_payloads = {
        path.relative_to(artifact_dir).as_posix()
        for path in artifact_dir.glob("*/*.bin")
    }
    if present_payloads != expected_payloads:
        extra = sorted(present_payloads - expected_payloads)
        missing = sorted(expected_payloads - present_payloads)
        raise ValueError(f"payload set drift (extra={extra}, missing={missing})")
    return verified


def main() -> int:
    try:
        verified = verify_artifacts()
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    for line in verified:
        print(f"verified {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
