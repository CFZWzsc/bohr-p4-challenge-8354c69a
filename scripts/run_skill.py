#!/usr/bin/env python3
"""Thin CLI entrypoint for exp-anomaly-sampl-auditor (stdout strictly <= 2,048 bytes)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

sys.dont_write_bytecode = True

_SCRIPT_DIR = Path(__file__).resolve().parent
_PKG_ROOT = _SCRIPT_DIR.parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from exp_signal_audit import (  # noqa: E402
    AdversarialSelfTestRunner,
    prepare_audit_workspace,
    run_oneshot_pipeline,
    verify_audit_deliverables,
)

STDOUT_CAP_BYTES = 2048


def _emit_compact_json(payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    raw = text.encode("utf-8")
    if len(raw) <= STDOUT_CAP_BYTES:
        print(text)
        return
    # Trim auxiliary lists only if stdout would exceed 2 KB cap
    slim = dict(payload)
    for k in ("checks", "fail_reasons", "prerendered", "primary_data_sources", "output_contract_keys"):
        if k in slim and isinstance(slim[k], list) and len(slim[k]) > 6:
            slim[k] = slim[k][:6]
    text2 = json.dumps(slim, ensure_ascii=False, separators=(",", ":"))
    print(text2.encode("utf-8")[: STDOUT_CAP_BYTES - 16].decode("utf-8", errors="ignore"))


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="run_skill.py",
        description="exp-anomaly-sampl-auditor: multi-modal signal profiling, SAMPL 5-tuple engine & contract gate.",
    )
    ap.add_argument("--selftest", action="store_true", help="Run built-in adversarial self-test suite.")
    ap.add_argument("--input", type=Path, default=None, help="Input directory for direct oneshot execution.")
    ap.add_argument("--case", type=Path, default=None, help="Explicit case.json path for direct oneshot execution.")
    ap.add_argument("--work", type=Path, default=None, help="Working directory for brief & extracted paper text.")
    ap.add_argument("--output", type=Path, default=None, help="Output directory or result.json path.")

    sub = ap.add_subparsers(dest="cmd")

    for alias in ("profile", "prepare"):
        sp = sub.add_parser(alias, help="Decode multi-modal inputs, compute curve/SAMPL metrics, and render brief.")
        sp.add_argument("--input", type=Path, required=True)
        sp.add_argument("--work", type=Path, required=True)
        sp.add_argument("--output", type=Path, default=None)

    for alias in ("verify", "audit"):
        sv = sub.add_parser(alias, help="Non-destructively verify report & result.json against contract and SAMPL rules.")
        sv.add_argument("--input", type=Path, required=True)
        sv.add_argument("--work", type=Path, required=True)
        sv.add_argument("--output", type=Path, required=True)
        sv.add_argument("--autofix", action="store_true", help="Snap >=0.90 quotes & losslessly compact >21.5 KB result.json.")

    so = sub.add_parser("oneshot", help="Run end-to-end profile, synthesize, and verify pipeline.")
    so.add_argument("--input", type=Path, required=True)
    so.add_argument("--work", type=Path, default=None)
    so.add_argument("--output", type=Path, required=True)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(list(sys.argv[1:] if argv is None else argv))

    if args.selftest:
        report = AdversarialSelfTestRunner(_PKG_ROOT).run_all()
        _emit_compact_json(report)
        return 0 if report["all_pass"] else 1

    match args.cmd:
        case "profile" | "prepare":
            summary = prepare_audit_workspace(args.input, args.work, args.output)
            _emit_compact_json(summary)
            return 0
        case "verify" | "audit":
            outcome, _ = verify_audit_deliverables(args.input, args.work, args.output, autofix=bool(args.autofix))
            payload = outcome.to_summary_dict()
            payload["mode"] = "verify"
            _emit_compact_json(payload)
            return 0
        case "oneshot":
            wdir = args.work if args.work is not None else (args.output.parent / "work")
            outcome, _ = run_oneshot_pipeline(args.input, wdir, args.output)
            payload = outcome.to_summary_dict()
            payload["mode"] = "oneshot"
            _emit_compact_json(payload)
            return 0
        case _:
            pass

    if args.case is not None and args.output is not None:
        wdir = args.work if args.work is not None else (args.output.parent / "work")
        outcome, _ = run_oneshot_pipeline(args.case.parent, wdir, args.output, explicit_case_file=args.case)
        payload = outcome.to_summary_dict()
        payload["mode"] = "case_oneshot"
        _emit_compact_json(payload)
        return 0

    if args.input is not None and args.output is not None:
        wdir = args.work if args.work is not None else (args.output.parent / "work")
        outcome, _ = run_oneshot_pipeline(args.input, wdir, args.output)
        payload = outcome.to_summary_dict()
        payload["mode"] = "oneshot"
        _emit_compact_json(payload)
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
