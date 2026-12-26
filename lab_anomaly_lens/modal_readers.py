"""Guarded multimodal ingestion layer for experimental files (MAT, XLSX, PDF, CSV/TSV, JSON, DOCX, TXT/LOG).

Every optional third-party package is imported inside `try ... except ImportError:` with
deterministic pure-Python fallbacks so the decoder never crashes in minimal containers.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import numpy as _NP
except ImportError:
    _NP = None

try:
    from scipy.io import loadmat as _SCIPY_LOADMAT
except ImportError:
    _SCIPY_LOADMAT = None

try:
    import h5py as _H5PY
except ImportError:
    _H5PY = None

try:
    import openpyxl as _OPENPYXL
except ImportError:
    _OPENPYXL = None

try:
    import fitz as _FITZ
except ImportError:
    _FITZ = None

try:
    import pypdf as _PYPDF
except ImportError:
    _PYPDF = None

try:
    import docx as _DOCX
except ImportError:
    _DOCX = None

SPREADSHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
OFFICE_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

EXCEL_ERRORS = frozenset({"#REF!", "#DIV/0!", "#VALUE!", "#N/A", "#NAME?", "#NUM!", "#NULL!"})
NUM_TOKEN_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
UNIT_NUM_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z%°μµ/^\-0-9]{0,12})$"
)
CELL_COORD_RE = re.compile(r"^([A-Za-z]+)(\d+)$")
UNIT_MENTION_RE = re.compile(
    r"\b(?:mg/mL|ug/mL|µg/mL|μg/mL|ng/mL|mmol/L|umol/L|µmol/L|mM|µM|MPa|GPa|kPa|Pa|kN|mN|N/mm|mm|cm|um|µm|nm|mL|uL|µL|mg|kg|rpm|min|sec|ms|Hz|°C|K|pH|%|RSD|CV)\b"
)
SPEC_MENTION_RE = re.compile(
    r"(?:Table\s+\d+|Fig(?:ure)?\.?\s*\d+|表\s*\d+|图\s*\d+|RSD|LOQ|LOD|USP|ICH|Q30|Q45|±|p\s*[<≤=]\s*0\.\d+|R\^?2|threshold|cutoff|limit|阈值|限度|偏差)",
    re.I,
)
SKIP_INPUT_NAMES = frozenset(
    {
        "result.json",
        "report.md",
        "validation.json",
        "provenance.json",
        "audit_summary.json",
        "computed_facts.json",
        "analysis_brief.md",
        "trace_metrics_full.csv",
    }
)
MAX_XLSX_SHEETS = 64


@dataclass
class TableArtifact:
    table_id: str
    source_file: str
    sheet_or_var: str
    role: str
    headers: List[str]
    rows: List[Dict[str, Any]]
    preamble: List[str] = field(default_factory=list)
    formula_cells: int = 0
    formula_errors: List[Dict[str, Any]] = field(default_factory=list)
    formula_empty_cache: List[Dict[str, Any]] = field(default_factory=list)
    reader: str = "stdlib"


@dataclass
class TraceBundle:
    bundle_id: str
    source_file: str
    variable_name: str
    trace_ids: List[str]
    axis_name: Optional[str]
    axis_values: Optional[List[float]]
    traces: List[List[Optional[float]]]
    orientation_note: str
    reader: str = "stdlib"


@dataclass
class DocumentDigest:
    source_file: str
    doc_kind: str
    reader: str
    page_count: int
    extracted_relpath: Optional[str]
    headings: List[str] = field(default_factory=list)
    units_found: List[str] = field(default_factory=list)
    spec_lines: List[str] = field(default_factory=list)
    char_count: int = 0
    note: str = ""


@dataclass
class IngestionBundle:
    case_id: Optional[str]
    case_loaded: bool
    case_missing: bool
    case_empty: bool
    case_obj: Dict[str, Any]
    task_text: str
    manifest: List[Dict[str, Any]] = field(default_factory=list)
    tables: List[TableArtifact] = field(default_factory=list)
    trace_bundles: List[TraceBundle] = field(default_factory=list)
    documents: List[DocumentDigest] = field(default_factory=list)
    mat_variables: List[Dict[str, Any]] = field(default_factory=list)
    sheet_inventory: List[Dict[str, Any]] = field(default_factory=list)
    unreadable_files: List[Dict[str, str]] = field(default_factory=list)
    ingest_errors: List[str] = field(default_factory=list)


def safe_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return None if (math.isnan(val) or math.isinf(val)) else val
    if _NP is not None and isinstance(raw, _NP.generic):
        try:
            val = float(raw.item())
            return None if (math.isnan(val) or math.isinf(val)) else val
        except (TypeError, ValueError):
            return None
    if isinstance(raw, str):
        cleaned = raw.strip().replace(",", "")
        if not cleaned or cleaned in EXCEL_ERRORS:
            return None
        if NUM_TOKEN_RE.match(cleaned):
            try:
                val = float(cleaned)
                return None if (math.isnan(val) or math.isinf(val)) else val
            except ValueError:
                return None
        m = UNIT_NUM_RE.match(cleaned)
        if m and m.group(2) and not m.group(2)[0].isdigit():
            try:
                val = float(m.group(1))
                return None if (math.isnan(val) or math.isinf(val)) else val
            except ValueError:
                return None
    return None


def file_sha256_prefix(path: Path, length: int = 16) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for block in iter(lambda: fh.read(65536), b""):
                digest.update(block)
        return digest.hexdigest()[:length]
    except OSError:
        return None


def _read_text_resilient(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except (OSError, UnicodeDecodeError):
            continue
    return ""


def _col_letters_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - 64)
    return max(0, idx - 1)


def _split_grid_preamble_and_table(
    grid: List[List[Any]],
) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    non_empty = [
        (r_idx, [("" if c is None else str(c).strip()) for c in row])
        for r_idx, row in enumerate(grid)
        if any(c is not None and str(c).strip() != "" for c in row)
    ]
    if not non_empty:
        return [], [], []
    if len(non_empty) == 1:
        line = " | ".join(x for x in non_empty[0][1] if x)
        return ([line] if line else []), [], []

    # Locate the most plausible header row within the first 15 non-empty rows
    best_pos = 0
    best_score = -1.0
    max_width = max(len(r) for _, r in non_empty[:200])
    for pos, (_, cells) in enumerate(non_empty[:15]):
        filled = [c for c in cells if c]
        if len(filled) < 2:
            continue
        num_cnt = sum(1 for c in filled if safe_float(c) is not None)
        text_cnt = len(filled) - num_cnt
        text_ratio = text_cnt / max(len(filled), 1)
        width_ratio = len(filled) / max(max_width, 1)
        # Prefer rows that are predominantly text headers and match table width
        score = text_ratio * 2.5 + width_ratio * 1.5 - (0.04 * pos)
        if pos + 1 < len(non_empty):
            nxt_filled = [c for c in non_empty[pos + 1][1] if c]
            nxt_num = sum(1 for c in nxt_filled if safe_float(c) is not None)
            if nxt_filled and (nxt_num / len(nxt_filled)) >= 0.35:
                score += 1.2
        if score > best_score:
            best_score = score
            best_pos = pos

    first_row_filled = [c for c in non_empty[best_pos][1] if c]
    all_numeric_first = bool(first_row_filled) and all(
        safe_float(c) is not None for c in first_row_filled
    )

    preamble: List[str] = []
    for _, cells in non_empty[:best_pos]:
        line = " | ".join(c for c in cells if c)
        if line:
            preamble.append(line[:240])

    if all_numeric_first and best_pos == 0:
        width = max(len(r) for _, r in non_empty)
        headers = [f"col_{i + 1}" for i in range(width)]
        data_slice = non_empty
    else:
        raw_hdr = non_empty[best_pos][1]
        width = max(len(raw_hdr), max((len(r) for _, r in non_empty[best_pos + 1 :]), default=len(raw_hdr)))
        seen: Dict[str, int] = {}
        headers = []
        for idx in range(width):
            lbl = raw_hdr[idx].strip() if idx < len(raw_hdr) and raw_hdr[idx].strip() else f"col_{idx + 1}"
            lbl = re.sub(r"\s+", " ", lbl)[:80]
            cnt = seen.get(lbl, 0)
            seen[lbl] = cnt + 1
            headers.append(lbl if cnt == 0 else f"{lbl}_{cnt + 1}")
        data_slice = non_empty[best_pos + 1 :]

    records: List[Dict[str, Any]] = []
    for _, cells in data_slice:
        rec = {headers[i]: (cells[i] if i < len(cells) else "") for i in range(len(headers))}
        if any(v != "" for v in rec.values()):
            records.append(rec)
    return preamble, headers, records


def _classify_table_role(headers: List[str], rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return "empty_sheet"
    if len(rows) < 2:
        return "metadata_or_index"
    num_cols = 0
    for col in headers:
        vals = [row.get(col) for row in rows if row.get(col) not in (None, "")]
        if not vals:
            continue
        parsed = sum(1 for v in vals if safe_float(v) is not None)
        if parsed >= 2 and (parsed / len(vals)) >= 0.55:
            num_cols += 1
    if num_cols >= 1:
        return "primary_numeric_table"
    return "metadata_or_index"


def decode_delimited_file(path: Path) -> List[TableArtifact]:
    raw_text = _read_text_resilient(path)
    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        return []
    head = "\n".join(lines[:20])
    ext = path.suffix.lower()
    if ext == ".tsv" or head.count("\t") > head.count(","):
        delim: Optional[str] = "\t"
    elif head.count(",") > 0:
        delim = ","
    elif head.count(";") > 0:
        delim = ";"
    else:
        delim = None
    try:
        if delim is None:
            grid = [re.split(r"\s+", ln.strip()) for ln in lines]
        else:
            grid = list(csv.reader(lines, delimiter=delim))
    except csv.Error:
        return []
    preamble, headers, rows = _split_grid_preamble_and_table(grid)
    role = _classify_table_role(headers, rows)
    return [
        TableArtifact(
            table_id=path.name,
            source_file=path.name,
            sheet_or_var=path.stem,
            role=role,
            headers=headers,
            rows=rows,
            preamble=preamble,
            reader="csv_stdlib",
        )
    ]


def _decode_xlsx_stdlib(path: Path) -> Tuple[List[TableArtifact], List[Dict[str, Any]]]:
    tables: List[TableArtifact] = []
    inventory: List[Dict[str, Any]] = []
    try:
        with zipfile.ZipFile(path) as zf:
            shared: List[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                try:
                    sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                    for si in sroot.findall(SPREADSHEET_NS + "si"):
                        shared.append("".join(t.text or "" for t in si.iter(SPREADSHEET_NS + "t")))
                except ET.ParseError:
                    pass
            sheet_pairs: List[Tuple[str, str]] = []
            try:
                wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
                rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                rel_map: Dict[str, str] = {}
                for rel in rel_root.findall(PKG_REL_NS + "Relationship"):
                    tgt = (rel.get("Target") or "").lstrip("/")
                    rel_map[rel.get("Id") or ""] = tgt if tgt.startswith("xl/") else f"xl/{tgt}"
                for sh in wb_root.iter(SPREADSHEET_NS + "sheet"):
                    rid = sh.get(OFFICE_REL_NS + "id") or ""
                    sname = sh.get("name") or "Sheet"
                    if rid in rel_map:
                        sheet_pairs.append((sname, rel_map[rid]))
            except (KeyError, ET.ParseError):
                ws_names = sorted(n for n in zf.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
                sheet_pairs = [(f"Sheet{i + 1}", nm) for i, nm in enumerate(ws_names)]

            for sname, spath in sheet_pairs[:MAX_XLSX_SHEETS]:
                try:
                    root = ET.fromstring(zf.read(spath))
                except (KeyError, ET.ParseError):
                    continue
                row_map: Dict[int, Dict[int, str]] = {}
                max_col = 0
                f_count = 0
                f_errs: List[Dict[str, Any]] = []
                f_empty: List[Dict[str, Any]] = []
                for row_el in root.iter(SPREADSHEET_NS + "row"):
                    r_num = int(row_el.get("r") or (len(row_map) + 1))
                    cells: Dict[int, str] = {}
                    for c_el in row_el.findall(SPREADSHEET_NS + "c"):
                        cref = c_el.get("r") or ""
                        m = CELL_COORD_RE.match(cref)
                        if not m:
                            continue
                        c_idx = _col_letters_to_idx(m.group(1))
                        ctype = c_el.get("t") or "n"
                        f_el = c_el.find(SPREADSHEET_NS + "f")
                        has_formula = f_el is not None and bool((f_el.text or "").strip())
                        if has_formula:
                            f_count += 1
                        val = ""
                        if ctype == "inlineStr":
                            is_el = c_el.find(SPREADSHEET_NS + "is")
                            val = "".join(t.text or "" for t in is_el.iter(SPREADSHEET_NS + "t")) if is_el is not None else ""
                        else:
                            v_el = c_el.find(SPREADSHEET_NS + "v")
                            raw_v = v_el.text if (v_el is not None and v_el.text is not None) else ""
                            if ctype == "s":
                                try:
                                    val = shared[int(raw_v)]
                                except (ValueError, IndexError):
                                    val = ""
                            elif ctype == "b":
                                val = "TRUE" if raw_v == "1" else "FALSE"
                            else:
                                val = raw_v
                        if val in EXCEL_ERRORS and len(f_errs) < 20:
                            f_errs.append({"sheet": sname, "cell": cref, "error": val})
                        if has_formula and val == "" and len(f_empty) < 20:
                            f_empty.append({"sheet": sname, "cell": cref, "formula": (f_el.text or "")[:80]})
                        cells[c_idx] = val
                        max_col = max(max_col, c_idx + 1)
                    if cells:
                        row_map[r_num] = cells
                grid = [
                    [row_map[r].get(c, "") for c in range(max_col)]
                    for r in sorted(row_map)
                ]
                preamble, headers, rows = _split_grid_preamble_and_table(grid)
                role = _classify_table_role(headers, rows)
                inventory.append(
                    {
                        "file": path.name,
                        "sheet": sname,
                        "role": role,
                        "rows": len(rows),
                        "cols": len(headers),
                        "formula_cells": f_count,
                        "formula_error_count": len(f_errs),
                        "formula_empty_cache_count": len(f_empty),
                        "preamble_preview": preamble[:2],
                    }
                )
                tables.append(
                    TableArtifact(
                        table_id=f"{path.name}!{sname}",
                        source_file=path.name,
                        sheet_or_var=sname,
                        role=role,
                        headers=headers,
                        rows=rows,
                        preamble=preamble,
                        formula_cells=f_count,
                        formula_errors=f_errs,
                        formula_empty_cache=f_empty,
                        reader="zip_xml_stdlib",
                    )
                )
    except (OSError, zipfile.BadZipFile, KeyError):
        return [], []
    return tables, inventory


def decode_xlsx_file(path: Path) -> Tuple[List[TableArtifact], List[Dict[str, Any]]]:
    if _OPENPYXL is None:
        return _decode_xlsx_stdlib(path)
    tables: List[TableArtifact] = []
    inventory: List[Dict[str, Any]] = []
    wb_val = None
    wb_frm = None
    try:
        wb_val = _OPENPYXL.load_workbook(str(path), data_only=True, read_only=True)
        wb_frm = _OPENPYXL.load_workbook(str(path), data_only=False, read_only=True)
        for sname in wb_val.sheetnames[:MAX_XLSX_SHEETS]:
            ws_v = wb_val[sname]
            ws_f = wb_frm[sname] if sname in wb_frm.sheetnames else None
            val_grid = [list(r) for r in ws_v.iter_rows(values_only=True)]
            f_count = 0
            f_errs: List[Dict[str, Any]] = []
            f_empty: List[Dict[str, Any]] = []
            if ws_f is not None:
                for r_i, (rv, rf) in enumerate(
                    zip(val_grid, ws_f.iter_rows(values_only=True)), start=1
                ):
                    for c_i, (cv, cf) in enumerate(zip(rv, rf), start=1):
                        if isinstance(cv, str) and cv.strip() in EXCEL_ERRORS and len(f_errs) < 20:
                            f_errs.append({"sheet": sname, "row": r_i, "col": c_i, "error": cv.strip()})
                        if isinstance(cf, str) and cf.startswith("="):
                            f_count += 1
                            if cv is None and len(f_empty) < 20:
                                f_empty.append({"sheet": sname, "row": r_i, "col": c_i, "formula": cf[:80]})
            preamble, headers, rows = _split_grid_preamble_and_table(val_grid)
            role = _classify_table_role(headers, rows)
            inventory.append(
                {
                    "file": path.name,
                    "sheet": sname,
                    "role": role,
                    "rows": len(rows),
                    "cols": len(headers),
                    "formula_cells": f_count,
                    "formula_error_count": len(f_errs),
                    "formula_empty_cache_count": len(f_empty),
                    "preamble_preview": preamble[:2],
                }
            )
            tables.append(
                TableArtifact(
                    table_id=f"{path.name}!{sname}",
                    source_file=path.name,
                    sheet_or_var=sname,
                    role=role,
                    headers=headers,
                    rows=rows,
                    preamble=preamble,
                    formula_cells=f_count,
                    formula_errors=f_errs,
                    formula_empty_cache=f_empty,
                    reader="openpyxl_dual",
                )
            )
    except Exception:
        return _decode_xlsx_stdlib(path)
    finally:
        for wb in (wb_val, wb_frm):
            try:
                if wb is not None:
                    wb.close()
            except Exception:
                pass
    return tables, inventory


def _axis_smoothness_ratio(matrix: List[List[Optional[float]]]) -> float:
    """Estimate mean |adjacent step| / span along rows; lower means rows are continuous curves."""
    ratios: List[float] = []
    for row in matrix[: min(24, len(matrix))]:
        vals = [v for v in row if v is not None]
        if len(vals) < 4:
            continue
        span = max(vals) - min(vals)
        if span <= 1e-12:
            continue
        diffs = [abs(vals[i + 1] - vals[i]) for i in range(len(vals) - 1)]
        ratios.append((sum(diffs) / len(diffs)) / span)
    return (sum(ratios) / len(ratios)) if ratios else 1.0


def _transpose_2d(mat: List[List[Optional[float]]]) -> List[List[Optional[float]]]:
    if not mat:
        return []
    cols = len(mat[0])
    return [[row[c] for row in mat] for c in range(cols)]


def _to_2d_float_list(arr: Any) -> Optional[List[List[Optional[float]]]]:
    try:
        rows = arr.tolist() if hasattr(arr, "tolist") else arr
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], list):
            return None
        return [[safe_float(v) for v in row] for row in rows]
    except Exception:
        return None


def _to_1d_float_list(arr: Any) -> Optional[List[float]]:
    try:
        vals = arr.tolist() if hasattr(arr, "tolist") else arr
        if not isinstance(vals, list) or not vals or isinstance(vals[0], list):
            return None
        nums = [safe_float(v) for v in vals]
        if sum(1 for x in nums if x is not None) < max(2, int(0.8 * len(nums))):
            return None
        return [x for x in nums if x is not None]
    except Exception:
        return None


def _to_1d_str_list(arr: Any) -> Optional[List[str]]:
    try:
        vals = arr.tolist() if hasattr(arr, "tolist") else arr
        if not isinstance(vals, list) or not vals:
            return None
        out: List[str] = []
        for item in vals:
            if isinstance(item, (str, bytes)):
                s = item.decode("utf-8", "ignore") if isinstance(item, bytes) else item
                out.append(s.strip())
            elif isinstance(item, (list, tuple)) and len(item) == 1 and isinstance(item[0], str):
                out.append(item[0].strip())
            else:
                return None
        return out if any(out) else None
    except Exception:
        return None


def _scan_mat_v5_fallback(path: Path) -> List[Dict[str, Any]]:
    """Pure-Python MAT Level-5 header & variable tag probe when scipy/h5py are unavailable."""
    found: List[Dict[str, Any]] = []
    try:
        raw = path.read_bytes()
    except OSError:
        return found
    if len(raw) < 128:
        return found
    header_txt = raw[:116].decode("latin-1", "ignore").strip()
    endian = "<" if raw[126:128] == b"IM" else ">"
    found.append({"file": path.name, "variable": "__header__", "shape": [len(raw)], "dtype": "mat_v5_raw", "note": header_txt[:100]})
    pos = 128
    while pos + 8 <= len(raw) and len(found) < 32:
        dtype_id, nbytes = struct.unpack(endian + "II", raw[pos : pos + 8])
        pos += 8
        if nbytes <= 0 or pos + nbytes > len(raw):
            break
        chunk = raw[pos : pos + nbytes]
        pos += nbytes + ((8 - (nbytes % 8)) % 8)
        if dtype_id == 15:  # miCOMPRESSED
            try:
                chunk = zlib.decompress(chunk)
            except zlib.error:
                continue
        # Extract printable ASCII variable-name candidate inside miMATRIX header
        m = re.search(rb"[A-Za-z][A-Za-z0-9_]{1,40}", chunk[:128])
        if m:
            found.append(
                {
                    "file": path.name,
                    "variable": m.group(0).decode("ascii", "ignore"),
                    "shape": [len(chunk)],
                    "dtype": "mat_v5_unparsed_without_scipy",
                }
            )
    return found


def decode_mat_file(path: Path) -> Tuple[List[TraceBundle], List[TableArtifact], List[Dict[str, Any]]]:
    trace_bundles: List[TraceBundle] = []
    tables: List[TableArtifact] = []
    var_summaries: List[Dict[str, Any]] = []

    raw_vars: Dict[str, Any] = {}
    reader_used = "unavailable"

    if _SCIPY_LOADMAT is not None:
        try:
            loaded = _SCIPY_LOADMAT(str(path), squeeze_me=True, struct_as_record=False)
            raw_vars = {k: v for k, v in loaded.items() if not k.startswith("__")}
            reader_used = "scipy.io.loadmat"
        except NotImplementedError:
            reader_used = "mat_v73_hdf5_needed"
        except Exception:
            reader_used = "loadmat_failed"

    if not raw_vars and _H5PY is not None:
        try:
            with _H5PY.File(str(path), "r") as hf:
                def _walk_h5(grp: Any, prefix: str = "") -> None:
                    for key in grp.keys():
                        if key.startswith("#"):
                            continue
                        obj = grp[key]
                        full = f"{prefix}.{key}" if prefix else key
                        if hasattr(obj, "keys"):
                            _walk_h5(obj, full)
                        else:
                            try:
                                raw_vars[full] = obj[()]
                            except Exception:
                                pass
                _walk_h5(hf)
            if raw_vars:
                reader_used = "h5py_mat_v73"
        except Exception:
            pass

    if not raw_vars:
        var_summaries.extend(_scan_mat_v5_fallback(path))
        return trace_bundles, tables, var_summaries

    # Flatten MATLAB struct fields recursively
    flat_vars: Dict[str, Any] = {}
    def _flatten(name: str, obj: Any, depth: int = 0) -> None:
        if depth > 4:
            return
        if hasattr(obj, "_fieldnames") and getattr(obj, "_fieldnames"):
            for fn in getattr(obj, "_fieldnames"):
                _flatten(f"{name}.{fn}", getattr(obj, fn, None), depth + 1)
            return
        flat_vars[name] = obj

    for k, v in sorted(raw_vars.items()):
        _flatten(k, v)

    # First index 1D axis vectors & 1D string label vectors to disambiguate 2D matrix orientation
    axes_by_len: Dict[int, Tuple[str, List[float]]] = {}
    ids_by_len: Dict[int, Tuple[str, List[str]]] = {}
    for vname, val in flat_vars.items():
        shape = list(getattr(val, "shape", [])) if hasattr(val, "shape") else []
        dtype = str(getattr(val, "dtype", type(val).__name__))
        var_summaries.append({"file": path.name, "variable": vname, "shape": shape, "dtype": dtype, "reader": reader_used})
        if len(shape) == 1:
            s_list = _to_1d_str_list(val)
            if s_list and len(s_list) >= 4:
                ids_by_len.setdefault(len(s_list), (vname, s_list))
            else:
                f_list = _to_1d_float_list(val)
                if f_list and len(f_list) >= 4:
                    is_mono = all(f_list[i] <= f_list[i + 1] for i in range(len(f_list) - 1)) or all(
                        f_list[i] >= f_list[i + 1] for i in range(len(f_list) - 1)
                    )
                    if is_mono:
                        axes_by_len.setdefault(len(f_list), (vname, f_list))

    # Extract 2D trace matrices and 1D cell/object arrays of curves
    for vname, val in flat_vars.items():
        shape = list(getattr(val, "shape", [])) if hasattr(val, "shape") else []
        dtype = str(getattr(val, "dtype", type(val).__name__))
        if len(shape) == 1 and dtype == "object" and shape[0] >= 8:
            curves: List[List[Optional[float]]] = []
            t_ids: List[str] = []
            for idx, elem in enumerate(val):
                vec = _to_1d_float_list(elem)
                if vec and len(vec) >= 4:
                    curves.append([float(x) for x in vec])
                    t_ids.append(f"{vname}[{idx + 1}]")
                else:
                    mat2 = _to_2d_float_list(elem)
                    if mat2 and len(mat2) >= 4 and len(mat2[0]) == 2:
                        curves.append([row[1] for row in mat2])
                        t_ids.append(f"{vname}[{idx + 1}]")
            if len(curves) >= 8:
                trace_bundles.append(
                    TraceBundle(
                        bundle_id=f"{path.name}:{vname}",
                        source_file=path.name,
                        variable_name=vname,
                        trace_ids=t_ids,
                        axis_name=None,
                        axis_values=None,
                        traces=curves,
                        orientation_note=f"cell_array_of_{len(curves)}_variable_length_curves",
                        reader=reader_used,
                    )
                )
            continue

        if len(shape) == 2 and shape[0] >= 3 and shape[1] >= 3:
            mat = _to_2d_float_list(val)
            if mat is None:
                continue
            r_cnt, c_cnt = len(mat), len(mat[0])
            if r_cnt >= 8 and c_cnt >= 8:
                axis_name: Optional[str] = None
                axis_vals: Optional[List[float]] = None
                rows_are_traces = True
                orient_note = f"rows_as_traces ({r_cnt} traces x {c_cnt} points)"
                if r_cnt in ids_by_len and c_cnt not in ids_by_len:
                    rows_are_traces = True
                    orient_note = f"matched_id_vec:{ids_by_len[r_cnt][0]} ({r_cnt} traces x {c_cnt} pts)"
                elif c_cnt in ids_by_len and r_cnt not in ids_by_len:
                    rows_are_traces = False
                    orient_note = f"transposed_by_id_vec:{ids_by_len[c_cnt][0]} ({c_cnt} traces x {r_cnt} pts)"
                elif c_cnt in axes_by_len and r_cnt not in axes_by_len:
                    rows_are_traces = True
                    axis_name, axis_vals = axes_by_len[c_cnt]
                    orient_note = f"matched_axis:{axis_name} ({r_cnt} traces x {c_cnt} pts)"
                elif r_cnt in axes_by_len and c_cnt not in axes_by_len:
                    rows_are_traces = False
                    axis_name, axis_vals = axes_by_len[r_cnt]
                    orient_note = f"transposed_by_axis:{axis_name} ({c_cnt} traces x {r_cnt} pts)"
                else:
                    row_rough = _axis_smoothness_ratio(mat)
                    col_rough = _axis_smoothness_ratio(_transpose_2d(mat))
                    if col_rough * 1.35 < row_rough:
                        rows_are_traces = False
                        orient_note = f"transposed_by_curve_smoothness ({c_cnt} traces x {r_cnt} pts)"

                curves = mat if rows_are_traces else _transpose_2d(mat)
                n_traces = len(curves)
                if n_traces in ids_by_len:
                    t_ids = ids_by_len[n_traces][1]
                else:
                    t_ids = [f"trace_{i + 1:03d}" for i in range(n_traces)]
                if axis_vals is None and len(curves[0]) in axes_by_len:
                    axis_name, axis_vals = axes_by_len[len(curves[0])]
                trace_bundles.append(
                    TraceBundle(
                        bundle_id=f"{path.name}:{vname}",
                        source_file=path.name,
                        variable_name=vname,
                        trace_ids=t_ids,
                        axis_name=axis_name,
                        axis_values=axis_vals,
                        traces=curves,
                        orientation_note=orient_note,
                        reader=reader_used,
                    )
                )
            elif c_cnt <= 24:
                headers = [f"{vname}_c{i + 1}" for i in range(c_cnt)]
                rows = [{headers[j]: row[j] for j in range(c_cnt)} for row in mat]
                tables.append(
                    TableArtifact(
                        table_id=f"{path.name}:{vname}",
                        source_file=path.name,
                        sheet_or_var=vname,
                        role="primary_numeric_table",
                        headers=headers,
                        rows=rows,
                        reader=reader_used,
                    )
                )

    return trace_bundles, tables, var_summaries


def _pdf_stdlib_extract_pages(path: Path) -> List[str]:
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    cmap: Dict[int, str] = {}
    streams: List[bytes] = []
    for m in re.finditer(rb"\d+\s+\d+\s+obj(.*?)endobj", raw, re.S):
        body = m.group(1)
        sm = re.search(rb"stream\r?\n(.*?)\r?\nendstream", body, re.S)
        if not sm:
            continue
        blob = sm.group(1)
        if b"/FlateDecode" in body:
            try:
                blob = zlib.decompress(blob)
            except zlib.error:
                continue
        if b"beginbfchar" in blob or b"beginbfrange" in blob:
            for bm in re.finditer(rb"beginbfchar(.*?)endbfchar", blob, re.S):
                for s_hex, d_hex in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", bm.group(1)):
                    try:
                        cmap[int(s_hex, 16)] = bytes.fromhex(d_hex.decode("ascii")).decode("utf-16-be", "ignore")
                    except ValueError:
                        pass
        elif b"BT" in blob and (b"Tj" in blob or b"TJ" in blob):
            streams.append(blob)

    pages: List[str] = []
    for st in streams:
        parts = [
            tok.replace(rb"\(", b"(").replace(rb"\)", b")").replace(rb"\\", b"\\").decode("utf-8", "ignore")
            for tok in re.findall(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)", st)
        ]
        if not parts and cmap:
            for hx in re.findall(rb"<([0-9A-Fa-f]{2,})>", st):
                try:
                    bs = bytes.fromhex(hx.decode("ascii"))
                    parts.append("".join(cmap.get(b, "") for b in bs))
                except ValueError:
                    pass
        joined = " ".join(p.strip() for p in parts if p.strip())
        if len(joined) >= 12:
            pages.append(joined)
    return pages


def _digest_document_pages(
    source_file: str,
    doc_kind: str,
    reader: str,
    pages: List[str],
    work_dir: Optional[Path],
) -> DocumentDigest:
    extracted_rel: Optional[str] = None
    if work_dir is not None and pages:
        doc_dir = work_dir / "extracted_docs"
        doc_dir.mkdir(parents=True, exist_ok=True)
        out_name = f"{Path(source_file).stem}_{doc_kind}.md"
        out_path = doc_dir / out_name
        chunks = [f"# {source_file} ({reader}, {len(pages)} pages)\n"]
        for p_no, txt in enumerate(pages, start=1):
            chunks.append(f"\n## Page {p_no}\n\n{txt.strip()}\n")
        out_path.write_text("".join(chunks), encoding="utf-8", newline="\n")
        extracted_rel = f"/app/work/extracted_docs/{out_name}"

    units: List[str] = []
    headings: List[str] = []
    spec_lines: List[str] = []
    total_chars = 0
    for p_no, txt in enumerate(pages, start=1):
        total_chars += len(txt)
        for u in UNIT_MENTION_RE.findall(txt):
            if u not in units and len(units) < 25:
                units.append(u)
        for ln in txt.splitlines():
            clean = " ".join(ln.split())
            if not clean:
                continue
            if len(clean) <= 90 and (
                re.match(r"^(?:\d+(?:\.\d+)*\.?\s+[A-Z\u4e00-\u9fff]|Abstract|Introduction|Methods|Results|Discussion|Conclusion|摘要|方法|结果|讨论)", clean)
            ):
                if len(headings) < 16:
                    headings.append(f"p.{p_no}: {clean}")
            if SPEC_MENTION_RE.search(clean) and len(spec_lines) < 24:
                spec_lines.append(f"p.{p_no}: {clean[:180]}")

    note = "" if pages else "未提取到可读文本层（可能为纯扫描图像 PDF 或加密文档）"
    return DocumentDigest(
        source_file=source_file,
        doc_kind=doc_kind,
        reader=reader,
        page_count=len(pages),
        extracted_relpath=extracted_rel,
        headings=headings,
        units_found=units,
        spec_lines=spec_lines,
        char_count=total_chars,
        note=note,
    )


def decode_pdf_file(path: Path, work_dir: Optional[Path]) -> DocumentDigest:
    pages: List[str] = []
    reader = "unavailable"
    if _FITZ is not None:
        try:
            doc = _FITZ.open(str(path))
            pages = [page.get_text("text") or "" for page in doc]
            doc.close()
            if any(p.strip() for p in pages):
                reader = "pymupdf"
        except Exception:
            pages = []
    if not any(p.strip() for p in pages) and _PYPDF is not None:
        try:
            rdr = _PYPDF.PdfReader(str(path))
            pages = [(pg.extract_text() or "") for pg in rdr.pages]
            if any(p.strip() for p in pages):
                reader = "pypdf"
        except Exception:
            pages = []
    if not any(p.strip() for p in pages):
        tool = shutil.which("pdftotext")
        if tool:
            try:
                proc = subprocess.run(
                    [tool, "-layout", "-enc", "UTF-8", str(path), "-"],
                    capture_output=True,
                    timeout=45,
                )
                if proc.returncode == 0:
                    raw_txt = proc.stdout.decode("utf-8", "ignore")
                    cand = [seg for seg in raw_txt.split("\x0c") if seg.strip()]
                    if cand:
                        pages = cand
                        reader = "pdftotext"
            except (OSError, subprocess.SubprocessError):
                pass
    if not any(p.strip() for p in pages):
        cand = _pdf_stdlib_extract_pages(path)
        if cand:
            pages = cand
            reader = "pdf_stdlib_stream"
    return _digest_document_pages(path.name, "pdf", reader, pages, work_dir)


def decode_docx_file(path: Path, work_dir: Optional[Path]) -> DocumentDigest:
    lines: List[str] = []
    reader = "unavailable"
    if _DOCX is not None:
        try:
            d = _DOCX.Document(str(path))
            lines.extend(p.text.strip() for p in d.paragraphs if p.text.strip())
            for tbl in d.tables:
                for row in tbl.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    if any(cells):
                        lines.append("\t".join(cells))
            if lines:
                reader = "python_docx"
        except Exception:
            lines = []
    if not lines:
        try:
            with zipfile.ZipFile(path) as zf:
                root = ET.fromstring(zf.read("word/document.xml"))
            body = root.find(WORD_NS + "body")
            if body is not None:
                for el in body:
                    if el.tag == WORD_NS + "p":
                        txt = "".join(t.text or "" for t in el.iter(WORD_NS + "t")).strip()
                        if txt:
                            lines.append(txt)
                    elif el.tag == WORD_NS + "tbl":
                        for tr in el.findall(WORD_NS + "tr"):
                            cells = [
                                " ".join(t.text or "" for t in tc.iter(WORD_NS + "t")).strip()
                                for tc in tr.findall(WORD_NS + "tc")
                            ]
                            if any(cells):
                                lines.append("\t".join(cells))
            if lines:
                reader = "docx_zip_xml"
        except (OSError, zipfile.BadZipFile, KeyError, ET.ParseError):
            pass
    return _digest_document_pages(path.name, "docx", reader, ["\n".join(lines)] if lines else [], work_dir)


def decode_text_doc_file(path: Path, work_dir: Optional[Path]) -> DocumentDigest:
    content = _read_text_resilient(path)
    return _digest_document_pages(path.name, path.suffix.lstrip(".") or "txt", "text_utf8", [content] if content.strip() else [], work_dir)


def _extract_inline_json_tables(obj: Any, source_file: str) -> List[TableArtifact]:
    tables: List[TableArtifact] = []
    seen_sigs: set[str] = set()

    def _register(label: str, rows: List[Dict[str, Any]]) -> None:
        if len(rows) < 2:
            return
        headers = list(dict.fromkeys(k for r in rows for k in r.keys()))
        if not headers:
            return
        sig = f"{len(rows)}|{'|'.join(headers[:8])}|{json.dumps(rows[0], ensure_ascii=False, sort_keys=True)[:120]}"
        if sig in seen_sigs:
            return
        seen_sigs.add(sig)
        role = _classify_table_role(headers, rows)
        tables.append(
            TableArtifact(
                table_id=f"{source_file}:{label}",
                source_file=source_file,
                sheet_or_var=label,
                role=role,
                headers=headers,
                rows=rows,
                reader="inline_json",
            )
        )

    def _visit(node: Any, path_key: str, depth: int = 0) -> None:
        if depth > 5:
            return
        if isinstance(node, list) and len(node) >= 2:
            if all(isinstance(it, dict) for it in node):
                keys = list(dict.fromkeys(k for it in node for k in it.keys()))
                if len(keys) >= 2:
                    _register(path_key or "records", [{k: it.get(k) for k in keys} for it in node])
                    return
            elif all(isinstance(it, list) for it in node):
                _, hdrs, recs = _split_grid_preamble_and_table(node)
                if hdrs and recs:
                    _register(path_key or "matrix", recs)
                    return
            for i, it in enumerate(node[:16]):
                if isinstance(it, (dict, list)):
                    _visit(it, f"{path_key}[{i}]", depth + 1)
        elif isinstance(node, dict):
            list_cols = [k for k, v in node.items() if isinstance(v, list) and len(v) >= 2]
            if len(list_cols) >= 2 and len({len(node[k]) for k in list_cols}) == 1:
                if all(not isinstance(node[k][0], (dict, list)) for k in list_cols):
                    n = len(node[list_cols[0]])
                    _register(path_key or "columns", [{k: node[k][i] for k in list_cols} for i in range(n)])
                    return
            for k, v in node.items():
                if k in ("output_contract", "metadata", "thresholds", "schema"):
                    continue
                if isinstance(v, (dict, list)):
                    child = f"{path_key}.{k}" if path_key else str(k)
                    _visit(v, child, depth + 1)

    _visit(obj, "")
    return tables


def ingest_case_directory(
    input_dir_or_case: Path,
    work_dir: Optional[Path] = None,
) -> IngestionBundle:
    """Discover and decode all experimental files under `/input` (or around a given `case.json`)."""
    if input_dir_or_case.suffix.lower() == ".json":
        case_path = input_dir_or_case
        base_dir = case_path.parent
    else:
        base_dir = input_dir_or_case
        case_path = base_dir / "case.json"

    case_obj: Dict[str, Any] = {}
    case_loaded = False
    case_missing = not case_path.is_file()
    ingest_errors: List[str] = []

    if not case_missing:
        try:
            loaded = json.loads(case_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                case_obj = loaded
                case_loaded = True
            else:
                ingest_errors.append("case_json_root_not_object")
        except (OSError, ValueError) as exc:
            ingest_errors.append(f"case_json_parse_error:{type(exc).__name__}")
    else:
        ingest_errors.append("case_json_not_found")

    task_path = base_dir / "task.md"
    task_text = _read_text_resilient(task_path)[:16000] if task_path.is_file() else ""

    bundle = IngestionBundle(
        case_id=str(case_obj.get("case_id")) if case_obj.get("case_id") not in (None, "") else None,
        case_loaded=case_loaded,
        case_missing=case_missing,
        case_empty=(case_loaded and len(case_obj) == 0),
        case_obj=case_obj,
        task_text=task_text,
        ingest_errors=ingest_errors,
    )

    if case_loaded:
        bundle.tables.extend(_extract_inline_json_tables(case_obj, case_path.name))

    if not base_dir.is_dir():
        return bundle

    # Discover all files recursively under input_dir (excluding output artifacts)
    all_files = sorted(
        p
        for p in base_dir.rglob("*")
        if p.is_file() and p.name.lower() not in SKIP_INPUT_NAMES and "__pycache__" not in p.parts
    )

    ext_handlers: Dict[str, Callable[[Path], None]] = {}

    def _on_delimited(fp: Path) -> None:
        loaded_t = decode_delimited_file(fp)
        if loaded_t:
            bundle.tables.extend(loaded_t)
        else:
            bundle.unreadable_files.append({"file": fp.name, "reason": "empty_or_unreadable_delimited"})

    def _on_xlsx(fp: Path) -> None:
        tlist, inv = decode_xlsx_file(fp)
        bundle.sheet_inventory.extend(inv)
        if tlist:
            bundle.tables.extend(tlist)
        else:
            bundle.unreadable_files.append({"file": fp.name, "reason": "xlsx_decode_empty"})

    def _on_mat(fp: Path) -> None:
        tb, tl, vs = decode_mat_file(fp)
        bundle.mat_variables.extend(vs)
        bundle.trace_bundles.extend(tb)
        bundle.tables.extend(tl)
        if not tb and not tl and not vs:
            bundle.unreadable_files.append({"file": fp.name, "reason": "mat_decode_unavailable"})

    def _on_pdf(fp: Path) -> None:
        dig = decode_pdf_file(fp, work_dir)
        bundle.documents.append(dig)
        if dig.page_count == 0:
            bundle.unreadable_files.append({"file": fp.name, "reason": "pdf_no_extractable_text"})

    def _on_docx(fp: Path) -> None:
        dig = decode_docx_file(fp, work_dir)
        bundle.documents.append(dig)

    def _on_json_extra(fp: Path) -> None:
        if fp.resolve() == case_path.resolve():
            return
        try:
            obj = json.loads(fp.read_text(encoding="utf-8-sig"))
            tlist = _extract_inline_json_tables(obj, fp.name)
            if tlist:
                bundle.tables.extend(tlist)
            else:
                bundle.documents.append(decode_text_doc_file(fp, work_dir))
        except (OSError, ValueError):
            bundle.unreadable_files.append({"file": fp.name, "reason": "json_parse_failed"})

    def _on_text_log(fp: Path) -> None:
        if fp.name.lower() == "task.md":
            return
        bundle.documents.append(decode_text_doc_file(fp, work_dir))

    for ext in (".csv", ".tsv"):
        ext_handlers[ext] = _on_delimited
    for ext in (".xlsx", ".xlsm"):
        ext_handlers[ext] = _on_xlsx
    ext_handlers[".mat"] = _on_mat
    ext_handlers[".pdf"] = _on_pdf
    ext_handlers[".docx"] = _on_docx
    ext_handlers[".json"] = _on_json_extra
    for ext in (".txt", ".log", ".md"):
        ext_handlers[ext] = _on_text_log

    for fp in all_files:
        rel_name = fp.relative_to(base_dir).as_posix()
        bundle.manifest.append(
            {
                "file": rel_name,
                "ext": fp.suffix.lower(),
                "bytes": fp.stat().st_size,
                "sha256_prefix": file_sha256_prefix(fp),
            }
        )
        handler = ext_handlers.get(fp.suffix.lower())
        if handler is not None:
            handler(fp)

    # Check if case_empty really has zero usable data files too
    if bundle.case_empty and (bundle.tables or bundle.trace_bundles or bundle.documents):
        bundle.case_empty = False

    return bundle
