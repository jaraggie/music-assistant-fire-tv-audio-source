#!/usr/bin/env python3
"""Run credential-free provider and manifest validation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "providers/fire_tv_audio_source/manifest.json"
STRINGS = ROOT / "providers/fire_tv_audio_source/strings.json"


def validate_manifest() -> None:
    manifest = json.loads(MANIFEST.read_text())
    strings = json.loads(STRINGS.read_text())
    if not isinstance(strings, dict):
        raise SystemExit("provider strings must be a JSON object")
    required = {"type", "domain", "name", "description", "documentation", "requirements"}
    missing = sorted(required - manifest.keys())
    if missing:
        raise SystemExit(f"manifest missing required fields: {', '.join(missing)}")
    if manifest["type"] != "plugin" or manifest["domain"] != "fire_tv_audio_source":
        raise SystemExit("manifest provider identity is invalid")
    if manifest["requirements"] != []:
        raise SystemExit("runtime requirements must remain empty for this provider")


def main() -> int:
    validate_manifest()
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
        cwd=ROOT,
        check=False,
    )
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
