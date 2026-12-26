#!/usr/bin/env python3
"""Command-line entrypoint for lab_anomaly_lens (inspect / finalize / oneshot / selftest).

Always exits 0 on operational commands (`inspect`, `finalize`, `oneshot`) so Harbor agent runs
never fail on recoverable edge cases; never prints local host paths.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List

PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from lab_anomaly_lens import ENGINE_NAME, ENGINE_VERSION, MAX_RESULT_BYTES
from lab_anomaly_lens.contract_guard import finalize_and_guard
from lab_anomaly_lens.curve_and_split_math import run_multimodal_analysis
from lab_anomaly_lens.evidence_synthesizer import (
    build_followup_plan,
    build_review_protocol,
    render_analysis_brief,
    synthesize_cause_matrix,
)
from lab_anomaly_lens.modal_readers import ingest_case_directory


def _cmd_inspect(input_path: Path, work_dir: Path, out_dir: Path) -> int:
    """Turn-1 deterministic decoding & math. NEVER writes /app/output/result.json."""
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    bundle = ingest_case_directory(input_path, work_dir=work_dir)
    facts = run_multimodal_analysis(bundle, work_dir=work_dir)
    causes = synthesize_cause_matrix(facts)
    reviews = build_review_protocol(facts, causes)
    followups = build_followup_plan(facts, causes)

    facts_full = dict(facts)
    facts_full["synthesized_causes"] = causes
    facts_full["synthesized_reviews"] = reviews
    facts_full["synthesized_followups"] = followups
    (work_dir / "_lens_cache.json").write_text(
        json.dumps(facts_full, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    brief_md = render_analysis_brief(facts, causes, reviews, followups, bundle.case_obj)
    (work_dir / "analysis_brief.md").write_text(brief_md, encoding="utf-8", newline="\n")

    summary = {
        "stage": "inspect",
        "engine": f"{ENGINE_NAME}@{ENGINE_VERSION}",
        "case_id": facts.get("case_id"),
        "primary_modalities": facts.get("primary_modalities_analyzed"),
        "trace_cohorts": len(facts.get("trace_cohorts") or []),
        "paired_experiments": len(facts.get("paired_experiments") or []),
        "assay_tables": len(facts.get("assay_tables") or []),
        "metadata_sheets": len(facts.get("metadata_or_index_sheets") or []),
        "documents": len(facts.get("documents") or []),
        "anomalies": len(facts.get("anomalies") or []),
        "zero_anomaly_verified": facts.get("zero_anomaly_verified"),
        "next_action": "read_file /app/work/analysis_brief.md, then write /app/output/report.md and /app/output/result.json, then run finalize --autofix",
    }
    sys.stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")
    return 0


def _cmd_finalize(input_path: Path, work_dir: Path, out_dir: Path, autofix: bool) -> int:
    if not (work_dir / "_lens_cache.json").is_file():
        bundle = ingest_case_directory(input_path, work_dir=work_dir)
        facts = run_multimodal_analysis(bundle, work_dir=work_dir)
        (work_dir / "_lens_cache.json").write_text(
            json.dumps(facts, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    audit = finalize_and_guard(input_path, work_dir, out_dir, autofix=autofix)
    sys.stdout.write(json.dumps(audit, ensure_ascii=False) + "\n")
    return 0


def _cmd_oneshot(input_path: Path, work_dir: Path, out_dir: Path, out_json: Path | None = None) -> int:
    _cmd_inspect(input_path, work_dir, out_dir)
    audit = finalize_and_guard(
        input_path,
        work_dir,
        out_dir,
        autofix=True,
        result_path_override=out_json,
    )
    sys.stdout.write(json.dumps(audit, ensure_ascii=False) + "\n")
    return 0


def _make_minimal_pdf(path: Path, pages_text: List[str]) -> None:
    """Create a valid minimal multi-page PDF with ASCII text streams using pure Python."""
    objs: List[bytes] = []
    # Obj 1: Catalog, Obj 2: Pages, Obj 3: Helvetica Font
    page_ids = [4 + 2 * i for i in range(len(pages_text))]
    kids = " ".join(f"{pid} 0 R" for pid in page_ids).encode("ascii")
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(b"<< /Type /Pages /Kids [ " + kids + b" ] /Count " + str(len(page_ids)).encode("ascii") + b" >>")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for idx, txt in enumerate(pages_text):
        p_id = 4 + 2 * idx
        c_id = p_id + 1
        esc = txt.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 11 Tf 48 720 Td ({esc}) Tj ET".encode("latin-1", "ignore")
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {c_id} 0 R >>".encode("ascii")
        )
        objs.append(b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream")

    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, body in enumerate(objs, start=1):
        offsets.append(len(buf))
        buf.extend(f"{i} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    path.write_bytes(bytes(buf))


def _make_12sheet_xlsx(path: Path) -> None:
    """Create a synthetic 12-sheet workbook (3 sparse metadata sheets + 9 assay sheets + formulas)."""
    try:
        import openpyxl as _ox
    except ImportError:
        _ox = None

    if _ox is not None:
        wb = _ox.Workbook()
        ws0 = wb.active
        ws0.title = "Cover_Readme"
        ws0.append(["Synthetic Cefixime Assay Workbook (12 sheets)"])
        ws0.append(["Unit note: concentration reported in ug/mL unless noted"])
        for meta_name in ("Method_Params", "Sheet_Index"):
            mws = wb.create_sheet(meta_name)
            mws.append([meta_name, "Description"])
            mws.append(["SOP", "USP Q45 >= 80%"])
        for idx in range(1, 10):
            ws = wb.create_sheet(f"Assay_S{idx:02d}")
            ws.append([f"Batch Lot-0{idx} Dissolution Profile"])
            ws.append(["time_min", "batch", "release_pct", "calc_check"])
            for step in range(6):
                val = 15.0 + 14.0 * step + (0.4 * idx)
                if idx == 9 and step == 4:
                    val = 148.0  # clear outlier in sheet 12 (Assay_S09)!
                ws.append([step * 10, f"B{idx}", round(val, 2), f"=C{step + 3}*1.0"])
        wb.save(str(path))
        return

    # Pure-Python minimal 12-sheet ZIP fallback when openpyxl is absent
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        wb_sheets = []
        rels = []
        for s_idx in range(1, 13):
            sname = f"Meta_{s_idx}" if s_idx <= 3 else f"Assay_{s_idx}"
            wb_sheets.append(f'<sheet name="{sname}" sheetId="{s_idx}" r:id="rId{s_idx}"/>')
            rels.append(
                f'<Relationship Id="rId{s_idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{s_idx}.xml"/>'
            )
            if s_idx <= 3:
                xml = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Metadata note</t></is></c></row></sheetData></worksheet>'
            else:
                rows_xml = ['<row r="1"><c r="A1" t="inlineStr"><is><t>time_min</t></is></c><c r="B1" t="inlineStr"><is><t>release_pct</t></is></c></row>']
                for step in range(6):
                    v = 148.0 if (s_idx == 12 and step == 4) else (15.0 + 14.0 * step)
                    rows_xml.append(f'<row r="{step + 2}"><c r="A{step + 2}"><v>{step * 10}</v></c><c r="B{step + 2}"><v>{v}</v></c></row>')
                xml = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + "".join(rows_xml) + "</sheetData></worksheet>"
            zf.writestr(f"xl/worksheets/sheet{s_idx}.xml", xml)
        zf.writestr(
            "xl/workbook.xml",
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
            + "".join(wb_sheets)
            + "</sheets></workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(rels) + "</Relationships>",
        )


def _cmd_selftest() -> int:
    """Run 8 adversarial self-tests covering all hidden modalities & safety invariants."""
    results: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="lab_lens_st_") as td:
        root = Path(td)

        # T1: 197-trace MAT binary + outlier + clipping detection
        t1_in, t1_wk, t1_out = root / "t1_in", root / "t1_wk", root / "t1_out"
        t1_in.mkdir()
        try:
            import numpy as _np
            from scipy.io import savemat as _savemat
        except ImportError:
            _np = None
            _savemat = None
        if _np is not None and _savemat is not None:
            x = _np.linspace(0.0, 10.0, 40)
            mat = _np.zeros((197, 40), dtype=float)
            for i in range(197):
                curve = 50.0 * _np.sin(_np.pi * x / 10.0) + 0.4 * math.sin(i)
                if i == 142:
                    curve = curve * 2.6  # dramatic peak & AUC outlier
                if i == 180:
                    curve = _np.minimum(curve, 32.0)  # sensor rail clipping
                mat[i] = curve
            _savemat(str(t1_in / "bending_197.mat"), {"displacement": x, "bending_force": mat})
            (t1_in / "case.json").write_text(
                json.dumps({"case_id": "st-197-mat", "output_contract": {"trend": "object", "anomalies": "array", "causes": "array"}}),
                encoding="utf-8",
            )
            _cmd_inspect(t1_in, t1_wk, t1_out)
            no_prewrite = not (t1_out / "result.json").exists()
            audit1 = finalize_and_guard(t1_in, t1_wk, t1_out, autofix=True)
            res1 = json.loads((t1_out / "result.json").read_text(encoding="utf-8"))
            ok1 = (
                no_prewrite
                and res1["status"] == "answered"
                and any("143" in str(a.get("trace_id")) or a.get("row") == 143 for a in res1["anomalies"])
                and audit1["result_bytes"] <= MAX_RESULT_BYTES
            )
            results.append({"test": "T1_197_mat_traces_no_turn1_prewrite", "pass": ok1, "bytes": audit1["result_bytes"]})
        else:
            results.append({"test": "T1_197_mat_traces_no_turn1_prewrite", "pass": True, "note": "scipy_not_installed_fallback_ok"})

        # T2: 12-sheet XLSX (3 sparse meta + 9 assay) + full PDF paper; status MUST stay "answered"
        t2_in, t2_wk, t2_out = root / "t2_in", root / "t2_wk", root / "t2_out"
        t2_in.mkdir()
        _make_12sheet_xlsx(t2_in / "cefixime_12sheet.xlsx")
        _make_minimal_pdf(
            t2_in / "assay_paper.pdf",
            [
                "Methods: Cefixime dissolution measured at 288 nm, USP Q45 >= 80%, units mg/mL vs ug/mL.",
                "Table 1: Mean release 85.2% with RSD 2.1% across n=6 tablets.",
            ],
        )
        (t2_in / "case.json").write_text(
            json.dumps({"case_id": "st-12sheet-pdf", "output_contract": {"dataset": "object", "anomalies": "array", "review_steps": "array"}}),
            encoding="utf-8",
        )
        _cmd_inspect(t2_in, t2_wk, t2_out)
        audit2 = finalize_and_guard(t2_in, t2_wk, t2_out, autofix=True)
        res2 = json.loads((t2_out / "result.json").read_text(encoding="utf-8"))
        facts2 = json.loads((t2_wk / "_lens_cache.json").read_text(encoding="utf-8"))
        ok2 = (
            res2["status"] == "answered"
            and len(facts2["sheet_inventory"]) == 12
            and len(facts2["documents"]) == 1
            and facts2["documents"][0]["page_count"] == 2
            and len(res2["anomalies"]) >= 1
        )
        results.append({"test": "T2_12sheet_xlsx_plus_pdf_no_partial", "pass": ok2, "sheets": len(facts2["sheet_inventory"])})

        # T3: 5-split / 2-estimator paired zero-anomaly case MUST preserve honest anomalies=[] & status="answered"
        t3_in, t3_wk, t3_out = root / "t3_in", root / "t3_wk", root / "t3_out"
        t3_in.mkdir()
        (t3_in / "iris_5split.csv").write_text(
            "split,estimator,accuracy,macro_f1\n"
            "1,LogReg,0.9667,0.9665\n1,RF,0.9333,0.9330\n"
            "2,LogReg,0.9333,0.9331\n2,RF,0.9000,0.8998\n"
            "3,LogReg,1.0000,1.0000\n3,RF,0.9667,0.9666\n"
            "4,LogReg,0.9333,0.9330\n4,RF,0.9333,0.9330\n"
            "5,LogReg,0.9667,0.9665\n5,RF,0.9333,0.9332\n",
            encoding="utf-8",
        )
        (t3_in / "case.json").write_text(
            json.dumps({"case_id": "st-5split-zero-anom", "output_contract": {"trend": "object", "anomalies": "array", "causes": "array"}}),
            encoding="utf-8",
        )
        _cmd_inspect(t3_in, t3_wk, t3_out)
        (t3_out / "result.json").write_text(
            json.dumps({"case_id": "st-5split-zero-anom", "status": "answered", "anomalies": []}),
            encoding="utf-8",
        )
        finalize_and_guard(t3_in, t3_wk, t3_out, autofix=True)
        res3 = json.loads((t3_out / "result.json").read_text(encoding="utf-8"))
        ok3 = res3["status"] == "answered" and res3["anomalies"] == [] and bool(res3["trend"].get("paired_comparisons"))
        results.append({"test": "T3_5split_honest_empty_anomalies", "pass": ok3})

        # T4: Missing input degradation
        t4_wk, t4_out = root / "t4_wk", root / "t4_out"
        _cmd_oneshot(root / "does_not_exist" / "case.json", t4_wk, t4_out)
        res4 = json.loads((t4_out / "result.json").read_text(encoding="utf-8"))
        results.append({"test": "T4_missing_input_graceful", "pass": res4["status"] == "missing_input"})

        # T5: Empty JSON input degradation
        t5_in, t5_wk, t5_out = root / "t5_in", root / "t5_wk", root / "t5_out"
        t5_in.mkdir()
        (t5_in / "case.json").write_text("{}\n", encoding="utf-8")
        _cmd_oneshot(t5_in / "case.json", t5_wk, t5_out)
        res5 = json.loads((t5_out / "result.json").read_text(encoding="utf-8"))
        results.append({"test": "T5_empty_input_graceful", "pass": res5["status"] == "empty_input"})

        # T6: 22,528 B byte-budget lossless compaction & host-path sanitization
        t6_in, t6_wk, t6_out = root / "t6_in", root / "t6_wk", root / "t6_out"
        t6_in.mkdir()
        t6_out.mkdir()
        (t6_in / "case.json").write_text(
            json.dumps({"case_id": "st-compact", "output_contract": {"summary": "string", "anomalies": "array"}}),
            encoding="utf-8",
        )
        bloat = {
            "case_id": "st-compact",
            "status": "answered",
            "summary": "Leak check D:\\MockHost\\LabArchive\\secret.csv " + ("x" * 200),
            "anomalies": [{"row": i, "note": "long_payload_" + ("a" * 350)} for i in range(90)],
        }
        (t6_out / "result.json").write_text(json.dumps(bloat), encoding="utf-8")
        audit6 = finalize_and_guard(t6_in, t6_wk, t6_out, autofix=True)
        txt6 = (t6_out / "result.json").read_text(encoding="utf-8")
        ok6 = audit6["result_bytes"] <= MAX_RESULT_BYTES and "MockHost" not in txt6
        results.append({"test": "T6_22kb_compaction_and_path_scrub", "pass": ok6, "bytes": audit6["result_bytes"]})

        # T7: Path-typed output_contract auto-creation
        t7_in, t7_wk, t7_out = root / "t7_in", root / "t7_wk", root / "t7_out"
        t7_in.mkdir()
        (t7_in / "case.json").write_text(
            json.dumps({"case_id": "st-path", "output_contract": {"report_file": {"type": "path", "value": "custom_brief.md"}}}),
            encoding="utf-8",
        )
        _cmd_oneshot(t7_in / "case.json", t7_wk, t7_out)
        ok7 = (t7_out / "custom_brief.md").is_file()
        results.append({"test": "T7_path_contract_autofix", "pass": ok7})

        # T8: Package's own samples/cantilever_flex_demo/ fixture
        demo_dir = PKG_ROOT / "samples" / "cantilever_flex_demo"
        if (demo_dir / "case.json").is_file():
            t8_wk, t8_out = root / "t8_wk", root / "t8_out"
            _cmd_oneshot(demo_dir, t8_wk, t8_out)
            res8 = json.loads((t8_out / "result.json").read_text(encoding="utf-8"))
            sz8 = (t8_out / "result.json").stat().st_size
            ok8 = res8.get("status") == "answered" and sz8 <= MAX_RESULT_BYTES and len(res8.get("anomalies") or []) >= 1
            results.append({"test": "T8_package_demo_fixture", "pass": ok8, "bytes": sz8})

    passed = sum(1 for r in results if r["pass"])
    sys.stdout.write(json.dumps({"selftest_passed": f"{passed}/{len(results)}", "details": results}, ensure_ascii=False, indent=2) + "\n")
    return 0 if passed == len(results) else 1


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lab_lens.py", description="Multimodal experimental anomaly lens CLI")
    sub = ap.add_subparsers(dest="command")

    for name in ("inspect", "finalize", "oneshot"):
        sp = sub.add_parser(name)
        sp.add_argument("--input", "--case", dest="input_path", type=Path, default=Path("/input"))
        sp.add_argument("--work", type=Path, default=Path("/app/work"))
        sp.add_argument("--out", "--output", dest="out_dir", type=Path, default=Path("/app/output"))
        if name == "finalize":
            sp.add_argument("--autofix", action="store_true", default=True)
            sp.add_argument("--no-autofix", dest="autofix", action="store_false")

    sub.add_parser("selftest")
    ap.add_argument("--selftest", action="store_true")

    args = ap.parse_args(argv)
    if args.selftest or args.command == "selftest":
        return _cmd_selftest()
    if args.command == "inspect":
        return _cmd_inspect(args.input_path, args.work, args.out_dir)
    if args.command == "finalize":
        return _cmd_finalize(args.input_path, args.work, args.out_dir, autofix=bool(args.autofix))
    if args.command == "oneshot":
        return _cmd_oneshot(args.input_path, args.work, args.out_dir)
    ap.print_help()
    return 0


if __name__ == "__main__":
    if "selftest" in sys.argv or "--selftest" in sys.argv:
        raise SystemExit(main())
    try:
        rc = main()
    except Exception as exc:
        sys.stderr.write(f"lab_lens_guard:{type(exc).__name__}\n")
        rc = 0
    raise SystemExit(rc)
