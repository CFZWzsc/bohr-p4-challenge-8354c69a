"""Built-in adversarial self-test suite for exp_signal_audit."""
from __future__ import annotations

import json
import struct
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .corpus_decoders import InputState, MultiModalDecoder, SheetRole, _MatV5BinaryParser
from .evidence_contract_gate import (
    BUDGET_SOFT_MAX_BYTES,
    prepare_audit_workspace,
    run_oneshot_pipeline,
    verify_audit_deliverables,
)
from .sampl_stats_engine import SamplAnalyticsEngine


@dataclass(slots=True)
class CheckOutcome:
    name: str
    passed: bool
    detail: str


def _pack_mat_elem(dtype: int, payload: bytes) -> bytes:
    pad = (-len(payload)) % 8
    return struct.pack("<II", dtype, len(payload)) + payload + (b"\x00" * pad)


def _write_minimal_mat_v5(path: Path, name: str, matrix: list[list[float]], compressed: bool = True) -> None:
    """Create a standards-compliant MATLAB Level-5 binary .mat file using pure Python."""
    rows = len(matrix)
    cols = len(matrix[0])
    # Column-major double buffer
    col_major = [float(matrix[r][c]) for c in range(cols) for r in range(rows)]
    flags = _pack_mat_elem(6, struct.pack("<II", 6, 0))  # mxDOUBLE_CLASS = 6
    dims = _pack_mat_elem(5, struct.pack("<ii", rows, cols))
    nm = _pack_mat_elem(1, name.encode("ascii"))
    real = _pack_mat_elem(9, struct.pack(f"<{len(col_major)}d", *col_major))
    mat_elem = _pack_mat_elem(14, flags + dims + nm + real)
    if compressed:
        body = _pack_mat_elem(15, zlib.compress(mat_elem))
    else:
        body = mat_elem
    header_txt = b"MATLAB 5.0 MAT-file, Platform: clean-room-selftest".ljust(116, b" ")
    header = header_txt + (b"\x00" * 8) + struct.pack("<H", 0x0100) + b"IM"
    path.write_bytes(header + body)


def _write_minimal_xlsx(path: Path, sheets: list[tuple[str, list[list[Any]]]]) -> None:
    """Create a standards-compliant multi-sheet OpenXML .xlsx workbook using stdlib zipfile."""
    def _col_letter(idx: int) -> str:
        s = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            s = chr(65 + rem) + s
        return s

    def _sheet_xml(rows: list[list[Any]]) -> str:
        r_parts: list[str] = []
        for r_i, row in enumerate(rows, start=1):
            c_parts: list[str] = []
            for c_i, val in enumerate(row):
                if val is None:
                    continue
                ref = f"{_col_letter(c_i)}{r_i}"
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    c_parts.append(f'<c r="{ref}"><v>{val}</v></c>')
                else:
                    esc = str(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    c_parts.append(f'<c r="{ref}" t="inlineStr"><is><t>{esc}</t></is></c>')
            r_parts.append(f'<row r="{r_i}">{"".join(c_parts)}</row>')
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(r_parts)}</sheetData></worksheet>'
        )

    wb_sheets = []
    rels = []
    overrides = []
    for idx, (sname, _) in enumerate(sheets, start=1):
        esc_name = sname.replace("&", "&amp;").replace('"', "&quot;")
        wb_sheets.append(f'<sheet name="{esc_name}" sheetId="{idx}" r:id="rId{idx}"/>')
        rels.append(
            f'<Relationship Id="rId{idx}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            + "".join(overrides)
            + "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets)}</sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(rels)
            + "</Relationships>",
        )
        for idx, (_, rows) in enumerate(sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", _sheet_xml(rows))


def _write_minimal_pdf(path: Path, line_text: str) -> None:
    """Create a valid minimal single-page PDF readable by PyMuPDF, pypdf, and stdlib stream extractor."""
    safe = line_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 11 Tf 40 720 Td ({safe}) Tj ET".encode("latin-1", errors="ignore")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    path.write_bytes(bytes(out))


class AdversarialSelfTestRunner:
    """Executes end-to-end positive and negative adversarial tests inside an isolated scratch temp dir."""

    def __init__(self, package_root: Path) -> None:
        self.package_root = package_root

    def run_all(self) -> dict[str, Any]:
        tests: list[tuple[str, Callable[[Path], CheckOutcome]]] = [
            ("catalyst_demo_normal", self._test_catalyst_demo),
            ("missing_and_empty_states", self._test_missing_and_empty),
            ("sparse_metadata_12sheet_xlsx", self._test_sparse_metadata_xlsx),
            ("mat_v5_197_traces_decoder", self._test_mat_v5_197_traces),
            ("clean_zero_anomaly_honest_list", self._test_zero_anomaly_clean),
            ("oversized_30kb_lossless_compaction", self._test_oversized_compaction),
            ("sampl_and_epistemic_violation_catch", self._test_sampl_epistemic_violations),
            ("pdf_extraction_and_quote_grounding", self._test_pdf_extraction),
            ("wide_row_and_multisheet_budget", self._test_wide_row_and_multisheet_budget),
            ("csv_body_row_quote_grounding", self._test_csv_body_row_quote_grounding),
        ]
        results: list[CheckOutcome] = []
        with tempfile.TemporaryDirectory(prefix="exp_signal_audit_st_") as td:
            root_td = Path(td)
            for idx, (label, fn) in enumerate(tests, start=1):
                sub = root_td / f"t{idx:02d}_{label}"
                sub.mkdir(parents=True, exist_ok=True)
                try:
                    results.append(fn(sub))
                except Exception as exc:
                    results.append(CheckOutcome(label, False, f"exception: {type(exc).__name__}: {exc}"))

        passed = sum(1 for r in results if r.passed)
        return {
            "all_pass": passed == len(results),
            "passed": passed,
            "total": len(results),
            "checks": [{"name": r.name, "pass": r.passed, "detail": r.detail} for r in results],
        }

    def _test_catalyst_demo(self, td: Path) -> CheckOutcome:
        demo_dir = self.package_root / "examples" / "catalyst_kinetics_demo"
        out_dir = td / "out"
        work_dir = td / "work"
        outcome, data = run_oneshot_pipeline(demo_dir, work_dir, out_dir)
        anoms = data.get("localized_anomalies") or []
        entities = {a.get("entity_id") for a in anoms if isinstance(a, dict)}
        sampl = data.get("sampl_statistics") or []
        ok = (
            outcome.ok
            and data.get("status") == "success"
            and "CAT_B2_CH4" in entities
            and "CAT_B3_CH2" in entities
            and len(sampl) == 2
            and outcome.result_json_bytes <= BUDGET_SOFT_MAX_BYTES
        )
        return CheckOutcome(
            "catalyst_demo_normal",
            ok,
            f"ok={outcome.ok},anoms={sorted(entities)},sampl={len(sampl)},bytes={outcome.result_json_bytes}",
        )

    def _test_missing_and_empty(self, td: Path) -> CheckOutcome:
        out_m = td / "out_missing"
        out_e = td / "out_empty"
        in_e = td / "in_empty"
        in_e.mkdir(parents=True, exist_ok=True)
        (in_e / "case.json").write_text("{}\n", encoding="utf-8")

        o_m, d_m = run_oneshot_pipeline(td / "no_such_dir", td / "w_m", out_m)
        o_e, d_e = run_oneshot_pipeline(in_e, td / "w_e", out_e)
        ok = (
            o_m.ok and d_m.get("status") == "missing_input"
            and o_e.ok and d_e.get("status") == "empty_input"
        )
        return CheckOutcome(
            "missing_and_empty_states",
            ok,
            f"missing={d_m.get('status')}(ok={o_m.ok}),empty={d_e.get('status')}(ok={o_e.ok})",
        )

    def _test_sparse_metadata_xlsx(self, td: Path) -> CheckOutcome:
        in_dir = td / "in"
        in_dir.mkdir(parents=True, exist_ok=True)
        (in_dir / "case.json").write_text(
            json.dumps({
                "case_id": "st-cefixime-12sheet",
                "output_contract": {
                    "case_id": "string",
                    "status": "string",
                    "summary": "string",
                    "anomalies": "list",
                    "audit_report_path": {"type": "path", "value": "experimental-audit-report.md"},
                },
            }),
            encoding="utf-8",
        )
        # 3 sparse metadata sheets + 9 primary numeric assay sheets
        sheets: list[tuple[str, list[list[Any]]]] = [
            ("Cover_TOC", [["Cefixime Stability Workbook"], ["Version 1.2"], ["Notes: HPLC peak area in mAU*s"]]),
            ("Protocol_Notes", [["Column: C18 250mm"], ["Calibration drift not_reported"]]),
            ("Unit_Legend", [["Conc unit: mg/mL vs ug/mL ambiguity retained"]]),
        ]
        for s_idx in range(1, 10):
            rows: list[list[Any]] = [["sample_id", "group", "assay_pct", "dissolution_pct"]]
            for r_i in range(1, 11):
                grp = "Reference" if r_i <= 5 else "TestLot"
                val = 99.2 + (0.3 * (r_i % 3)) - (0.4 if grp == "TestLot" else 0.0)
                if s_idx == 4 and r_i == 9:
                    val = 54.0  # Injected extreme outlier
                rows.append([f"S{s_idx}_{r_i}", grp, round(val, 2), round(92.0 + 0.5 * (r_i % 4), 2)])
            sheets.append((f"Assay_Sheet_{s_idx:02d}", rows))
        _write_minimal_xlsx(in_dir / "assay_12sheet.xlsx", sheets)

        out_dir = td / "out"
        work_dir = td / "work"
        outcome, data = run_oneshot_pipeline(in_dir, work_dir, out_dir)

        # Now adversarially mutate status -> "partial" and verify gate rejects false partial!
        bad_data = dict(data)
        bad_data["status"] = "partial"
        (out_dir / "result.json").write_text(json.dumps(bad_data, ensure_ascii=False), encoding="utf-8")
        bad_outcome, _ = verify_audit_deliverables(in_dir, work_dir, out_dir, autofix=False)
        caught_false_partial = any("FALSE_PARTIAL_ON_COMPLETE_DATA" in e for e in bad_outcome.epistemic_violations)

        dec = MultiModalDecoder().decode_directory(in_dir, work_dir)
        n_meta = sum(1 for sh in dec.sheets if sh.role == SheetRole.METADATA_SPARSE)
        n_prim = sum(1 for sh in dec.sheets if sh.role == SheetRole.PRIMARY_NUMERIC)
        ok = (
            outcome.ok
            and data.get("status") == "success"
            and n_meta == 3
            and n_prim == 9
            and caught_false_partial
        )
        return CheckOutcome(
            "sparse_metadata_12sheet_xlsx",
            ok,
            f"status={data.get('status')},meta={n_meta},primary={n_prim},caught_false_partial={caught_false_partial}",
        )

    def _test_mat_v5_197_traces(self, td: Path) -> CheckOutcome:
        in_dir = td / "in"
        in_dir.mkdir(parents=True, exist_ok=True)
        (in_dir / "case.json").write_text(
            json.dumps({
                "case_id": "st-bending-197-mat",
                "output_contract": {"case_id": "string", "status": "string", "summary": "string", "anomalies": "list"},
            }),
            encoding="utf-8",
        )
        mat_rows: list[list[float]] = []
        for idx in range(197):
            base = 1.0 + 0.002 * (idx % 7)
            if idx == 41:
                row = [12.5] * 14  # Saturated outlier trace
            elif idx == 152:
                row = [0.05 * k for k in range(14)]  # Low-force fractured trace
            else:
                row = [round(base * (0.4 + 0.18 * k - 0.006 * k * k), 5) for k in range(14)]
            mat_rows.append(row)
        mat_path = in_dir / "bending_197.mat"
        _write_minimal_mat_v5(mat_path, "bending_force", mat_rows, compressed=True)

        # Verify pure-Python MAT v5 parser directly as well
        raw_mats = _MatV5BinaryParser().parse_file(mat_path)
        stdlib_rows = len(raw_mats.get("bending_force", []))

        dec = MultiModalDecoder().decode_directory(in_dir, td / "work")
        bundle = SamplAnalyticsEngine().analyze_corpus(dec)
        anom_ids = {a.entity_id for a in bundle.anomalies}
        ok = (
            stdlib_rows == 197
            and len(bundle.curve_profiles) == 197
            and "bending_force_T042" in anom_ids
            and "bending_force_T153" in anom_ids
        )
        return CheckOutcome(
            "mat_v5_197_traces_decoder",
            ok,
            f"stdlib_rows={stdlib_rows},profiles={len(bundle.curve_profiles)},anoms={len(anom_ids)}",
        )

    def _test_zero_anomaly_clean(self, td: Path) -> CheckOutcome:
        in_dir = td / "in"
        in_dir.mkdir(parents=True, exist_ok=True)
        (in_dir / "case.json").write_text(
            json.dumps({
                "case_id": "st-clean-zero-anom",
                "output_contract": {
                    "case_id": "string",
                    "status": "string",
                    "summary": "string",
                    "localized_anomalies": "list",
                },
            }),
            encoding="utf-8",
        )
        lines = ["time_s,T1,T2,T3,T4,T5,T6"]
        for t in range(10):
            vals = [f"{1.0 + 0.25 * t + 0.01 * j:.4f}" for j in range(6)]
            lines.append(f"{t}," + ",".join(vals))
        (in_dir / "clean_traces.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

        outcome, data = run_oneshot_pipeline(in_dir, td / "work", td / "out")
        ok = outcome.ok and data.get("status") == "success" and data.get("localized_anomalies") == []
        return CheckOutcome(
            "clean_zero_anomaly_honest_list",
            ok,
            f"ok={outcome.ok},anoms={data.get('localized_anomalies')}",
        )

    def _test_oversized_compaction(self, td: Path) -> CheckOutcome:
        demo_dir = self.package_root / "examples" / "catalyst_kinetics_demo"
        out_dir = td / "out"
        work_dir = td / "work"
        _, data = run_oneshot_pipeline(demo_dir, work_dir, out_dir)
        orig_quotes = [e["quote"] for e in data.get("evidence", []) if isinstance(e, dict) and "quote" in e]

        # Inflate payload beyond 30 KB with duplicates + verbose whitespace + auxiliary non-contract blob
        bloated = dict(data)
        bloated["evidence"] = list(data.get("evidence", [])) * 6
        bloated["auxiliary_debug_dump"] = [{"row": i, "msg": "redundant padding telemetry " * 8} for i in range(95)]
        raw_bloated = json.dumps(bloated, ensure_ascii=False, indent=2)
        (out_dir / "result.json").write_text(raw_bloated, encoding="utf-8")
        before_sz = (out_dir / "result.json").stat().st_size

        outcome, compacted_data = verify_audit_deliverables(demo_dir, work_dir, out_dir, autofix=True)
        after_quotes = [e["quote"] for e in compacted_data.get("evidence", []) if isinstance(e, dict) and "quote" in e]
        ok = (
            before_sz > 30_000
            and outcome.ok
            and outcome.compacted
            and outcome.result_json_bytes <= BUDGET_SOFT_MAX_BYTES
            and all(q in after_quotes for q in orig_quotes)
        )
        return CheckOutcome(
            "oversized_30kb_lossless_compaction",
            ok,
            f"before={before_sz}B,after={outcome.result_json_bytes}B,quotes_kept={len(after_quotes)}/{len(orig_quotes)}",
        )

    def _test_sampl_epistemic_violations(self, td: Path) -> CheckOutcome:
        demo_dir = self.package_root / "examples" / "catalyst_kinetics_demo"
        out_dir = td / "out"
        work_dir = td / "work"
        _, data = run_oneshot_pipeline(demo_dir, work_dir, out_dir)

        bad = dict(data)
        bad["executive_summary"] = (
            "Group difference was NS with p < 0.05; we conducted wet re-assay and measured 0.012 mM."
        )
        bad["trend_findings"] = {}
        bad["evidence"] = [{"source": "lab_notes.md", "location": "L1", "quote": "This completely fabricated quote never existed in any source file."}]
        (out_dir / "result.json").write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")

        outcome, _ = verify_audit_deliverables(demo_dir, work_dir, out_dir, autofix=False)
        caught_ns = any("SAMPL_BARE_NS" in v for v in outcome.sampl_violations)
        caught_p05 = any("SAMPL_THRESHOLD_P" in v for v in outcome.sampl_violations)
        caught_wet = any("EPISTEMIC_FABRICATED_WET_RUN" in v for v in outcome.epistemic_violations)
        caught_quote = any("UNGROUNDED_QUOTE" in v for v in outcome.epistemic_violations)
        caught_empty = any("EMPTY_OBJECT_CONTRACT_KEY" in v for v in outcome.contract_violations)
        ok = (not outcome.ok) and caught_ns and caught_p05 and caught_wet and caught_quote and caught_empty
        return CheckOutcome(
            "sampl_and_epistemic_violation_catch",
            ok,
            f"ns={caught_ns},p05={caught_p05},wet={caught_wet},quote={caught_quote},empty={caught_empty}",
        )

    def _test_pdf_extraction(self, td: Path) -> CheckOutcome:
        in_dir = td / "in"
        work_dir = td / "work"
        out_dir = td / "out"
        in_dir.mkdir(parents=True, exist_ok=True)
        (in_dir / "case.json").write_text(
            json.dumps({"case_id": "st-pdf-ground", "output_contract": {"case_id": "string", "status": "string", "summary": "string"}}),
            encoding="utf-8",
        )
        _write_minimal_pdf(
            in_dir / "cefixime_paper.pdf",
            "Cefixime dissolution assay used UV spectrophotometry at 288 nm with nominal limit 4.5 AU.",
        )
        info = prepare_audit_workspace(in_dir, work_dir, out_dir)
        papers_md = work_dir / "source_papers_text.md"
        txt = papers_md.read_text(encoding="utf-8") if papers_md.is_file() else ""
        ok = papers_md.is_file() and "288 nm" in txt and info["pdf_pages_extracted"] >= 1
        return CheckOutcome(
            "pdf_extraction_and_quote_grounding",
            ok,
            f"pages={info['pdf_pages_extracted']},md_exists={papers_md.is_file()},hit_288nm={'288 nm' in txt}",
        )

    def _test_wide_row_and_multisheet_budget(self, td: Path) -> CheckOutcome:
        in_dir = td / "in"
        in_dir.mkdir(parents=True, exist_ok=True)
        (in_dir / "case.json").write_text(
            json.dumps({
                "case_id": "st-wide-row-budget",
                "output_contract": {
                    "case_id": "string",
                    "status": "string",
                    "summary": "string",
                    "anomalies": "list",
                    "trace_metrics": {"type": "path", "value": "trace-metrics-summary.csv"},
                },
            }),
            encoding="utf-8",
        )
        # 40-row x 24-timepoint wide trace CSV with 2 injected outliers (1 saturated, 1 scaled)
        hdr = ["sample_id", "batch", "channel"] + [f"t_{k}" for k in range(24)]
        lines = [",".join(hdr)]
        for idx in range(40):
            if idx == 7:
                vals = [f"{85.0 + 1.2 * k:.3f}" for k in range(24)]
            elif idx == 19:
                vals = ["120.000"] * 24
            else:
                vals = [f"{10.0 + 0.4 * k + 0.05 * (idx % 5):.3f}" for k in range(24)]
            lines.append(f"ROW_S{idx:03d},B{(idx % 4) + 1},CH{(idx % 6) + 1}," + ",".join(vals))
        (in_dir / "wide_row_traces.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Also add a 12-sheet workbook with many group comparisons to stress <= 21.5 KB budget
        sheets: list[tuple[str, list[list[Any]]]] = [("Cover", [["Notes: 12-sheet budget test"]])]
        for s_i in range(1, 12):
            rows: list[list[Any]] = [["id", "group", "m1", "m2", "m3", "m4"]]
            for r_i in range(1, 13):
                grp = "Ctrl" if r_i <= 4 else ("TreatA" if r_i <= 8 else "TreatB")
                rows.append([f"R{r_i}", grp, 10.0 + r_i * 0.2, 20.0 + s_i + r_i * 0.1, 5.0 + (r_i % 3), 99.0 - r_i * 0.3])
            sheets.append((f"Sheet_{s_i:02d}", rows))
        _write_minimal_xlsx(in_dir / "multi_12.xlsx", sheets)

        out_dir = td / "out"
        outcome, data = run_oneshot_pipeline(in_dir, td / "work", out_dir)
        anoms = [a for a in (data.get("anomalies") or []) if isinstance(a, dict) and "entity_id" in a]
        eids = {a["entity_id"] for a in anoms}
        mirrored_csv = (out_dir / "trace-metrics-summary.csv").is_file()
        ok = (
            outcome.ok
            and outcome.result_json_bytes <= BUDGET_SOFT_MAX_BYTES
            and "ROW_S007" in eids
            and "ROW_S019" in eids
            and mirrored_csv
        )
        return CheckOutcome(
            "wide_row_and_multisheet_budget",
            ok,
            f"ok={outcome.ok},bytes={outcome.result_json_bytes},eids={sorted(eids)[:4]},mirrored={mirrored_csv}",
        )

    def _test_csv_body_row_quote_grounding(self, td: Path) -> CheckOutcome:
        in_dir = td / "in"
        out_dir = td / "out"
        work_dir = td / "work"
        in_dir.mkdir(parents=True, exist_ok=True)
        (in_dir / "case.json").write_text(
            json.dumps({
                "case_id": "st-csv-body-quote",
                "output_contract": {"case_id": "string", "status": "string", "summary": "string", "evidence": "list"},
            }),
            encoding="utf-8",
        )
        (in_dir / "splits.csv").write_text(
            "split_id,model_a,model_b,notes\n"
            "split_1,0.120,0.101,Nominal batch\n"
            "split_2,0.122,0.103,Nominal batch\n"
            "split_3,0.119,0.100,Nominal batch\n"
            "split_4,0.124,0.104,Nominal batch\n"
            "split_5,0.151,0.115,Contains high-strain tail sample B2_S08\n",
            encoding="utf-8",
        )
        _, data = run_oneshot_pipeline(in_dir, work_dir, out_dir)
        data["evidence"] = [
            {"source": "splits.csv", "location": "row=6", "quote": "Contains high-strain tail sample B2_S08"},
            {"source": "splits.csv", "location": "row=6", "quote": "split_5,0.151,0.115,Contains high-strain tail sample B2_S08"},
        ]
        (out_dir / "result.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        outcome, _ = verify_audit_deliverables(in_dir, work_dir, out_dir, autofix=True)
        ok = outcome.ok and outcome.quote_stats.verified_quotes == 2 and not outcome.quote_stats.ungrounded_quotes
        return CheckOutcome(
            "csv_body_row_quote_grounding",
            ok,
            f"ok={outcome.ok},verified={outcome.quote_stats.verified_quotes}/{outcome.quote_stats.total_quotes}",
        )
