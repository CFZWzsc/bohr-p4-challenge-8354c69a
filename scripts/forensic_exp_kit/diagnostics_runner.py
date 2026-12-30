"""12-scenario offline multimodal & adversarial self-test suite for forensic_exp_kit."""
from __future__ import annotations

import json
import math
import struct
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .contract_verifier import (
    RESULT_BUDGET_BYTES,
    execute_oneshot_audit,
    prepare_forensic_workspace,
    verify_deliverable_bundle,
)
from .curve_forensics import ForensicsEngine
from .format_ingestor import FormatIngestor, PureMatV5Decoder, SheetKind


@dataclass(slots=True)
class CaseResult:
    name: str
    ok: bool
    info: str


def _mat_pack(dtype: int, raw: bytes) -> bytes:
    pad = (-len(raw)) % 8
    return struct.pack("<II", dtype, len(raw)) + raw + (b"\x00" * pad)


def _build_mat_v5(dest: Path, var_name: str, matrix: list[list[float]]) -> None:
    rows = len(matrix)
    cols = len(matrix[0])
    col_major = [float(matrix[r][c]) for c in range(cols) for r in range(rows)]
    flags = _mat_pack(6, struct.pack("<II", 6, 0))
    dims = _mat_pack(5, struct.pack("<ii", rows, cols))
    nm = _mat_pack(1, var_name.encode("ascii"))
    real = _mat_pack(9, struct.pack(f"<{len(col_major)}d", *col_major))
    body = _mat_pack(15, zlib.compress(_mat_pack(14, flags + dims + nm + real)))
    hdr = b"MATLAB 5.0 MAT-file, Platform: cleanroom-selftest".ljust(116, b" ")
    dest.write_bytes(hdr + (b"\x00" * 8) + struct.pack("<H", 0x0100) + b"IM" + body)


def _build_xlsx(dest: Path, sheets: list[tuple[str, list[list[Any]]]]) -> None:
    def _col(idx: int) -> str:
        out, n = "", idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            out = chr(65 + rem) + out
        return out

    def _xml_sheet(rows: list[list[Any]]) -> str:
        parts = []
        for ri, row in enumerate(rows, start=1):
            cells = []
            for ci, val in enumerate(row):
                if val is None:
                    continue
                ref = f"{_col(ci)}{ri}"
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                else:
                    esc = str(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{esc}</t></is></c>')
            parts.append(f'<row r="{ri}">{"".join(cells)}</row>')
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(parts)}</sheetData></worksheet>'
        )

    sh_tags, rels, ovs = [], [], []
    for i, (nm, _) in enumerate(sheets, start=1):
        esc = nm.replace("&", "&amp;").replace('"', "&quot;")
        sh_tags.append(f'<sheet name="{esc}" sheetId="{i}" r:id="rId{i}"/>')
        rels.append(
            f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
        )
        ovs.append(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            + "".join(ovs)
            + "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(sh_tags)}</sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(rels)
            + "</Relationships>",
        )
        for i, (_, rows) in enumerate(sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", _xml_sheet(rows))


def _build_pdf(dest: Path, sentence: str) -> None:
    safe = sentence.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 11 Tf 45 720 Td ({safe}) Tj ET".encode("latin-1", errors="ignore")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offs = [0]
    for ob in objs:
        offs.append(len(buf))
        buf.extend(ob)
    xref = len(buf)
    buf.extend(f"xref\n0 {len(offs)}\n0000000000 65535 f \n".encode("ascii"))
    for o in offs[1:]:
        buf.extend(f"{o:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(offs)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    dest.write_bytes(bytes(buf))


class DiagnosticSuiteRunner:
    """Runs 12 multimodal & adversarial diagnostic checks in an isolated temporary directory."""

    def __init__(self, pkg_root: Path) -> None:
        self.pkg_root = pkg_root

    def run_all(self) -> dict[str, Any]:
        cases: list[tuple[str, Callable[[Path], CaseResult]]] = [
            ("membrane_demo_3_archetypes", self._case_membrane_demo),
            ("mat_197_curves_and_m_ceiling", self._case_mat_197_and_m),
            ("xlsx_12sheet_loo_r2_unit_conflict", self._case_xlsx_12sheet),
            ("paired_5split_and_judge_segregation", self._case_paired_judge),
            ("pdf_extract_and_quote_snap", self._case_pdf_quote_snap),
            ("mad_zero_quantized_fallback", self._case_mad_zero),
            ("wide_250x80_stress_and_budget", self._case_wide_250x80),
            ("corrupt_inputs_graceful_rc0", self._case_corrupt_inputs),
            ("clean_zero_anomaly_honest_list", self._case_zero_anomaly),
            ("json_schema_contract_and_empty_trap", self._case_json_schema_trap),
            ("sampl_epistemic_quote_traps", self._case_sampl_epistemic_traps),
            ("three_state_missing_and_empty", self._case_three_state),
        ]
        results: list[CaseResult] = []
        with tempfile.TemporaryDirectory(prefix="forensic_exp_st_") as td:
            root = Path(td)
            for idx, (label, fn) in enumerate(cases, start=1):
                sub = root / f"c{idx:02d}_{label}"
                sub.mkdir(parents=True, exist_ok=True)
                try:
                    results.append(fn(sub))
                except Exception as exc:
                    results.append(CaseResult(label, False, f"{type(exc).__name__}: {exc}"))

        passed = sum(1 for r in results if r.ok)
        return {
            "all_pass": passed == len(results),
            "passed": passed,
            "total": len(results),
            "checks": [{"name": r.name, "pass": r.ok, "detail": r.info} for r in results],
        }

    def _case_membrane_demo(self, td: Path) -> CaseResult:
        demo = self.pkg_root / "examples" / "membrane_permeation_demo"
        out_d, wk_d = td / "out", td / "work"
        ver, data = execute_oneshot_audit(demo, wk_d, out_d)
        anoms = {a["entity_id"]: a["archetype"] for a in (data.get("localized_anomalies") or []) if isinstance(a, dict) and "entity_id" in a}
        ok = (
            ver.ok
            and data.get("status") == "success"
            and anoms.get("MEM_L2_P3") == "narrow_localized_spike"
            and anoms.get("MEM_L3_P1") == "global_scaling_shift"
            and anoms.get("MEM_L3_P4") == "ceiling_saturation_clipping"
            and ver.result_json_bytes <= RESULT_BUDGET_BYTES
            and (out_d / "curve_metrics_catalog.csv").is_file()
        )
        return CaseResult("membrane_demo_3_archetypes", ok, f"ok={ver.ok},arch={anoms},B={ver.result_json_bytes}")

    def _case_mat_197_and_m(self, td: Path) -> CaseResult:
        in_d = td / "in"
        in_d.mkdir()
        (in_d / "case.json").write_text(
            json.dumps({"case_id": "st-mat197", "output_contract": {"case_id": "string", "status": "string", "summary": "string", "anomalies": "list"}}),
            encoding="utf-8",
        )
        (in_d / "bending_preprocess.m").write_text(
            "% Bending rig preprocessing\nload_cell_ceiling_N = 25.0;\n% Note: .mat stores uncalibrated force matrix.\n",
            encoding="utf-8",
        )
        mat: list[list[float]] = []
        for idx in range(197):
            jitter = 1.0 + 0.004 * ((idx % 5) - 2)
            base = [round(22.0 * math.sin((k + 1) / 17.0 * math.pi) * jitter, 4) for k in range(16)]
            if idx == 37:
                base = [round(v * 2.4, 4) for v in base]  # global_scaling_shift
            elif idx == 111:
                base[7] = round(base[7] + 14.5, 4)  # narrow_localized_spike
            elif idx == 189:
                base = [min(round(v * 1.45, 4), 25.0) for v in base]  # ceiling_saturation_clipping at 25.0
            mat.append(base)
        _build_mat_v5(in_d / "bending_197.mat", "bending_traces", mat)

        raw_m, _ = PureMatV5Decoder().read_matrices(in_d / "bending_197.mat")
        corpus = FormatIngestor().ingest(in_d)
        rep = ForensicsEngine().run(corpus)
        archs = {a.entity_id: a.archetype for a in rep.anomalies}
        ok = (
            len(raw_m.get("bending_traces", [])) == 197
            and len(rep.descriptors) == 197
            and any(c.value == 25.0 for c in corpus.ceiling_clues)
            and archs.get("bending_traces_T038") == "global_scaling_shift"
            and archs.get("bending_traces_T112") == "narrow_localized_spike"
            and archs.get("bending_traces_T190") == "ceiling_saturation_clipping"
            and rep.sensitivity is not None
            and rep.sensitivity.cv_collapse_ratio >= 3.0
        )
        return CaseResult("mat_197_curves_and_m_ceiling", ok, f"n={len(rep.descriptors)},cv_x={rep.sensitivity.cv_collapse_ratio if rep.sensitivity else 0},archs={list(archs.items())[:4]}")

    def _case_xlsx_12sheet(self, td: Path) -> CaseResult:
        in_d = td / "in"
        in_d.mkdir()
        (in_d / "case.json").write_text(
            json.dumps({"case_id": "st-xlsx12", "output_contract": {"case_id": "string", "status": "string", "summary": "string", "anomalies": "list"}}),
            encoding="utf-8",
        )
        sheets: list[tuple[str, list[list[Any]]]] = [
            ("TOC_Cover", [["Cefixime 12-Sheet Assay Workbook"], ["Sparse documentation sheet 1"]]),
            ("Protocol_Meta", [["Buffer: pH 7.2 phosphate, USP Apparatus II"]]),
            ("Unit_Legend", [["Sheet_04 reports mg/mL while Sheet_05 reports ug/mL."]]),
        ]
        # Calibration curve with 1 corrupted point -> tests LOO R^2
        cal_rows: list[list[Any]] = [["conc_mg/mL", "absorbance_AU"]]
        for i in range(1, 9):
            y = 0.05 * i + (0.65 if i == 6 else 0.0)
            cal_rows.append([float(i), round(y, 4)])
        sheets.append(("Calib_Sheet_04", cal_rows))

        for s in range(5, 13):
            ucol = "conc_ug/mL" if s == 5 else "dissolution_pct"
            rows: list[list[Any]] = [["sample_no", ucol]]
            for r in range(1, 10):
                val = 94.0 + 0.3 * (r % 3) + (42.0 if (s == 7 and r == 8) else 0.0)
                rows.append([r, round(val, 2)])
            sheets.append((f"Assay_Sheet_{s:02d}", rows))
        _build_xlsx(in_d / "cefixime_12sheet.xlsx", sheets)

        out_d, wk_d = td / "out", td / "work"
        ver, data = execute_oneshot_audit(in_d, wk_d, out_d)
        corpus = FormatIngestor().ingest(in_d)
        rep = ForensicsEngine().run(corpus)
        n_meta = sum(1 for g in corpus.grids if g.kind == SheetKind.METADATA_LEGEND)
        n_prim = sum(1 for g in corpus.grids if g.kind == SheetKind.PRIMARY_NUMERIC)
        loo_hit = any(lc.r2_all < 0.85 and lc.r2_loo >= 0.99 for lc in rep.linearity_checks)
        unit_conflict = any("mg/mL vs ug/mL" in a.snippet for a in corpus.ambiguities)

        # Adverse trap: force status='partial' and confirm verifier catches false partial downgrade!
        bad = dict(data)
        bad["status"] = "partial"
        (out_d / "result.json").write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        v_bad, _ = verify_deliverable_bundle(in_d, wk_d, out_d, autofix=False)
        caught_partial = any("FALSE_PARTIAL_DOWNGRADE" in e for e in v_bad.epistemic_violations)

        ok = ver.ok and data.get("status") == "success" and n_meta == 3 and n_prim == 9 and loo_hit and unit_conflict and caught_partial
        return CaseResult("xlsx_12sheet_loo_r2_unit_conflict", ok, f"meta={n_meta},prim={n_prim},loo={loo_hit},unit_c={unit_conflict},no_partial={caught_partial}")

    def _case_paired_judge(self, td: Path) -> CaseResult:
        in_d = td / "in"
        in_d.mkdir()
        (in_d / "case.json").write_text(
            json.dumps({"case_id": "st-iris5", "output_contract": {"case_id": "string", "status": "string", "summary": "string", "sampl_statistics": "list"}}),
            encoding="utf-8",
        )
        (in_d / "iris_5split.csv").write_text(
            "split_id,logreg_acc,rf_acc\ns1,0.933,0.967\ns2,0.900,0.967\ns3,0.933,0.933\ns4,0.933,0.967\ns5,0.867,0.933\n",
            encoding="utf-8",
        )
        (in_d / "judge_rubric_prompt.md").write_text("Auxiliary judge prompt with fake saturation 9999.\n", encoding="utf-8")
        ver, data = execute_oneshot_audit(in_d, td / "w", td / "o")
        corpus = FormatIngestor().ingest(in_d)
        sampl = data.get("sampl_statistics") or []
        has_nonindep = any("overlapping" in str(s.get("non_independence_note", "")).lower() for s in sampl if isinstance(s, dict))
        ok = ver.ok and len(corpus.segregated_judge_files) == 1 and len(sampl) == 1 and has_nonindep
        return CaseResult("paired_5split_and_judge_segregation", ok, f"ok={ver.ok},seg={corpus.segregated_judge_files},nonindep={has_nonindep}")

    def _case_pdf_quote_snap(self, td: Path) -> CaseResult:
        in_d, wk_d, out_d = td / "in", td / "w", td / "o"
        in_d.mkdir()
        (in_d / "case.json").write_text(
            json.dumps({"case_id": "st-pdf", "output_contract": {"case_id": "string", "status": "string", "summary": "string", "evidence": "list"}}),
            encoding="utf-8",
        )
        _build_pdf(in_d / "cefixime_full.pdf", "Primary USP dissolution acceptance threshold is 80 percent release at 45 minutes in pH 7.2 buffer.")
        prep = prepare_forensic_workspace(in_d, wk_d, out_d)
        # Write Agent result with slightly punctuation-drifted quote (tests >=0.90 snap)
        (out_d / "experimental-forensics-report.md").write_text(
            "# Report\nTrends, anomalies, ranked causes (correlation != causation), verification steps, follow-up plan.\n" + "Detail " * 30,
            encoding="utf-8",
        )
        res = {
            "case_id": "st-pdf",
            "status": "success",
            "summary": "Trends, anomalies, ranked causes, verification steps, follow-up plan.",
            "evidence": [{"source": "cefixime_full.pdf", "location": "p.1", "quote": "Primary USP dissolution acceptance threshold is 80 percent release at 45 minutes in pH 7.2 buffer"}],
        }
        (out_d / "result.json").write_text(json.dumps(res), encoding="utf-8")
        v1, _ = verify_deliverable_bundle(in_d, wk_d, out_d, autofix=True)
        # Trap: 0 quotes when PDF present MUST fail
        res["evidence"] = [{"source": "cefixime_full.pdf", "location": "p.1", "note": "missing quote field"}]
        (out_d / "result.json").write_text(json.dumps(res), encoding="utf-8")
        v2, _ = verify_deliverable_bundle(in_d, wk_d, out_d, autofix=False)
        ok = prep["pdf_pages_extracted"] >= 1 and v1.ok and v1.quote_stats.verified_quotes == 1 and (not v2.ok) and any("MISSING_PDF_QUOTE" in e for e in v2.epistemic_violations)
        return CaseResult("pdf_extract_and_quote_snap", ok, f"pages={prep['pdf_pages_extracted']},snap_ok={v1.ok},trap_no_q={not v2.ok}")

    def _case_mad_zero(self, td: Path) -> CaseResult:
        in_d = td / "in"
        in_d.mkdir()
        (in_d / "case.json").write_text(
            json.dumps({"case_id": "st-mad0", "output_contract": {"case_id": "string", "status": "string", "summary": "string", "anomalies": "list"}}),
            encoding="utf-8",
        )
        rows = ["sample_no,reading_mV"] + [f"{i},10.0" for i in range(1, 10)] + ["10,48.5"]
        (in_d / "quantized.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        ver, data = execute_oneshot_audit(in_d, td / "w", td / "o")
        anoms = data.get("anomalies") or []
        ok = ver.ok and any(isinstance(a, dict) and a.get("observed_value") == 48.5 for a in anoms)
        return CaseResult("mad_zero_quantized_fallback", ok, f"ok={ver.ok},anoms={len(anoms)}")

    def _case_wide_250x80(self, td: Path) -> CaseResult:
        in_d = td / "in"
        in_d.mkdir()
        (in_d / "case.json").write_text(
            json.dumps({
                "case_id": "st-wide250",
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
        hdr = ["sample_id", "batch", "channel"] + [f"t_{k}" for k in range(80)]
        lines = [",".join(hdr)]
        for i in range(250):
            if i == 15:
                vals = [f"{70.0 + 0.5 * k:.2f}" for k in range(80)]
            elif i == 140:
                vals = ["115.00"] * 80
            else:
                vals = [f"{10.0 + 0.2 * k + 0.04 * (i % 5):.2f}" for k in range(80)]
            lines.append(f"S{i:03d},B{(i % 4) + 1},CH{(i % 8) + 1}," + ",".join(vals))
        (in_d / "wide_250x80.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

        out_d, wk_d = td / "out", td / "work"
        ver, data = execute_oneshot_audit(in_d, wk_d, out_d)
        # Also test 32 KB bloat compaction keeping quotes & contract keys
        bloated = dict(data)
        bloated["debug_padding"] = [{"i": k, "txt": "verbose telemetry block " * 10} for k in range(110)]
        (out_d / "result.json").write_text(json.dumps(bloated, indent=2), encoding="utf-8")
        pre_sz = (out_d / "result.json").stat().st_size
        ver2, _ = verify_deliverable_bundle(in_d, wk_d, out_d, autofix=True)
        eids = {a.get("entity_id") for a in (data.get("anomalies") or []) if isinstance(a, dict)}
        ok = (
            ver.ok
            and ver2.ok
            and pre_sz > 30_000
            and ver2.result_json_bytes <= RESULT_BUDGET_BYTES
            and "S015" in eids
            and "S140" in eids
            and (out_d / "trace-metrics-summary.csv").is_file()
        )
        return CaseResult("wide_250x80_stress_and_budget", ok, f"pre={pre_sz}B,post={ver2.result_json_bytes}B,mirrored={(out_d / 'trace-metrics-summary.csv').is_file()}")

    def _case_corrupt_inputs(self, td: Path) -> CaseResult:
        in_d = td / "in"
        in_d.mkdir()
        (in_d / "case.json").write_text(
            json.dumps({"case_id": "st-corrupt", "output_contract": {"case_id": "string", "status": "string", "summary": "string"}}),
            encoding="utf-8",
        )
        (in_d / "broken.pdf").write_bytes(b"%PDF-1.4\nCORRUPT_STREAM_DATA_NOT_VALID")
        (in_d / "broken.xlsx").write_bytes(b"NOT_A_ZIP_WORKBOOK")
        (in_d / "broken.json").write_text("{malformed_json:", encoding="utf-8")
        (in_d / "good.csv").write_text("time_s,A1,A2,A3,A4\n0,1.0,1.1,1.0,1.2\n1,2.0,2.1,2.0,2.2\n2,3.0,3.1,3.0,3.2\n3,4.0,4.1,4.0,4.2\n", encoding="utf-8")
        ver, data = execute_oneshot_audit(in_d, td / "w", td / "o")
        ok = ver.ok and data.get("status") == "success"
        return CaseResult("corrupt_inputs_graceful_rc0", ok, f"ok={ver.ok},status={data.get('status')}")

    def _case_zero_anomaly(self, td: Path) -> CaseResult:
        in_d = td / "in"
        in_d.mkdir()
        (in_d / "case.json").write_text(
            json.dumps({"case_id": "st-clean0", "output_contract": {"case_id": "string", "status": "string", "summary": "string", "anomalies": "list"}}),
            encoding="utf-8",
        )
        lines = ["time_s,T1,T2,T3,T4,T5,T6"] + [f"{t}," + ",".join(f"{1.0 + 0.3 * t + 0.01 * j:.3f}" for j in range(6)) for t in range(10)]
        (in_d / "clean.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
        ver, data = execute_oneshot_audit(in_d, td / "w", td / "o")
        ok = ver.ok and data.get("anomalies") == []
        return CaseResult("clean_zero_anomaly_honest_list", ok, f"ok={ver.ok},anoms={data.get('anomalies')}")

    def _case_json_schema_trap(self, td: Path) -> CaseResult:
        in_d, wk_d, out_d = td / "in", td / "w", td / "o"
        in_d.mkdir()
        (in_d / "case.json").write_text(
            json.dumps({
                "case_id": "st-jschema",
                "output_contract": {
                    "case_id": {"type": "string", "description": "Case ID"},
                    "status": {"type": "string"},
                    "empirical_findings": {
                        "type": "object",
                        "properties": {"trend_summary": {"type": "string"}, "threshold_method": {"type": "string"}},
                        "required": ["trend_summary", "threshold_method"],
                    },
                    "ranked_causes": {"type": "array"},
                },
            }),
            encoding="utf-8",
        )
        (in_d / "s.csv").write_text("time_s,T1,T2,T3,T4\n0,1,1,1,1\n1,2,2,2,2\n2,3,3,3,3\n3,4,4,4,9\n", encoding="utf-8")
        v_ok, data = execute_oneshot_audit(in_d, wk_d, out_d)
        # Trap: empty ranked_causes & TODO stub MUST fail
        bad = json.loads(json.dumps(data))
        bad["ranked_causes"] = []
        bad["empirical_findings"]["threshold_method"] = "TODO"
        (out_d / "result.json").write_text(json.dumps(bad), encoding="utf-8")
        v_bad, _ = verify_deliverable_bundle(in_d, wk_d, out_d, autofix=False)
        ok = v_ok.ok and (not v_bad.ok) and len(v_bad.contract_violations) >= 2
        return CaseResult("json_schema_contract_and_empty_trap", ok, f"schema_ok={v_ok.ok},trap_errs={len(v_bad.contract_violations)}")

    def _case_sampl_epistemic_traps(self, td: Path) -> CaseResult:
        demo = self.pkg_root / "examples" / "membrane_permeation_demo"
        out_d, wk_d = td / "out", td / "work"
        _, data = execute_oneshot_audit(demo, wk_d, out_d)

        # Positive notation check: d_z and p = 1.0 should be accepted!
        good_alt = json.loads(json.dumps(data))
        good_alt["executive_summary"] = "Paired delta d_z=0.30, 95% CI [-0.04, 0.07], p = 1.0, BH-FDR p = 1.0."
        (out_d / "result.json").write_text(json.dumps(good_alt), encoding="utf-8")
        v_alt, _ = verify_deliverable_bundle(demo, wk_d, out_d, autofix=False)

        # Negative traps: bare NS, p < 0.05, wet-lab fabrication, single-cause certainty, ungrounded quote
        bad = json.loads(json.dumps(data))
        bad["executive_summary"] = (
            "Difference was NS (p < 0.05). We repeated the wet-lab experiments and definitively proved the single causal mechanism."
        )
        bad["evidence"] = [{"source": "membrane_rig_log.md", "location": "L1", "quote": "Invented sentence completely absent from every input file."}]
        (out_d / "result.json").write_text(json.dumps(bad), encoding="utf-8")
        v_bad, _ = verify_deliverable_bundle(demo, wk_d, out_d, autofix=False)
        ok = (
            v_alt.ok
            and (not v_bad.ok)
            and any("SAMPL_BARE_NS" in e for e in v_bad.sampl_violations)
            and any("SAMPL_THRESHOLD_P" in e for e in v_bad.sampl_violations)
            and any("EPISTEMIC_VIOLATION" in e for e in v_bad.epistemic_violations)
            and any("UNGROUNDED_QUOTE" in e for e in v_bad.epistemic_violations)
        )
        return CaseResult("sampl_epistemic_quote_traps", ok, f"alt_ok={v_alt.ok},sampl_v={len(v_bad.sampl_violations)},epi_v={len(v_bad.epistemic_violations)}")

    def _case_three_state(self, td: Path) -> CaseResult:
        vm, dm = execute_oneshot_audit(td / "no_dir", td / "wm", td / "om")
        in_e = td / "in_e"
        in_e.mkdir()
        (in_e / "case.json").write_text("{}\n", encoding="utf-8")
        ve, de = execute_oneshot_audit(in_e, td / "we", td / "oe")
        ok = vm.ok and dm.get("status") == "missing_input" and ve.ok and de.get("status") == "empty_input"
        return CaseResult("three_state_missing_and_empty", ok, f"missing={dm.get('status')},empty={de.get('status')}")
