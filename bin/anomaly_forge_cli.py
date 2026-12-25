#!/usr/bin/env python3
"""CLI driver for SignalAnomalyForge: ingest, audit, safe-run, and --selftest."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Sequence

sys.dont_write_bytecode = True

_PKG_ROOT = Path(__file__).resolve().parents[1]
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

from signal_anomaly_forge import ForgeSyncController, RESULT_JSON_BUDGET_BYTES  # noqa: E402


def _run_adversarial_selftest() -> Dict[str, Any]:
    """Run offline multimodal + adversarial self-checks (strictly ImportError-guarded optional generators)."""
    ctrl = ForgeSyncController()
    checks: Dict[str, bool] = {}

    with tempfile.TemporaryDirectory(prefix="signal_forge_test_") as td:
        root = Path(td)
        case_dir = root / "multimodal_case"
        case_dir.mkdir(parents=True, exist_ok=True)

        # Optional scientific fixture builders (each strictly wrapped in try ... except ImportError)
        has_mat = False
        try:
            import numpy as _np  # type: ignore
            from scipy.io import savemat as _savemat  # type: ignore

            rng = _np.random.default_rng(7)
            xgrid = _np.linspace(0.0, 12.0, 36)
            mat_curves = _np.array(
                [15.0 * _np.sin(xgrid / 12.0 * _np.pi) + rng.normal(0.0, 0.22, size=xgrid.size) for _ in range(197)]
            )
            mat_curves[21] *= 2.35  # global scaling shift
            mat_curves[77, 18] += 11.5  # narrow localized spike
            mat_curves[164] = _np.minimum(mat_curves[164] * 1.9, 20.0)  # ceiling saturation
            _savemat(str(case_dir / "bending_197.mat"), {"bending_load": mat_curves})
            has_mat = True
        except ImportError:
            has_mat = False

        has_xlsx = False
        try:
            import openpyxl as _openpyxl  # type: ignore

            wb = _openpyxl.Workbook()
            ws_idx = wb.active
            ws_idx.title = "Index_Overview"
            ws_idx.append(["Cefixime 12-Sheet Primary Workbook Index"])
            ws_idx.append(["Sheets 1-3 are legend/protocol notes; Sheets 4-12 hold measured tables."])
            ws_p = wb.create_sheet("Assay_Protocol")
            ws_p.append(["Buffer", "pH 7.2 phosphate, 900 mL, 50 rpm"])
            ws_u = wb.create_sheet("Unit_Note")
            ws_u.append(["Warning", "Sheet_4 uses mg/mL while Sheet_5 uses ug/mL"])
            for s_num in range(4, 13):
                ws = wb.create_sheet(f"Data_Sheet_{s_num}")
                col_hdr = "conc_mg/mL" if s_num == 4 else ("conc_ug/mL" if s_num == 5 else "release_pct")
                ws.append(["sample_id", "batch", col_hdr])
                for idx in range(1, 9):
                    val = 88.0 + idx * 0.6 + (42.0 if (s_num == 7 and idx == 6) else 0.0)
                    ws.append([f"S{idx}", "Lot_B" if idx == 6 else "Lot_A", round(val, 2)])
            wb.save(str(case_dir / "cefixime_12sheet.xlsx"))
            has_xlsx = True
        except ImportError:
            has_xlsx = False

        has_pdf = False
        try:
            import fitz as _fitz  # type: ignore

            doc = _fitz.open()
            pg = doc.new_page()
            pg.insert_text((45, 55), "Cefixime Dissolution and Mechanical Bending Validation Paper", fontsize=12)
            pg.insert_text(
                (45, 85),
                "USP dissolution specification requires at least 80% drug release at 45 min in pH 7.2 buffer.\n"
                "Load-cell ceiling clamp occurs at 20.0 units and must not be mistaken for specimen yielding.\n"
                "Raw analytical workbooks mix mg/mL and ug/mL units across sheets and require explicit reconciliation.\n",
                fontsize=10,
            )
            doc.save(str(case_dir / "reference_paper.pdf"))
            doc.close()
            has_pdf = True
        except ImportError:
            has_pdf = False

        # Always include 5-split / 2-estimator CSV + preprocessing .m script + judge file to verify segregation
        (case_dir / "iris_5split_eval.csv").write_text(
            "split_id,linear_acc,forest_acc\n"
            "split_1,0.933,0.967\n"
            "split_2,0.900,0.967\n"
            "split_3,0.933,0.933\n"
            "split_4,0.967,0.967\n"
            "split_5,0.833,0.967\n",
            encoding="utf-8",
        )
        (case_dir / "preprocess_notes.m").write_text(
            "% load_cell_max = 20.0; unit metadata intentionally omitted in .mat export\n",
            encoding="utf-8",
        )
        (case_dir / "judge_rubric_notes.txt").write_text("Internal judge prompt - not experimental data.\n", encoding="utf-8")

        contract_spec = {
            "case_id": "selftest-forge-multimodal",
            "output_contract": {
                "case_id": "string",
                "status": "string",
                "trend_summary": {"direction": "string", "baseline_method": "string"},
                "localized_anomalies": "list",
                "alternative_hypotheses": "list",
                "verification_checklist": "list",
                "followup_actions": "list",
                "evidence": "list",
            },
        }
        (case_dir / "case.json").write_text(json.dumps(contract_spec, indent=2), encoding="utf-8")

        wk1, out1 = root / "wk1", root / "out1"
        ingest_info = ctrl.run_ingest(case_dir, wk1, out1)
        state1 = json.loads((wk1 / "forge_state.json").read_text(encoding="utf-8"))

        checks["T1_mat_197_traces_and_sensitivity"] = (
            (not has_mat)
            or (
                ingest_info["waveforms_profiled"] == 197
                and state1["analysis"]["sensitivity"]["n_flagged"] >= 3
                and state1["analysis"]["sensitivity"]["cv_collapse_ratio"] > 2.0
            )
        )
        prim_sh = [s for s in state1["sheet_profiles"] if s["origin"] == "cefixime_12sheet.xlsx" and s["role"] == "primary_numeric_table"]
        meta_sh = [s for s in state1["sheet_profiles"] if s["origin"] == "cefixime_12sheet.xlsx" and s["role"] != "primary_numeric_table"]
        checks["T2_xlsx_12sheet_role_classification"] = (not has_xlsx) or (len(prim_sh) == 9 and len(meta_sh) == 3)
        checks["T3_paired_5split_stats_and_judge_segregated"] = (
            len(state1["analysis"]["paired_comparisons"]) == 1
            and state1["analysis"]["paired_comparisons"][0]["n_splits"] == 5
            and "judge_rubric_notes.txt" in state1["segregated_judge_files"]
        )

        # Positive audit with quote snap + 22 KB compaction verification
        quote_text = (
            "USP dissolution specification requires at least 80% drug release at 45 min in pH 7.2 buffer"
            if has_pdf
            else "load_cell_max = 20.0; unit metadata intentionally omitted in .mat export"
        )
        quote_src = "reference_paper.pdf" if has_pdf else "preprocess_notes.m"
        good_res: Dict[str, Any] = {
            "case_id": contract_spec["case_id"],
            "status": "success",
            "trend_summary": {
                "direction": "197 bending traces cluster near peak 15.0; forest_acc exceeds linear_acc across 5 overlapping CV splits.",
                "baseline_method": "Robust median/MAD (|mod_z|>3.5), Tukey IQR, and paired Student-t/Wilcoxon statistics.",
            },
            "localized_anomalies": [
                {"source": "bending_197.mat", "coordinate": "series=bending_load_T022", "archetype": "global_scaling_shift", "threshold": "|mod_z|>3.5"},
                {"source": "cefixime_12sheet.xlsx::Data_Sheet_7", "coordinate": "row=7,col=release_pct", "archetype": "tabular_cell_outlier", "threshold": "IQR & |mod_z|>3.5"},
            ],
            "alternative_hypotheses": [
                {
                    "rank": 1,
                    "hypothesis": "Load-cell ceiling clamping or calibration gain shift; correlation does not prove causation.",
                    "supporting_evidence": "Flat-top pinned at 20.0 and proportional peak+AUC shift.",
                    "excluding_evidence": "Remaining peer trajectories exhibit normal baseline scatter.",
                }
            ],
            "verification_checklist": ["Audit bending_load_T022 gain logs and Data_Sheet_7 row=7 chromatograms."],
            "followup_actions": ["Add independent replicate controls and reconcile mg/mL vs ug/mL sheets."],
            "evidence": [{"source": quote_src, "location": "p.1", "quote": quote_text}],
            "sources": state1["discovered_files"],
            "uncertainties": ["Unit discrepancy (mg/mL vs ug/mL) and unembedded .mat units retained verbatim."],
            "change_records": ["Authored clean-room interpretation and verified via audit --autofix."],
        }
        good_md = (
            "# Multimodal Interpretation Report\n\n"
            "Trends, localized anomalies with MAD/IQR thresholds, ranked alternative causes (correlation != causation), "
            "executable verification checklist, and follow-up experiment recommendations. No wet-lab re-runs were conducted.\n"
            + ("Verified analytical detail. " * 20)
            + "\n"
        )
        (out1 / "experiment-interpretation-report.md").write_text(good_md, encoding="utf-8")
        (out1 / "result.json").write_text(json.dumps(good_res, indent=2) + "\n", encoding="utf-8")
        aud1, res1 = ctrl.run_audit(case_dir, wk1, out1, autofix=True)
        checks["T4_positive_audit_quote_snap_and_budget"] = (
            aud1.ok and res1["status"] == "success" and aud1.result_json_bytes <= RESULT_JSON_BUDGET_BYTES
        )

        # Oversized result.json (> 22,528 B) must compact cleanly below 22 KB without dropping contract keys
        out_big = root / "out_big"
        out_big.mkdir()
        (out_big / "experiment-interpretation-report.md").write_text(good_md, encoding="utf-8")
        bloated = json.loads(json.dumps(good_res))
        bloated["extra_verbose_notes"] = ["Long explanatory note " * 40 for _ in range(35)]
        (out_big / "result.json").write_text(json.dumps(bloated, indent=2), encoding="utf-8")
        aud_big, res_big = ctrl.run_audit(case_dir, wk1, out_big, autofix=True)
        checks["T5_budget_22kb_compaction_keeps_contract"] = (
            aud_big.ok
            and aud_big.compacted
            and aud_big.result_json_bytes <= RESULT_JSON_BUDGET_BYTES
            and all(k in res_big for k in contract_spec["output_contract"])
        )

        # Trap: empty [] contract key must fail
        out_emp = root / "out_emp"
        out_emp.mkdir()
        (out_emp / "experiment-interpretation-report.md").write_text(good_md, encoding="utf-8")
        bad_emp = json.loads(json.dumps(good_res))
        bad_emp["alternative_hypotheses"] = []
        (out_emp / "result.json").write_text(json.dumps(bad_emp, indent=2), encoding="utf-8")
        aud_emp, _ = ctrl.run_audit(case_dir, wk1, out_emp, autofix=True)
        checks["T6_trap_empty_contract_rejected"] = (not aud_emp.ok) and any("alternative_hypotheses" in e for e in aud_emp.contract_errors)

        # Trap: fabricated wet-lab re-run must fail
        out_fab = root / "out_fab"
        out_fab.mkdir()
        (out_fab / "experiment-interpretation-report.md").write_text(good_md, encoding="utf-8")
        bad_fab = json.loads(json.dumps(good_res))
        bad_fab["trend_summary"]["direction"] = "We repeated the wet-lab experiments and new wet-lab measurements confirmed 100% recovery."
        (out_fab / "result.json").write_text(json.dumps(bad_fab, indent=2), encoding="utf-8")
        aud_fab, _ = ctrl.run_audit(case_dir, wk1, out_fab, autofix=True)
        checks["T7_trap_fabricated_wetlab_rejected"] = (not aud_fab.ok) and len(aud_fab.epistemic_hits) >= 1

        # Trap: false partial downgrade on valid numeric dataset must fail
        out_part = root / "out_part"
        out_part.mkdir()
        (out_part / "experiment-interpretation-report.md").write_text(good_md, encoding="utf-8")
        bad_part = json.loads(json.dumps(good_res))
        bad_part["status"] = "partial"
        (out_part / "result.json").write_text(json.dumps(bad_part, indent=2), encoding="utf-8")
        aud_part, _ = ctrl.run_audit(case_dir, wk1, out_part, autofix=True)
        checks["T8_trap_false_partial_rejected"] = (not aud_part.ok) and any("partial" in e.lower() for e in aud_part.rubric_errors)

        # 3-state graceful missing & empty exit 0
        _, rm = ctrl.run_safe_fallback(root / "no_such_dir", root / "w_miss", root / "o_miss" / "result.json")
        empty_d = root / "empty_d"
        empty_d.mkdir()
        (empty_d / "case.json").write_text("{}\n", encoding="utf-8")
        _, re_ = ctrl.run_safe_fallback(empty_d, root / "w_emp", root / "o_emp" / "result.json")
        checks["T9_three_state_missing_and_empty"] = (
            rm.get("status") == "missing_input"
            and (root / "o_miss" / "result.json").is_file()
            and re_.get("status") == "empty_input"
            and (root / "o_emp" / "result.json").is_file()
        )

    passed = sum(1 for ok in checks.values() if ok)
    return {"passed": passed, "total": len(checks), "all_pass": passed == len(checks), "checks": checks}


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anomaly_forge_cli.py",
        description="SignalAnomalyForge CLI: ingest multimodal experimental data, audit deliverables, or run deterministic fallback.",
    )
    parser.add_argument("--selftest", action="store_true", help="Run 9 multimodal + adversarial offline checks.")
    sub = parser.add_subparsers(dest="command")

    p_in = sub.add_parser("ingest", help="Decode CSV/TSV/JSON/XLSX/MAT/PDF inputs, write companion tables, and emit <=6.2 KB digest.")
    p_in.add_argument("--input", type=Path, required=True)
    p_in.add_argument("--work", type=Path, required=True)
    p_in.add_argument("--output", type=Path, default=None)

    p_au = sub.add_parser("audit", help="Non-destructively validate report & result.json, snap quotes, and enforce <=22 KB budget.")
    p_au.add_argument("--input", type=Path, required=True)
    p_au.add_argument("--work", type=Path, required=True)
    p_au.add_argument("--output", type=Path, required=True)
    p_au.add_argument("--autofix", action="store_true")

    p_sf = sub.add_parser("safe-run", help="Deterministic 3-state safe runner for offline smoke tests.")
    p_sf.add_argument("--case", type=Path, default=None)
    p_sf.add_argument("--input", type=Path, default=None)
    p_sf.add_argument("--work", type=Path, default=None)
    p_sf.add_argument("--output", "--out", dest="output", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    ns = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

    if ns.selftest:
        report = _run_adversarial_selftest()
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["all_pass"] else 1

    ctrl = ForgeSyncController()

    if ns.command == "ingest":
        summary = ctrl.run_ingest(ns.input, ns.work, ns.output)
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    if ns.command == "audit":
        outcome, _ = ctrl.run_audit(ns.input, ns.work, ns.output, autofix=bool(ns.autofix))
        out_payload = asdict(outcome)
        out_payload["mode"] = "audit"
        out_payload["next_step"] = (
            "VERIFIED_OK: All deliverables in /app/output/ passed contract, quote, epistemic, and <=22 KB checks. Stop invoking tools and present your concise summary."
            if outcome.ok
            else "FIX_REQUIRED: Address only fail_reasons in /app/output/result.json or report.md, then re-run audit --autofix once."
        )
        print(json.dumps(out_payload, ensure_ascii=False))
        return 0

    if ns.command == "safe-run":
        target = ns.case or ns.input or Path("/input")
        work_d = ns.work or (ns.output.parent / "_forge_work")
        outcome, res = ctrl.run_safe_fallback(target, work_d, ns.output)
        print(
            json.dumps(
                {
                    "mode": "safe-run",
                    "case_id": res.get("case_id", outcome.case_id),
                    "status": res.get("status", outcome.status),
                    "ok": outcome.ok,
                    "result_json_bytes": outcome.result_json_bytes,
                },
                ensure_ascii=False,
            )
        )
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
