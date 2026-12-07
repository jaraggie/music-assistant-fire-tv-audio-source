#!/usr/bin/env python3
"""Validate a redacted live feedback-loop evidence document."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REQUIRED_CHECKS = {
    "source_discovery",
    "cold_selection",
    "post_expiry_selection",
    "same_source_reuse",
    "source_isolation",
    "probe_side_effects",
    "rollback",
}
SECRET_PATTERN = re.compile(r"(?i)(bearer\s+[a-z0-9._-]+|token\s*[:=]|password\s*[:=]|secret\s*[:=])")


def run_tests() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/validate.py"], cwd=ROOT, check=False
    )
    if result.returncode:
        raise SystemExit(result.returncode)


def validate_evidence(path: Path) -> None:
    if not path.is_absolute():
        path = ROOT / path
    raw = path.read_text()
    if SECRET_PATTERN.search(raw):
        raise SystemExit("evidence appears to contain a credential-like value")
    evidence = json.loads(raw)
    checks = evidence.get("checks")
    if not isinstance(checks, dict):
        raise SystemExit("evidence must contain a checks object")
    missing = sorted(REQUIRED_CHECKS - checks.keys())
    if missing:
        raise SystemExit(f"evidence missing checks: {', '.join(missing)}")
    if any(not isinstance(checks[name], dict) for name in REQUIRED_CHECKS):
        raise SystemExit("each feedback check must be an object")
    failed = sorted(name for name in REQUIRED_CHECKS if checks[name].get("status") != "pass")
    if failed:
        raise SystemExit(f"feedback loop has failing checks: {', '.join(failed)}")
    physical = evidence.get("physical_audio")
    if not isinstance(physical, dict) or physical.get("status") not in {"pass", "unknown", "not_run"}:
        raise SystemExit("physical_audio must be explicitly classified")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    run_tests()
    if args.evidence:
        validate_evidence(args.evidence)
        print(f"PASS: validated redacted feedback evidence {args.evidence}")
    else:
        print("PASS: local validation complete; no live evidence supplied")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
