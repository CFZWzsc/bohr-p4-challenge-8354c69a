"""Graceful multi-format experimental input reader with pure-Python fallbacks."""
from __future__ import annotations

import csv
import json
import re
import struct
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

ENTITY_ALIASES = (
    "cell_id",
    "trace_id",
    "curve_id",
    "sample_id",
    "specimen_id",
    "coupon_id",
    "reactor_id",
    "well_id",
    "channel_id",
    "series_id",
    "unit_id",
    "run_id",
    "id",
)
AXIS_ALIASES = (
    "time",
    "time_s",
    "time_min",
    "t_s",
    "t_min",
    "cycle",
    "cycle_index",
    "disp",
    "strain",
    "conc",
    "wavelength",
    "step",
    "x",
)
SPLIT_ALIASES = ("split_id", "fold_id", "cv_fold", "cv_split", "fold", "split", "partition", "seed")
SKIP_NAME_TOKENS = ("judge", "rubric", "grading_key", "answer_key", "eval_score")
CEILING_RE = re.compile(
    r"(?i)(?:ceiling|full[_ -]?scale|max[_ -]?cap|adc[_ -]?cap|load[_ -]?cell[_ -]?max|upper[_ -]?limit|clamp)\s*[:=]\s*([-+]?\d+(?:\.\d+)?)"
)
LOG_KEYWORD_RE = re.compile(
    r"(?i)(ceiling|clamp|full[- ]?scale|firmware|weigh(?:ing)?|slip|valve|switch|transient|spike|unit|omit|assumes?|assumed|loading|batch|nominal|calibration|gc|chromatogram|detector|sensor|saturation|outlier|fracture|bubble|gain|drift|error|review|confirm)"
)
UNIT_RE = re.compile(
    r"\b(mg/mL|ug/mL|mAh/g|mAh|LMH|mL/min|kPa|MPa|mV|kN|degC|wt%|mol%|%)\b"
)


@dataclass
class LogClue:
    source: str
    line_no: int
    category: str
    text: str
    mentioned_ids: list[str] = field(default_factory=list)


@dataclass
class TableBlock:
    source: str
    sheet: str
    headers: list[str]
    rows: list[list[str]]
    role: str = "primary_numeric"
    note: str = ""


@dataclass
class TraceSeries:
    series_id: str
    source: str
    sheet: str
    x_vals: list[float]
    y_vals: list[float]
    x_label: str = "index"
    y_label: str = "value"


@dataclass
class WorkspaceBundle:
    input_dir: Path
    case_path: Path | None
    case_id: str
    title: str
    input_state: str
    language: str
    contract: dict[str, Any]
    thresholds: dict[str, float]
    tables: list[TableBlock] = field(default_factory=list)
    traces: list[TraceSeries] = field(default_factory=list)
    texts: dict[str, str] = field(default_factory=dict)
    pdf_pages: list[dict[str, Any]] = field(default_factory=list)
    ceilings: list[dict[str, Any]] = field(default_factory=list)
    log_clues: list[LogClue] = field(default_factory=list)
    unit_mentions: dict[str, list[str]] = field(default_factory=dict)
    ignored_aux: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    raw_case: dict[str, Any] = field(default_factory=dict)


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return None if (fval != fval or abs(fval) == float("inf")) else fval
    txt = str(val).strip().replace(",", "")
    if not txt or txt.lower() in {"na", "nan", "null", "none", "n/a", "-", "--"}:
        return None
    try:
        fval = float(txt)
    except ValueError:
        return None
    return None if (fval != fval or abs(fval) == float("inf")) else fval


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_")


def _detect_lang(text: str) -> str:
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return "zh" if cjk >= 12 else "en"


def _is_aux_file(path: Path) -> bool:
    low = path.name.lower()
    return any(tok in low for tok in SKIP_NAME_TOKENS)


def _resolve_case_file(input_path: Path) -> tuple[Path, Path | None]:
    if input_path.is_file():
        return input_path.parent, input_path
    for name in ("case.json", "input.json"):
        cand = input_path / name
        if cand.is_file():
            return input_path, cand
    json_cands = sorted(
        p for p in input_path.glob("*.json") if p.is_file() and not _is_aux_file(p)
    )
    if json_cands:
        return input_path, json_cands[0]
    return input_path, None


def _classify_clue(line: str) -> str:
    low = line.lower()
    if any(k in low for k in ("ceiling", "clamp", "full-scale", "full scale", "adc", "saturation")):
        return "ceiling_or_clamp"
    if any(k in low for k in ("weigh", "slip", "loading", "gain", "dimension", "mass")):
        return "loading_or_scaling"
    if any(k in low for k in ("valve", "switch", "transient", "spike", "bubble", "glitch", "gc", "chromatogram")):
        return "transient_artifact"
    if any(k in low for k in ("unit", "omit", "assumed", "conversion")):
        return "unit_ambiguity"
    if any(k in low for k in ("calibrat", "firmware", "detector", "sensor", "nominal")):
        return "calibration_setting"
    return "log_note"


def _extract_clues(bundle: WorkspaceBundle, src: str, text: str, include_log_lines: bool = True) -> None:
    for m in CEILING_RE.finditer(text):
        val = _to_float(m.group(1))
        if val is not None:
            bundle.ceilings.append({"source": src, "value": val, "snippet": m.group(0)[:80]})
    found = sorted(set(UNIT_RE.findall(text)))
    if found:
        bundle.unit_mentions[src] = found
    if not include_log_lines:
        return
    id_re = re.compile(r"\b([A-Z][A-Z0-9]*_[A-Z0-9]+|split_\d+|fold_\d+)\b")
    for lno, raw_ln in enumerate(text.splitlines(), start=1):
        ln = raw_ln.strip()
        if not ln or ln.startswith("#"):
            continue
        if len(ln) < 12:
            continue
        if LOG_KEYWORD_RE.search(ln) or id_re.search(ln):
            ids = sorted(set(id_re.findall(ln)))
            bundle.log_clues.append(
                LogClue(
                    source=src,
                    line_no=lno,
                    category=_classify_clue(ln),
                    text=ln.lstrip("-* ").strip(),
                    mentioned_ids=ids,
                )
            )


def _read_delimited(path: Path, delimiter: str | None = None) -> TableBlock:
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return TableBlock(path.name, "", [], [], role="metadata_or_legend", note="empty file")
    delim = delimiter
    if delim is None:
        sample = "\n".join(lines[:5])
        if sample.count("\t") > sample.count(","):
            delim = "\t"
        elif sample.count(";") > sample.count(","):
            delim = ";"
        else:
            delim = ","
    reader = list(csv.reader(lines, delimiter=delim))
    first = reader[0]
    first_nums = sum(1 for c in first if _to_float(c) is not None)
    if len(first) == 2 and first_nums == 2:
        headers = ["x", path.stem]
        rows = reader
        note = "headerless_2col_trace"
    else:
        headers = [c.strip() or f"col_{i}" for i, c in enumerate(first)]
        rows = reader[1:]
        note = ""
    num_cells = sum(1 for r in rows for c in r if _to_float(c) is not None)
    role = "primary_numeric" if (len(rows) >= 2 and num_cells >= 2) else "metadata_or_legend"
    return TableBlock(path.name, "", headers, rows, role=role, note=note)


def _xlsx_stdlib_sheets(path: Path) -> list[TableBlock]:
    blocks: list[TableBlock] = []
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path, "r") as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")))
        sheet_names: list[tuple[str, str]] = []
        if "xl/workbook.xml" in zf.namelist():
            wb = ET.fromstring(zf.read("xl/workbook.xml"))
            rid_map: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in zf.namelist():
                rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                for rel in rels:
                    rid = rel.attrib.get("Id", "")
                    tgt = rel.attrib.get("Target", "").lstrip("/")
                    if not tgt.startswith("xl/"):
                        tgt = "xl/" + tgt
                    rid_map[rid] = tgt
            for sh in wb.findall(".//m:sheet", ns):
                name = sh.attrib.get("name", "Sheet")
                rid = sh.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "")
                tgt = rid_map.get(rid, "")
                if tgt and tgt in zf.namelist():
                    sheet_names.append((name, tgt))
        if not sheet_names:
            for nm in sorted(zf.namelist()):
                if nm.startswith("xl/worksheets/sheet") and nm.endswith(".xml"):
                    sheet_names.append((Path(nm).stem, nm))
        for sname, spath in sheet_names:
            sroot = ET.fromstring(zf.read(spath))
            parsed_rows: list[list[str]] = []
            for row_el in sroot.findall(".//m:sheetData/m:row", ns):
                vals: list[str] = []
                for c in row_el.findall("m:c", ns):
                    t_attr = c.attrib.get("t", "")
                    v_el = c.find("m:v", ns)
                    is_el = c.find("m:is", ns)
                    if t_attr == "s" and v_el is not None and v_el.text is not None:
                        idx = int(v_el.text)
                        vals.append(shared[idx] if 0 <= idx < len(shared) else "")
                    elif t_attr == "inlineStr" and is_el is not None:
                        vals.append("".join(t.text or "" for t in is_el.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")))
                    else:
                        vals.append(v_el.text if v_el is not None and v_el.text is not None else "")
                if any(v.strip() for v in vals):
                    parsed_rows.append(vals)
            if not parsed_rows:
                blocks.append(TableBlock(path.name, sname, [], [], role="metadata_or_legend", note="empty_sheet"))
                continue
            headers = [h.strip() or f"col_{i}" for i, h in enumerate(parsed_rows[0])]
            rows = parsed_rows[1:]
            num_cells = sum(1 for r in rows for c in r if _to_float(c) is not None)
            role = "primary_numeric" if (len(rows) >= 2 and num_cells >= 2) else "metadata_or_legend"
            blocks.append(TableBlock(path.name, sname, headers, rows, role=role))
    return blocks


def _read_xlsx(path: Path, warnings: list[str]) -> list[TableBlock]:
    try:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        out: list[TableBlock] = []
        for sname in wb.sheetnames:
            ws = wb[sname]
            raw_rows = [
                ["" if v is None else str(v).strip() for v in r]
                for r in ws.iter_rows(values_only=True)
            ]
            raw_rows = [r for r in raw_rows if any(c for c in r)]
            if not raw_rows:
                out.append(TableBlock(path.name, sname, [], [], role="metadata_or_legend", note="empty_sheet"))
                continue
            headers = [c or f"col_{i}" for i, c in enumerate(raw_rows[0])]
            rows = raw_rows[1:]
            num_cells = sum(1 for r in rows for c in r if _to_float(c) is not None)
            role = "primary_numeric" if (len(rows) >= 2 and num_cells >= 2) else "metadata_or_legend"
            out.append(TableBlock(path.name, sname, headers, rows, role=role))
        wb.close()
        return out
    except ImportError:
        return _xlsx_stdlib_sheets(path)
    except Exception as exc:
        warnings.append(f"xlsx_openpyxl_fallback:{path.name}:{type(exc).__name__}")
        try:
            return _xlsx_stdlib_sheets(path)
        except Exception as exc2:
            warnings.append(f"xlsx_read_failed:{path.name}:{type(exc2).__name__}")
            return []


def _read_mat_traces(path: Path, warnings: list[str]) -> list[TraceSeries]:
    traces: list[TraceSeries] = []
    try:
        import scipy.io  # type: ignore

        data = scipy.io.loadmat(str(path), squeeze_me=True)
        for key, val in data.items():
            if key.startswith("__"):
                continue
            if hasattr(val, "ndim"):
                if val.ndim == 2 and val.shape[0] >= 2 and val.shape[1] >= 2:
                    n_r, n_c = val.shape
                    if n_c > n_r * 3:
                        for idx in range(n_r):
                            ys = [_to_float(v) for v in val[idx]]
                            clean = [v for v in ys if v is not None]
                            if len(clean) >= 2:
                                traces.append(TraceSeries(f"{key}_{idx+1}", path.name, key, [float(i) for i in range(len(clean))], clean))
                    else:
                        for idx in range(n_c):
                            ys = [_to_float(val[r, idx]) for r in range(n_r)]
                            clean = [v for v in ys if v is not None]
                            if len(clean) >= 2:
                                traces.append(TraceSeries(f"{key}_{idx+1}", path.name, key, [float(i) for i in range(len(clean))], clean))
                elif val.ndim == 1 and len(val) >= 3:
                    clean = [v for v in (_to_float(x) for x in val) if v is not None]
                    if len(clean) >= 3:
                        traces.append(TraceSeries(key, path.name, key, [float(i) for i in range(len(clean))], clean))
        return traces
    except ImportError:
        pass
    except Exception as exc:
        warnings.append(f"mat_scipy_fallback:{path.name}:{type(exc).__name__}")

    # Pure-Python MAT v5 header probe (zero fabrication of curve values)
    try:
        blob = path.read_bytes()
        hdr = blob[:116].decode("latin-1", errors="replace").strip()
        if hdr.startswith("MATLAB 5.0"):
            warnings.append(f"mat_v5_header_only:{path.name}:{hdr[:48]}")
        elif len(blob) >= 8:
            magic = struct.unpack("<4s", blob[:4])[0]
            warnings.append(f"mat_binary_unparsed:{path.name}:{magic!r}")
    except Exception as exc:
        warnings.append(f"mat_read_failed:{path.name}:{type(exc).__name__}")
    return traces


def _read_pdf_pages(path: Path, warnings: list[str]) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    try:
        import fitz  # type: ignore

        doc = fitz.open(str(path))
        for i, page in enumerate(doc, start=1):
            txt = page.get_text("text").strip()
            if txt:
                pages.append({"source": path.name, "page": i, "text": txt})
        doc.close()
        return pages
    except ImportError:
        pass
    except Exception as exc:
        warnings.append(f"pdf_fitz_fallback:{path.name}:{type(exc).__name__}")

    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(path))
        for i, page in enumerate(reader.pages, start=1):
            txt = (page.extract_text() or "").strip()
            if txt:
                pages.append({"source": path.name, "page": i, "text": txt})
        return pages
    except ImportError:
        warnings.append(f"pdf_no_parser_installed:{path.name}")
    except Exception as exc:
        warnings.append(f"pdf_read_failed:{path.name}:{type(exc).__name__}")
    return pages


def _table_to_traces(block: TableBlock) -> list[TraceSeries]:
    if block.role != "primary_numeric" or len(block.headers) < 2 or len(block.rows) < 3:
        return []
    norm_hdrs = [_norm_key(h) for h in block.headers]
    # Skip paired CV split tables
    if any(h in SPLIT_ALIASES for h in norm_hdrs):
        return []
    # Long-form table with entity alias column
    entity_idx = next((i for i, h in enumerate(norm_hdrs) if h in ENTITY_ALIASES), None)
    if entity_idx is not None and len(block.headers) >= 3:
        x_idx = next((i for i, h in enumerate(norm_hdrs) if h in AXIS_ALIASES), None)
        num_cols = []
        for ci in range(len(block.headers)):
            if ci in (entity_idx, x_idx):
                continue
            hits = sum(1 for r in block.rows if ci < len(r) and _to_float(r[ci]) is not None)
            if hits >= max(3, int(0.6 * len(block.rows))):
                num_cols.append(ci)
        if num_cols:
            y_idx = num_cols[0]
            grouped: dict[str, tuple[list[float], list[float]]] = {}
            for ridx, r in enumerate(block.rows):
                if entity_idx >= len(r) or y_idx >= len(r):
                    continue
                yv = _to_float(r[y_idx])
                if yv is None:
                    continue
                sid = r[entity_idx].strip() or f"row_{ridx+1}"
                xv = _to_float(r[x_idx]) if (x_idx is not None and x_idx < len(r)) else float(len(grouped.get(sid, ([], []))[0]))
                if xv is None:
                    xv = float(len(grouped.get(sid, ([], []))[0]))
                grouped.setdefault(sid, ([], []))[0].append(xv)
                grouped[sid][1].append(yv)
            out = [
                TraceSeries(
                    sid,
                    block.source,
                    block.sheet,
                    xs,
                    ys,
                    block.headers[x_idx] if x_idx is not None else "index",
                    block.headers[y_idx],
                )
                for sid, (xs, ys) in grouped.items()
                if len(ys) >= 3
            ]
            if len(out) >= 2:
                return out

    # Wide-form matrix (first column optional x-axis, remaining columns numeric series)
    x_idx = next((i for i, h in enumerate(norm_hdrs) if h in AXIS_ALIASES), 0)
    x_vals_all = [_to_float(r[x_idx]) if x_idx < len(r) else None for r in block.rows]
    use_x = sum(1 for v in x_vals_all if v is not None) >= max(3, int(0.7 * len(block.rows)))
    traces: list[TraceSeries] = []
    for ci, hdr in enumerate(block.headers):
        if use_x and ci == x_idx:
            continue
        xs: list[float] = []
        ys: list[float] = []
        for ridx, r in enumerate(block.rows):
            if ci >= len(r):
                continue
            yv = _to_float(r[ci])
            if yv is None:
                continue
            xv = x_vals_all[ridx] if (use_x and x_vals_all[ridx] is not None) else float(ridx)
            xs.append(float(xv))
            ys.append(yv)
        if len(ys) >= 3:
            traces.append(
                TraceSeries(
                    hdr,
                    block.source,
                    block.sheet,
                    xs,
                    ys,
                    block.headers[x_idx] if use_x else "index",
                    hdr,
                )
            )
    return traces


def load_case_workspace(input_path: Path) -> WorkspaceBundle:
    if not input_path.exists():
        return WorkspaceBundle(
            input_dir=input_path,
            case_path=None,
            case_id="missing-input",
            title="Missing Input Path",
            input_state="missing_input",
            language="en",
            contract={},
            thresholds={"outlier_z": 3.5, "flat_top_points": 3.0},
            warnings=[f"input_not_found:{input_path}"],
        )

    base_dir, case_path = _resolve_case_file(input_path)
    raw_case: dict[str, Any] = {}
    warnings: list[str] = []
    if case_path is not None:
        try:
            loaded = json.loads(case_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                raw_case = loaded
            else:
                warnings.append(f"case_json_not_dict:{case_path.name}")
        except Exception as exc:
            warnings.append(f"case_json_parse_error:{case_path.name}:{type(exc).__name__}")

    if case_path is not None and not raw_case:
        state = "empty_input"
    else:
        state = "ok"

    case_id = str(raw_case.get("case_id") or raw_case.get("id") or base_dir.name or "experiment-case")
    title = str(raw_case.get("title") or raw_case.get("name") or f"Experimental Audit: {case_id}")
    contract = raw_case.get("output_contract") if isinstance(raw_case.get("output_contract"), dict) else {}
    th_raw = raw_case.get("thresholds") if isinstance(raw_case.get("thresholds"), dict) else {}
    thresholds = {
        "outlier_z": float(_to_float(th_raw.get("outlier_z")) or 3.5),
        "flat_top_points": float(_to_float(th_raw.get("flat_top_points")) or 3.0),
    }

    bundle = WorkspaceBundle(
        input_dir=base_dir,
        case_path=case_path,
        case_id=case_id,
        title=title,
        input_state=state,
        language="en",
        contract=contract,
        thresholds=thresholds,
        warnings=warnings,
        raw_case=raw_case,
    )

    files = sorted(p for p in base_dir.iterdir() if p.is_file())
    for fp in files:
        if case_path is not None and fp.resolve() == case_path.resolve():
            continue
        if _is_aux_file(fp):
            bundle.ignored_aux.append(fp.name)
            continue
        suf = fp.suffix.lower()
        if suf in {".csv", ".tsv"}:
            blk = _read_delimited(fp, "\t" if suf == ".tsv" else None)
            bundle.tables.append(blk)
            bundle.traces.extend(_table_to_traces(blk))
            _extract_clues(bundle, fp.name, " ".join(blk.headers), include_log_lines=False)
        elif suf in {".xlsx", ".xlsm"}:
            for blk in _read_xlsx(fp, bundle.warnings):
                bundle.tables.append(blk)
                bundle.traces.extend(_table_to_traces(blk))
                _extract_clues(bundle, f"{fp.name}:{blk.sheet}", " ".join(blk.headers), include_log_lines=False)
        elif suf == ".mat":
            bundle.traces.extend(_read_mat_traces(fp, bundle.warnings))
        elif suf == ".pdf":
            pages = _read_pdf_pages(fp, bundle.warnings)
            bundle.pdf_pages.extend(pages)
            if pages:
                joined = "\n".join(pg["text"] for pg in pages)
                bundle.texts[fp.name] = joined[:16000]
                _extract_clues(bundle, fp.name, joined)
        elif suf in {".md", ".txt", ".log", ".m"}:
            txt = fp.read_text(encoding="utf-8", errors="replace")
            if suf == ".txt":
                # Detect headerless numeric trace files
                lines = [ln for ln in txt.splitlines() if ln.strip()]
                if len(lines) >= 4 and sum(1 for ln in lines[:4] if len(re.split(r"[\s,;]+", ln.strip())) == 2 and all(_to_float(t) is not None for t in re.split(r"[\s,;]+", ln.strip()))) == 4:
                    rows = [re.split(r"[\s,;]+", ln.strip()) for ln in lines]
                    blk = TableBlock(fp.name, "", ["x", fp.stem], rows, role="primary_numeric", note="headerless_txt_trace")
                    bundle.tables.append(blk)
                    bundle.traces.extend(_table_to_traces(blk))
                    continue
            bundle.texts[fp.name] = txt[:16000]
            _extract_clues(bundle, fp.name, txt)

    # Inline embedded records inside case.json if no external numeric tables exist
    if not bundle.tables and not bundle.traces:
        for key in ("measurements", "records", "data", "samples", "readings"):
            val = raw_case.get(key)
            if isinstance(val, list) and val and isinstance(val[0], dict):
                hdrs = list(val[0].keys())
                rows = [[str(item.get(h, "")) for h in hdrs] for item in val]
                blk = TableBlock(case_path.name if case_path else "case.json", key, hdrs, rows, role="primary_numeric")
                bundle.tables.append(blk)
                bundle.traces.extend(_table_to_traces(blk))

    lang_blob = "\n".join(bundle.texts.values()) + " " + title
    bundle.language = _detect_lang(lang_blob)
    if bundle.input_state == "ok" and not bundle.tables and not bundle.traces and not bundle.texts and not bundle.pdf_pages:
        bundle.input_state = "empty_input"
    return bundle
