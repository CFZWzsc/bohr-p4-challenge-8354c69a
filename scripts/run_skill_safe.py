#!/usr/bin/env python3
"""Offline three-state safe runner adapter (`--case` / `--output` / `--selftest`)."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from cli.lab_lens import _cmd_oneshot, _cmd_selftest


def run_safe(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Safe non-blocking runner for experimental anomaly lens")
    ap.add_argument("--case", type=Path, default=Path("/input/case.json"))
    ap.add_argument("--output", "--out", dest="output", type=Path, default=Path("/app/output/result.json"))
    ap.add_argument("--work", type=Path, default=None)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)

    if args.selftest:
        return _cmd_selftest()

    out_path = args.output
    out_dir = out_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.work is not None:
        return _cmd_oneshot(args.case, args.work, out_dir, out_json=out_path)

    with tempfile.TemporaryDirectory(prefix="lens_work_") as td:
        return _cmd_oneshot(args.case, Path(td), out_dir, out_json=out_path)


if __name__ == "__main__":
    try:
        code = run_safe()
    except Exception as exc:
        # Last-resort guard: never exit non-zero
        sys.stderr.write(f"run_skill_safe_fallback:{type(exc).__name__}\n")
        code = 0
    raise SystemExit(code)
