#!/usr/bin/env python3
"""Build a deterministic provider archive and print its SHA-256."""

from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="dist/fire_tv_audio_source.zip")
    args = parser.parse_args()
    output = ROOT / args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    files = [
        ROOT / "providers/fire_tv_audio_source/__init__.py",
        ROOT / "providers/fire_tv_audio_source/manifest.json",
    ]
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(files[0], "fire_tv_audio_source/__init__.py")
        archive.write(files[1], "fire_tv_audio_source/manifest.json")
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    (output.with_suffix(output.suffix + ".sha256")).write_text(f"{digest}  {output.name}\n")
    print(json.dumps({"artifact": str(output), "sha256": digest}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
