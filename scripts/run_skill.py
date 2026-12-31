#!/usr/bin/env python3
"""Clean-room Paradigm-1 Split-Turn CLI for LabTraceAudit (Wave-4 / D0006)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

sys.dont_write_bytecode = True

_SCRIPT_DIR = Path(__file__).resolve().parent
_SKILL_ROOT = _SCRIPT_DIR.parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from lab_audit_core import extract_turn1_chunks, finalize_split_turn, run_builtin_selftest  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="run_skill.py",
        description="Split-Turn experimental trace/workbook/paired-CV anomaly auditor (Paradigm 1).",
    )
    ap.add_argument(
        "action",
        nargs="?",
        choices=("extract", "run", "prepare", "verify", "finalize"),
        default=None,
    )
    ap.add_argument("--input", type=Path, default=None, help="Input directory containing case.json or input.json.")
    ap.add_argument("--case", type=Path, default=None, help="Explicit case JSON path or directory.")
    ap.add_argument("--work", type=Path, default=None, help="Scratch directory for lab_v4_*.json chunks & synthesis.")
    ap.add_argument("--output", type=Path, default=None, help="Output directory for result.json and companion files.")
    ap.add_argument("--finalize", action="store_true", help="Run Turn-4 non-destructive merge and invariant gate.")
    ap.add_argument("--autofix", action="store_true", help="Enforce compact byte budget and terminal status upgrade.")
    ap.add_argument("--selftest", action="store_true", help="Execute 4-turn mock pipeline self-checks.")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    try:
        ns = _build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))

        if ns.selftest:
            report = run_builtin_selftest(_SKILL_ROOT)
            print(json.dumps(report, ensure_ascii=False))
            return 0 if report.get("all_pass") else 1

        target_in = ns.case if ns.case is not None else ns.input
        if target_in is None:
            target_in = Path("/input")
        out_dir = ns.output if ns.output is not None else Path("/app/output")
        work_dir = ns.work if ns.work is not None else (out_dir.parent / "work")

        if ns.finalize or ns.action in ("verify", "finalize"):
            report = finalize_split_turn(target_in, work_dir, out_dir, autofix=bool(ns.autofix or True))
            print(json.dumps(report, ensure_ascii=False))
            return 0

        report = extract_turn1_chunks(target_in, work_dir, out_dir)
        print(json.dumps(report, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}",
                    "signal": "DONE_STOP_NOW",
                },
                ensure_ascii=False,
            )
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
