#!/usr/bin/env python3
"""Thin CLI entrypoint for exp-anomaly-forensics-studio (strict stdout <= 2,048 B, stderr = 0 B)."""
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

from forensic_exp_kit import (  # noqa: E402
    DiagnosticSuiteRunner,
    execute_oneshot_audit,
    prepare_forensic_workspace,
    verify_deliverable_bundle,
)

STDOUT_LIMIT_BYTES = 2048


def _print_bounded_json(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if len(line.encode("utf-8")) <= STDOUT_LIMIT_BYTES:
        print(line)
        return
    trimmed = dict(obj)
    for k in ("checks", "fail_reasons", "prerendered", "primary_sources", "output_contract_keys"):
        if k in trimmed and isinstance(trimmed[k], list) and len(trimmed[k]) > 6:
            trimmed[k] = trimmed[k][:6]
    line2 = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
    if len(line2.encode("utf-8")) <= STDOUT_LIMIT_BYTES:
        print(line2)
        return
    minimal = {
        "ok": obj.get("ok", obj.get("all_pass")),
        "mode": obj.get("mode", "cli"),
        "case_id": obj.get("case_id", ""),
        "status": obj.get("status", obj.get("input_state", "")),
        "passed": obj.get("passed"),
        "total": obj.get("total"),
    }
    print(json.dumps(minimal, ensure_ascii=False, separators=(",", ":")))


def _make_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="run_skill.py",
        description="exp-anomaly-forensics-studio: multimodal experimental interpretation, 6-archetype anomaly forensics, SAMPL 5-tuple inference & non-destructive contract gate.",
    )
    ap.add_argument("--selftest", action="store_true", help="Run 12-case multimodal & adversarial self-test suite.")
    ap.add_argument("--input", type=Path, default=None, help="Input directory for direct oneshot execution.")
    ap.add_argument("--case", type=Path, default=None, help="Explicit case.json path for direct oneshot execution.")
    ap.add_argument("--work", type=Path, default=None, help="Working directory for audit_brief.md & source_extracts.md.")
    ap.add_argument("--output", type=Path, default=None, help="Output directory or result.json path.")

    sub = ap.add_subparsers(dest="stage")

    for alias in ("prepare", "profile", "ingest"):
        sp = sub.add_parser(alias, help="Decode multimodal inputs, pre-render CSV/JSON companions, and build <=6.25 KB audit_brief.md.")
        sp.add_argument("--input", type=Path, required=True)
        sp.add_argument("--work", type=Path, required=True)
        sp.add_argument("--output", type=Path, default=None)

    for alias in ("verify", "audit"):
        sv = sub.add_parser(alias, help="Non-destructively validate report & result.json against contract, SAMPL, quote, and epistemic rules.")
        sv.add_argument("--input", type=Path, required=True)
        sv.add_argument("--work", type=Path, required=True)
        sv.add_argument("--output", type=Path, required=True)
        sv.add_argument("--autofix", action="store_true", help="Snap >=0.90 quotes & losslessly compact >21.5 KB result.json.")

    so = sub.add_parser("oneshot", help="Run end-to-end deterministic ingest, analysis, synthesis, and verification.")
    so.add_argument("--input", type=Path, required=True)
    so.add_argument("--work", type=Path, default=None)
    so.add_argument("--output", type=Path, required=True)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = _make_parser()
    ns = ap.parse_args(list(sys.argv[1:] if argv is None else argv))

    if ns.selftest:
        rep = DiagnosticSuiteRunner(_PKG_ROOT).run_all()
        _print_bounded_json(rep)
        return 0 if rep["all_pass"] else 1

    match ns.stage:
        case "prepare" | "profile" | "ingest":
            summary = prepare_forensic_workspace(ns.input, ns.work, ns.output)
            _print_bounded_json(summary)
            return 0
        case "verify" | "audit":
            outcome, _ = verify_deliverable_bundle(ns.input, ns.work, ns.output, autofix=bool(ns.autofix))
            payload = outcome.to_compact_dict()
            payload["mode"] = "verify"
            _print_bounded_json(payload)
            return 0
        case "oneshot":
            wdir = ns.work if ns.work is not None else (ns.output.parent / "work")
            outcome, _ = execute_oneshot_audit(ns.input, wdir, ns.output)
            payload = outcome.to_compact_dict()
            payload["mode"] = "oneshot"
            _print_bounded_json(payload)
            return 0
        case _:
            pass

    if ns.case is not None and ns.output is not None:
        wdir = ns.work if ns.work is not None else (ns.output.parent / "work")
        outcome, _ = execute_oneshot_audit(ns.case.parent, wdir, ns.output, explicit_case=ns.case)
        payload = outcome.to_compact_dict()
        payload["mode"] = "case_oneshot"
        _print_bounded_json(payload)
        return 0

    if ns.input is not None and ns.output is not None:
        wdir = ns.work if ns.work is not None else (ns.output.parent / "work")
        outcome, _ = execute_oneshot_audit(ns.input, wdir, ns.output)
        payload = outcome.to_compact_dict()
        payload["mode"] = "oneshot"
        _print_bounded_json(payload)
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
