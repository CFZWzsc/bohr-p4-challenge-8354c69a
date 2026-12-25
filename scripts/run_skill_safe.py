#!/usr/bin/env python3
"""Three-state safe entrypoint wrapper for SignalAnomalyForge (normal / missing / empty exit 0)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

sys.dont_write_bytecode = True

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from signal_anomaly_forge import ForgeSyncController  # noqa: E402


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="run_skill_safe.py",
        description="Safe deterministic wrapper for SignalAnomalyForge across normal, missing, and empty inputs.",
    )
    ap.add_argument("--case", type=Path, default=None, help="Path to case.json or input directory.")
    ap.add_argument("--input", type=Path, default=None, help="Alias for --case.")
    ap.add_argument("--work", type=Path, default=None, help="Scratch directory for intermediate digest.")
    ap.add_argument("--output", "--out", dest="output", type=Path, default=Path("/app/output/result.json"), help="Output result.json path or directory.")
    args = ap.parse_args(list(sys.argv[1:] if argv is None else argv))

    source_target = args.case or args.input or Path("/input/case.json")
    out_target = args.output
    work_dir = args.work or ((out_target.parent if out_target.suffix.lower() == ".json" else out_target) / "_work")

    ctrl = ForgeSyncController()
    try:
        outcome, res_doc = ctrl.run_safe_fallback(source_target, work_dir, out_target)
        print(
            json.dumps(
                {
                    "wrapper": "run_skill_safe",
                    "case_id": res_doc.get("case_id", outcome.case_id),
                    "status": res_doc.get("status", outcome.status),
                    "ok": outcome.ok,
                    "result_json_bytes": outcome.result_json_bytes,
                },
                ensure_ascii=False,
            )
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        dest = out_target if out_target.suffix.lower() == ".json" else (out_target / "result.json")
        dest.parent.mkdir(parents=True, exist_ok=True)
        fallback = {
            "case_id": "safe-fallback-error",
            "status": "failed",
            "summary": f"Recovered gracefully from runtime error ({type(exc).__name__}): {exc}",
            "sources": [],
            "uncertainties": [f"Unhandled error trapped cleanly: {type(exc).__name__}"],
            "change_records": ["Emitted safe fallback JSON payload without non-zero crash."],
        }
        dest.write_text(json.dumps(fallback, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"wrapper": "run_skill_safe", "status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
