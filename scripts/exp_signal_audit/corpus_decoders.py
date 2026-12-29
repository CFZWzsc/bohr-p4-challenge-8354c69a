"""Multi-modal offline experimental corpus decoders with strict stdlib fallbacks."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import logging
import math
import re
import struct
import warnings
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    try:
        import numpy as _np
    except ImportError:
        _np = None

    try:
        import pandas as _pd
    except ImportError:
        _pd = None

    try:
        import scipy.io as _scipy_io
    except ImportError:
        _scipy_io = None

    try:
        import h5py as _h5py
    except ImportError:
        _h5py = None

    try:
        import openpyxl as _openpyxl
    except ImportError:
        _openpyxl = None

    try:
        import fitz as _fitz
    except ImportError:
        _fitz = None

    try:
        import pypdf as _pypdf
    except ImportError:
        _pypdf = None

    try:
        import pdfplumber as _pdfplumber
    except ImportError:
        _pdfplumber = None


class InputState(str, Enum):
    COMPLETE = "complete"
    EMPTY_CONTRACT = "empty_input"
    MISSING_INPUT = "missing_input"
    NO_DATA_FILES = "no_data_files"


class SheetRole(str, Enum):
    PRIMARY_NUMERIC = "primary_numeric"
    METADATA_SPARSE = "metadata_sparse"
    EMPTY_SHEET = "empty_sheet"


@dataclass(slots=True)
class TraceSeries:
    trace_id: str
    source_file: str
    locator: str
    x_values: list[float]
    y_values: list[float]
    batch: str = ""
    channel: str = ""
    unit_hint: str = ""


@dataclass(slots=True)
class PairedDataset:
    dataset_id: str
    source_file: str
    locator: str
    split_labels: list[str]
    estimator_a: str
    estimator_b: str
    metric_name: str
    values_a: list[float]
    values_b: list[float]


@dataclass(slots=True)
class GroupComparisonDataset:
    dataset_id: str
    source_file: str
    locator: str
    group_a_name: str
    group_b_name: str
    metric_name: str
    values_a: list[float]
    values_b: list[float]


@dataclass(slots=True)
class SheetDigest:
    workbook_file: str
    sheet_name: str
    role: SheetRole
    total_rows: int
    nonempty_rows: int
    numeric_rows: int
    numeric_cells: int
    text_cells: int
    headers: list[str]
    header_row_index: int
    numeric_columns: dict[str, list[float]] = field(default_factory=dict)
    sample_notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AmbiguityNotice:
    category: str
    source_file: str
    locator: str
    snippet: str
    detail: str


@dataclass(slots=True)
class TextSpan:
    source_file: str
    locator: str
    text: str


@dataclass(slots=True)
class DecodedCorpus:
    input_dir: str
    input_state: InputState
    case_id: str
    case_payload: dict[str, Any]
    output_contract: dict[str, Any]
    files_scanned: list[str] = field(default_factory=list)
    primary_data_sources: list[str] = field(default_factory=list)
    metadata_only_sheets: list[str] = field(default_factory=list)
    traces: list[TraceSeries] = field(default_factory=list)
    paired_datasets: list[PairedDataset] = field(default_factory=list)
    group_datasets: list[GroupComparisonDataset] = field(default_factory=list)
    sheets: list[SheetDigest] = field(default_factory=list)
    ambiguities: list[AmbiguityNotice] = field(default_factory=list)
    text_spans: list[TextSpan] = field(default_factory=list)
    pdf_pages_written: int = 0
    warnings: list[str] = field(default_factory=list)


_NUM_CLEAN_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_CELL_COL_RE = re.compile(r"^([A-Z]+)")
_BATCH_RE = re.compile(r"(?:batch|lot|blk|b)[_\-]?([a-z0-9]+)", re.IGNORECASE)
_CHAN_RE = re.compile(r"(?:ch|chan|channel|well|sensor|lane)[_\-]?([a-z0-9]+)", re.IGNORECASE)
_SPLIT_COL_RE = re.compile(r"(?:split|fold|cv|seed|partition|iter)", re.IGNORECASE)
_X_AXIS_RE = re.compile(r"^(?:time|t|t_.*|time_.*|sec|min|hour|disp.*|strain|cycle|step|freq|wave.*|index|idx|x)$", re.IGNORECASE)
_GROUP_COL_RE = re.compile(r"^(?:group|batch|lot|arm|treatment|condition|cohort|formulation|class|category|label|status|species)$", re.IGNORECASE)
_MODEL_COL_RE = re.compile(r"^(?:model|estimator|method|algorithm|classifier|regressor|pipeline)$", re.IGNORECASE)
_ENTITY_COL_RE = re.compile(r"^(?:trace|curve|sample|specimen|cell|run|reactor|well|channel|series|id|sample_id|trace_id)$", re.IGNORECASE)
_SEQ_POINT_RE = re.compile(r"^(?:t|time|pt|p|step|s|x|cyc|cycle|d|idx|col|v)[_\-]?(\d+(?:\.\d+)?)$", re.IGNORECASE)
_ID_LIKE_NUM_COL_RE = re.compile(r"^(?:id|row|index|idx|sample_no|rep|replicate|run_no|serial|no)$", re.IGNORECASE)

_MAX_GROUP_METRICS_PER_TABLE = 6
_MAX_GROUP_COMPS_PER_TABLE = 12
_MAX_GROUP_COMPS_TOTAL = 40
_MAX_INDEXED_BODY_LINES = 500
_MAX_INDEXED_NOTE_CELLS = 1000

_AMBIGUITY_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "unit",
        re.compile(r"(?:unit\s+ambigu|uncalibrated|a\.u\.|arbitrary\s+unit|not\s+reported.*(?:unit|conversion|epsilon)|(?:mM|uM|µM|mg/mL|µg/mL|kN|MPa).*(?:vs|versus|or|whereas|inconsistent))", re.IGNORECASE),
        "Source documents contain unit mismatch, uncalibrated scale, or missing conversion factor.",
    ),
    (
        "method",
        re.compile(r"(?:not\s+specified|not\s+reported|unreported|not\s+performed|not_done|not_reported|blank\s+subtraction.*(?:unknown|missing)|assumed\s+linear|method\s+ambigu)", re.IGNORECASE),
        "Experimental protocol detail, control run, or analytical preprocessing step is omitted or ambiguous.",
    ),
    (
        "threshold",
        re.compile(r"(?:saturation|clipp(?:ed|ing)|upper\s+range\s+limit|LOD|LOQ|detection\s+limit|cutoff|threshold\s+ambigu|nominal\s+limit)", re.IGNORECASE),
        "Measurement ceiling, detection limit, or outlier cutoff boundary requires explicit retention.",
    ),
)

_MAT_STRUCT_FMT: dict[int, tuple[str, int]] = {
    1: ("b", 1),
    2: ("B", 1),
    3: ("h", 2),
    4: ("H", 2),
    5: ("i", 4),
    6: ("I", 4),
    7: ("f", 4),
    9: ("d", 8),
    12: ("q", 8),
    13: ("Q", 8),
}


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if math.isfinite(fval) else None
    text = str(val).strip().replace(",", "")
    if not text or text.lower() in {"na", "nan", "n/a", "null", "none", "-", "--"}:
        return None
    if _NUM_CLEAN_RE.match(text):
        fval = float(text)
        return fval if math.isfinite(fval) else None
    return None


def _extract_batch_channel(label: str) -> tuple[str, str]:
    b_match = _BATCH_RE.search(label)
    c_match = _CHAN_RE.search(label)
    return (b_match.group(0) if b_match else "", c_match.group(0) if c_match else "")


def _excel_col_index(cell_ref: str) -> int:
    m = _CELL_COL_RE.match(cell_ref.upper())
    if not m:
        return 0
    idx = 0
    for ch in m.group(1):
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(idx - 1, 0)


class _MatV5BinaryParser:
    """Pure-Python MATLAB Level-5 binary matrix parser supporting compressed and uncompressed arrays."""

    def parse_file(self, path: Path) -> dict[str, list[list[float]]]:
        raw = path.read_bytes()
        if len(raw) < 128:
            return {}
        if raw[:8] == b"\x89HDF\r\n\x1a\n":
            return {}
        endian_sig = raw[126:128]
        endian = "<" if endian_sig == b"IM" else (">" if endian_sig == b"MI" else "<")
        return self._scan_elements(raw[128:], endian)

    def _read_element(self, buf: bytes, offset: int, endian: str) -> tuple[int, bytes, int]:
        if offset + 8 > len(buf):
            return 0, b"", len(buf)
        w0, w1 = struct.unpack_from(f"{endian}II", buf, offset)
        small_bytes = (w0 >> 16) & 0xFFFF
        if small_bytes:
            dtype = w0 & 0xFFFF
            payload = buf[offset + 4 : offset + 4 + small_bytes]
            return dtype, payload, offset + 8
        dtype = w0
        nbytes = w1
        start = offset + 8
        end = min(start + nbytes, len(buf))
        padded = (nbytes + 7) & ~7
        return dtype, buf[start:end], start + padded

    def _scan_elements(self, buf: bytes, endian: str) -> dict[str, list[list[float]]]:
        arrays: dict[str, list[list[float]]] = {}
        pos = 0
        while pos + 8 <= len(buf):
            dtype, payload, next_pos = self._read_element(buf, pos, endian)
            if next_pos <= pos:
                break
            pos = next_pos
            match dtype:
                case 15:  # miCOMPRESSED
                    try:
                        inflated = zlib.decompress(payload)
                        arrays.update(self._scan_elements(inflated, endian))
                    except zlib.error:
                        continue
                case 14:  # miMATRIX
                    parsed = self._decode_matrix(payload, endian)
                    if parsed is not None:
                        name, mat = parsed
                        arrays[name] = mat
                case _:
                    continue
        return arrays

    def _decode_matrix(self, payload: bytes, endian: str) -> tuple[str, list[list[float]]] | None:
        pos = 0
        # Subelement 1: Array Flags
        f_type, f_bytes, pos = self._read_element(payload, pos, endian)
        if f_type not in (5, 6) or len(f_bytes) < 8:
            return None
        flags_lo = struct.unpack_from(f"{endian}I", f_bytes, 0)[0]
        mx_class = flags_lo & 0xFF
        if mx_class not in (6, 7, 8, 9, 10, 11, 12, 13, 14, 15):
            return None
        # Subelement 2: Dimensions
        d_type, d_bytes, pos = self._read_element(payload, pos, endian)
        if d_type != 5 or len(d_bytes) < 8:
            return None
        dims = list(struct.unpack_from(f"{endian}{len(d_bytes) // 4}i", d_bytes, 0))
        # Subelement 3: Name
        _, n_bytes, pos = self._read_element(payload, pos, endian)
        name = n_bytes.decode("ascii", errors="ignore").strip("\x00").strip() or "mat_array"
        # Subelement 4: Real Data
        r_type, r_bytes, _ = self._read_element(payload, pos, endian)
        spec = _MAT_STRUCT_FMT.get(r_type)
        if spec is None:
            return None
        fmt_ch, elem_sz = spec
        count = len(r_bytes) // elem_sz
        if count <= 0:
            return None
        flat = [float(v) for v in struct.unpack_from(f"{endian}{count}{fmt_ch}", r_bytes, 0)]
        rows = max(dims[0], 1)
        cols = max(dims[1], 1) if len(dims) > 1 else 1
        if rows * cols > len(flat):
            return name, [flat]
        # MATLAB stores matrices in column-major (Fortran) order
        matrix = [
            [flat[r + c * rows] for c in range(cols)]
            for r in range(rows)
        ]
        return name, matrix


class _XlsxXmlReader:
    """Pure-Python OpenXML (.xlsx) workbook reader with automatic primary vs sparse-metadata sheet classification."""

    _NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    _NS_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

    def read_workbook(self, path: Path) -> list[tuple[str, list[list[Any]]]]:
        if _openpyxl is not None:
            try:
                wb = _openpyxl.load_workbook(path, data_only=True, read_only=True)
                result: list[tuple[str, list[list[Any]]]] = []
                for sname in wb.sheetnames:
                    ws = wb[sname]
                    rows = [list(r) for r in ws.iter_rows(values_only=True)]
                    result.append((sname, rows))
                wb.close()
                return result
            except Exception:
                pass
        return self._read_via_zip_xml(path)

    def _read_via_zip_xml(self, path: Path) -> list[tuple[str, list[list[Any]]]]:
        sheets_out: list[tuple[str, list[list[Any]]]] = []
        try:
            zf = zipfile.ZipFile(path, "r")
        except (zipfile.BadZipFile, OSError):
            return sheets_out

        with zf:
            shared = self._load_shared_strings(zf)
            targets = self._resolve_sheet_targets(zf)
            for sname, target in targets:
                if target not in zf.namelist():
                    continue
                rows = self._parse_sheet_xml(zf.read(target), shared)
                sheets_out.append((sname, rows))
        return sheets_out

    def _load_shared_strings(self, zf: zipfile.ZipFile) -> list[str]:
        if "xl/sharedStrings.xml" not in zf.namelist():
            return []
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
        strings: list[str] = []
        for si in root.findall(f"{self._NS_MAIN}si"):
            parts = [t.text or "" for t in si.iter(f"{self._NS_MAIN}t")]
            strings.append("".join(parts))
        return strings

    def _resolve_sheet_targets(self, zf: zipfile.ZipFile) -> list[tuple[str, str]]:
        rel_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in zf.namelist():
            rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rel_root:
                rid = rel.attrib.get("Id", "")
                tgt = rel.attrib.get("Target", "").lstrip("/")
                if rid and tgt:
                    rel_map[rid] = tgt if tgt.startswith("xl/") else f"xl/{tgt}"
        out: list[tuple[str, str]] = []
        if "xl/workbook.xml" in zf.namelist():
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            for sh in wb_root.iter(f"{self._NS_MAIN}sheet"):
                name = sh.attrib.get("name", "Sheet")
                rid = sh.attrib.get(f"{self._NS_REL}id", "")
                if rid in rel_map:
                    out.append((name, rel_map[rid]))
        if not out:
            for nm in sorted(zf.namelist()):
                if nm.startswith("xl/worksheets/sheet") and nm.endswith(".xml"):
                    out.append((Path(nm).stem, nm))
        return out

    def _parse_sheet_xml(self, xml_bytes: bytes, shared: list[str]) -> list[list[Any]]:
        root = ET.fromstring(xml_bytes)
        rows: list[list[Any]] = []
        for row_el in root.iter(f"{self._NS_MAIN}row"):
            cells: dict[int, Any] = {}
            max_col = -1
            for c_el in row_el.findall(f"{self._NS_MAIN}c"):
                col_idx = _excel_col_index(c_el.attrib.get("r", "A1"))
                ctype = c_el.attrib.get("t", "")
                val: Any = None
                if ctype == "inlineStr":
                    val = "".join(t.text or "" for t in c_el.iter(f"{self._NS_MAIN}t"))
                else:
                    v_el = c_el.find(f"{self._NS_MAIN}v")
                    if v_el is not None and v_el.text is not None:
                        raw_v = v_el.text
                        if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared):
                            val = shared[int(raw_v)]
                        elif ctype in ("str", "e"):
                            val = raw_v
                        elif ctype == "b":
                            val = raw_v == "1"
                        else:
                            num = _to_float(raw_v)
                            val = num if num is not None else raw_v
                cells[col_idx] = val
                max_col = max(max_col, col_idx)
            if max_col >= 0:
                rows.append([cells.get(i) for i in range(max_col + 1)])
        return rows


class MultiModalDecoder:
    """Dispatches decoding across .mat, .xlsx, .csv/.tsv, .pdf, .json, and .md/.txt files."""

    _SKIP_NAMES = {"case.json", ".ds_store", "thumbs.db", "desktop.ini"}

    def __init__(self) -> None:
        self._mat_parser = _MatV5BinaryParser()
        self._xlsx_reader = _XlsxXmlReader()

    def decode_directory(self, input_dir: Path, work_dir: Path | None = None) -> DecodedCorpus:
        if not input_dir.exists() or not input_dir.is_dir():
            return DecodedCorpus(
                input_dir=str(input_dir),
                input_state=InputState.MISSING_INPUT,
                case_id="missing_case",
                case_payload={},
                output_contract={},
                warnings=[f"Input directory does not exist: {input_dir.name}"],
            )

        case_path = input_dir / "case.json"
        case_payload: dict[str, Any] = {}
        if case_path.is_file():
            try:
                loaded = json.loads(case_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict):
                    case_payload = loaded
            except json.JSONDecodeError as exc:
                case_payload = {}
                parse_err = f"Invalid case.json syntax: {exc.msg}"
            else:
                parse_err = ""
        else:
            parse_err = ""

        files = sorted(
            p for p in input_dir.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )
        non_case_files = [p for p in files if p.name.lower() not in self._SKIP_NAMES]

        if not case_payload and not non_case_files:
            return DecodedCorpus(
                input_dir=str(input_dir),
                input_state=InputState.EMPTY_CONTRACT,
                case_id="empty_case",
                case_payload={},
                output_contract={},
                files_scanned=[p.relative_to(input_dir).as_posix() for p in files],
                warnings=[w for w in [parse_err, "Empty case.json and no experimental material files."] if w],
            )

        case_id = str(case_payload.get("case_id") or input_dir.name or "unnamed_case")
        output_contract = case_payload.get("output_contract")
        if not isinstance(output_contract, dict):
            output_contract = {}

        corpus = DecodedCorpus(
            input_dir=str(input_dir),
            input_state=InputState.COMPLETE,
            case_id=case_id,
            case_payload=case_payload,
            output_contract=output_contract,
            files_scanned=[p.relative_to(input_dir).as_posix() for p in files],
        )
        if parse_err:
            corpus.warnings.append(parse_err)

        if case_path.is_file():
            case_txt = case_path.read_text(encoding="utf-8", errors="replace")
            self._index_text_document("case.json", "case.json", case_txt, corpus)

        pdf_sections: list[str] = []
        for fpath in non_case_files:
            rel = fpath.relative_to(input_dir).as_posix()
            suffix = fpath.suffix.lower()
            match suffix:
                case ".mat":
                    self._decode_mat(fpath, rel, corpus)
                case ".xlsx" | ".xlsm":
                    self._decode_xlsx(fpath, rel, corpus)
                case ".csv" | ".tsv":
                    self._decode_delimited(fpath, rel, corpus)
                case ".pdf":
                    pages = self._decode_pdf(fpath, rel, corpus)
                    if pages:
                        pdf_sections.extend(pages)
                case ".json":
                    self._decode_json_material(fpath, rel, corpus)
                case ".md" | ".txt" | ".yaml" | ".yml" | ".rst":
                    text = fpath.read_text(encoding="utf-8", errors="replace")
                    self._index_text_document(rel, rel, text, corpus)
                case _:
                    corpus.warnings.append(f"Skipped unsupported extension: {rel}")

        if work_dir is not None and pdf_sections:
            work_dir.mkdir(parents=True, exist_ok=True)
            papers_md = work_dir / "source_papers_text.md"
            papers_md.write_text("# Source Paper Extracted Text\n\n" + "\n\n".join(pdf_sections) + "\n", encoding="utf-8")
            corpus.pdf_pages_written = len(pdf_sections)

        has_primary = bool(corpus.primary_data_sources or corpus.traces or corpus.paired_datasets or corpus.group_datasets)
        if not has_primary and not case_payload:
            corpus.input_state = InputState.EMPTY_CONTRACT
        elif not has_primary and not non_case_files:
            corpus.input_state = InputState.NO_DATA_FILES
        else:
            corpus.input_state = InputState.COMPLETE
        return corpus

    def _decode_mat(self, path: Path, rel: str, corpus: DecodedCorpus) -> None:
        matrices: dict[str, list[list[float]]] = {}
        raw_head = path.read_bytes()[:16] if path.is_file() else b""
        if raw_head.startswith(b"\x89HDF\r\n\x1a\n") and _h5py is not None:
            try:
                with _h5py.File(path, "r") as hf:
                    def _visit(name: str, obj: Any) -> None:
                        if hasattr(obj, "shape") and len(obj.shape) in (1, 2) and obj.size >= 4:
                            try:
                                arr = obj[()]
                                mat = self._coerce_numeric_2d(arr)
                                if mat:
                                    matrices[name.lstrip("/")] = mat
                            except Exception:
                                pass
                    hf.visititems(_visit)
            except Exception as exc:
                corpus.warnings.append(f"HDF5 decode fallback warning ({rel}): {exc}")

        if not matrices and _scipy_io is not None:
            try:
                loaded = _scipy_io.loadmat(str(path), squeeze_me=False, simplify_cells=False)
                for key, val in loaded.items():
                    if key.startswith("__"):
                        continue
                    mat = self._coerce_numeric_2d(val)
                    if mat:
                        matrices[key] = mat
            except Exception:
                matrices = {}

        if not matrices:
            matrices = self._mat_parser.parse_file(path)

        if not matrices:
            corpus.warnings.append(f"No numeric matrices decoded from {rel}")
            return

        corpus.primary_data_sources.append(rel)
        # Identify optional 1D axis vector matching a matrix dimension
        axis_vectors: dict[int, list[float]] = {}
        for k, mat in matrices.items():
            if len(mat) == 1 and len(mat[0]) >= 4:
                axis_vectors[len(mat[0])] = mat[0]
            elif len(mat) >= 4 and len(mat[0]) == 1:
                axis_vectors[len(mat)] = [r[0] for r in mat]

        for name, mat in matrices.items():
            nrows = len(mat)
            ncols = len(mat[0]) if mat else 0
            if nrows < 2 and ncols < 4:
                continue
            if (nrows == 1 or ncols == 1) and len(matrices) > 1:
                continue
            # Determine orientation: traces as rows vs columns
            if ncols in axis_vectors and nrows not in axis_vectors:
                rows_as_traces = True
            elif nrows in axis_vectors and ncols not in axis_vectors:
                rows_as_traces = False
            else:
                rows_as_traces = nrows >= 2 and ncols >= 4 and (nrows >= ncols or ncols >= 8)

            if rows_as_traces:
                x_vals = axis_vectors.get(ncols, [float(i) for i in range(ncols)])
                for r_idx, row in enumerate(mat):
                    tid = f"{name}_T{r_idx + 1:03d}"
                    b, c = _extract_batch_channel(tid)
                    corpus.traces.append(
                        TraceSeries(
                            trace_id=tid,
                            source_file=rel,
                            locator=f"{rel}::{name}[row={r_idx + 1}]",
                            x_values=list(x_vals[: len(row)]),
                            y_values=[float(v) for v in row],
                            batch=b or name,
                            channel=c or f"row_{r_idx + 1}",
                        )
                    )
            else:
                x_vals = axis_vectors.get(nrows, [float(i) for i in range(nrows)])
                for c_idx in range(ncols):
                    col_vals = [float(mat[r][c_idx]) for r in range(nrows)]
                    tid = f"{name}_C{c_idx + 1:03d}"
                    corpus.traces.append(
                        TraceSeries(
                            trace_id=tid,
                            source_file=rel,
                            locator=f"{rel}::{name}[col={c_idx + 1}]",
                            x_values=list(x_vals[: len(col_vals)]),
                            y_values=col_vals,
                            batch=name,
                            channel=f"col_{c_idx + 1}",
                        )
                    )
        corpus.text_spans.append(
            TextSpan(
                source_file=rel,
                locator=f"{rel}::matrices",
                text=f"Decoded MAT arrays: {', '.join(f'{k}({len(v)}x{len(v[0])})' for k, v in matrices.items())}",
            )
        )

    def _coerce_numeric_2d(self, obj: Any) -> list[list[float]]:
        if _np is not None and isinstance(obj, _np.ndarray):
            if obj.dtype.kind not in ("i", "u", "f") or obj.size < 4:
                return []
            arr = _np.atleast_2d(obj)
            if arr.ndim != 2:
                return []
            return [[float(v) if math.isfinite(float(v)) else 0.0 for v in row] for row in arr.tolist()]
        if isinstance(obj, list) and obj:
            if isinstance(obj[0], list):
                out = [[_to_float(v) for v in r] for r in obj]
                if all(all(x is not None for x in r) for r in out if r):
                    return [[float(x) for x in r] for r in out if r]
            else:
                nums = [_to_float(v) for v in obj]
                if all(x is not None for x in nums) and len(nums) >= 4:
                    return [[float(x) for x in nums]]
        return []

    def _decode_xlsx(self, path: Path, rel: str, corpus: DecodedCorpus) -> None:
        raw_sheets = self._xlsx_reader.read_workbook(path)
        if not raw_sheets:
            corpus.warnings.append(f"Unable to read worksheets from {rel}")
            return

        primary_found = False
        for sname, rows in raw_sheets:
            nonempty_rows = [r for r in rows if any(c is not None and str(c).strip() != "" for c in r)]
            num_rows = 0
            num_cells = 0
            txt_cells = 0
            for r in nonempty_rows:
                row_nums = sum(1 for c in r if _to_float(c) is not None)
                row_txts = sum(1 for c in r if c is not None and str(c).strip() != "" and _to_float(c) is None)
                num_cells += row_nums
                txt_cells += row_txts
                if row_nums >= 2:
                    num_rows += 1

            if not nonempty_rows:
                role = SheetRole.EMPTY_SHEET
            elif num_rows >= 3 and num_cells >= 6:
                role = SheetRole.PRIMARY_NUMERIC
                primary_found = True
            else:
                role = SheetRole.METADATA_SPARSE

            header_idx, headers, data_rows = self._detect_table_header(nonempty_rows)
            numeric_cols: dict[str, list[float]] = {}
            notes: list[str] = []

            if role == SheetRole.PRIMARY_NUMERIC and data_rows:
                numeric_cols = self._extract_numeric_columns(headers, data_rows)
                self._index_tabular_body_text(
                    source_file=rel,
                    locator_prefix=f"{rel}::{sname}",
                    headers=headers,
                    data_rows=data_rows,
                    raw_lines=None,
                    corpus=corpus,
                )
                self._extract_tabular_structures(
                    source_file=rel,
                    locator_prefix=f"{rel}::{sname}",
                    headers=headers,
                    data_rows=data_rows,
                    corpus=corpus,
                )
            else:
                if role == SheetRole.METADATA_SPARSE:
                    corpus.metadata_only_sheets.append(f"{rel}::{sname}")
                for r_idx, r in enumerate(nonempty_rows[:40]):
                    line = " | ".join(str(c).strip() for c in r if c is not None and str(c).strip() != "")
                    if line:
                        notes.append(line)
                        self._index_text_document(rel, f"{rel}::{sname}[row={r_idx + 1}]", line, corpus)

            # Index headers for unit/method ambiguity checks too
            header_line = " | ".join(h for h in headers if h)
            if header_line:
                self._index_text_document(rel, f"{rel}::{sname}[header]", header_line, corpus)

            corpus.sheets.append(
                SheetDigest(
                    workbook_file=rel,
                    sheet_name=sname,
                    role=role,
                    total_rows=len(rows),
                    nonempty_rows=len(nonempty_rows),
                    numeric_rows=num_rows,
                    numeric_cells=num_cells,
                    text_cells=txt_cells,
                    headers=headers,
                    header_row_index=header_idx,
                    numeric_columns=numeric_cols,
                    sample_notes=notes[:8],
                )
            )

        if primary_found:
            corpus.primary_data_sources.append(rel)

    def _decode_delimited(self, path: Path, rel: str, corpus: DecodedCorpus) -> None:
        raw_bytes = path.read_bytes()
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1", errors="replace")

        lines = [ln for ln in text.splitlines() if ln.strip()]
        if not lines:
            return

        delim = "\t" if (path.suffix.lower() == ".tsv" or lines[0].count("\t") > lines[0].count(",")) else ","
        if delim == "," and lines[0].count(";") > lines[0].count(","):
            delim = ";"
        rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
        if not rows:
            return

        # Detect headerless numeric table
        first_row_nums = sum(1 for c in rows[0] if _to_float(c) is not None)
        if first_row_nums >= max(2, int(0.8 * len(rows[0]))):
            headers = [f"col_{i}" for i in range(len(rows[0]))]
            data_rows = rows
        else:
            _, headers, data_rows = self._detect_table_header(rows)

        if not data_rows:
            return
        corpus.primary_data_sources.append(rel)
        self._index_text_document(rel, f"{rel}::header", " | ".join(headers), corpus)
        self._index_tabular_body_text(
            source_file=rel,
            locator_prefix=rel,
            headers=headers,
            data_rows=data_rows,
            raw_lines=lines,
            corpus=corpus,
        )
        self._extract_tabular_structures(rel, rel, headers, data_rows, corpus)

    def _detect_table_header(self, rows: list[list[Any]]) -> tuple[int, list[str], list[list[Any]]]:
        if not rows:
            return 0, [], []
        best_idx = 0
        best_score = -1.0
        probe_limit = min(len(rows), 8)
        for idx in range(probe_limit):
            row = rows[idx]
            non_empty = [str(c).strip() for c in row if c is not None and str(c).strip() != ""]
            if len(non_empty) < 2:
                continue
            txt_cnt = sum(1 for c in non_empty if _to_float(c) is None)
            num_cnt = len(non_empty) - txt_cnt
            next_num_cnt = (
                sum(1 for c in rows[idx + 1] if _to_float(c) is not None)
                if idx + 1 < len(rows)
                else 0
            )
            score = txt_cnt * 2.0 - num_cnt * 1.5 + next_num_cnt * 1.2
            if score > best_score:
                best_score = score
                best_idx = idx
        width = max(len(r) for r in rows[best_idx : best_idx + 20])
        raw_hdr = rows[best_idx]
        headers = [
            (str(raw_hdr[i]).strip() if i < len(raw_hdr) and raw_hdr[i] is not None and str(raw_hdr[i]).strip() else f"col_{i}")
            for i in range(width)
        ]
        # Disambiguate duplicate headers
        seen: dict[str, int] = defaultdict(int)
        dedup: list[str] = []
        for h in headers:
            seen[h] += 1
            dedup.append(h if seen[h] == 1 else f"{h}_{seen[h]}")
        return best_idx, dedup, rows[best_idx + 1 :]

    def _extract_numeric_columns(self, headers: list[str], data_rows: list[list[Any]]) -> dict[str, list[float]]:
        cols: dict[str, list[float]] = {}
        for idx, h in enumerate(headers):
            vals = [
                fv
                for r in data_rows
                if idx < len(r) and (fv := _to_float(r[idx])) is not None
            ]
            if len(vals) >= 3:
                cols[h] = vals
        return cols

    def _extract_tabular_structures(
        self,
        source_file: str,
        locator_prefix: str,
        headers: list[str],
        data_rows: list[list[Any]],
        corpus: DecodedCorpus,
    ) -> None:
        num_cols = self._extract_numeric_columns(headers, data_rows)
        if not num_cols:
            return

        # 1. Check paired split benchmark (wide or long)
        split_idx = next((i for i, h in enumerate(headers) if _SPLIT_COL_RE.search(h)), None)
        model_idx = next((i for i, h in enumerate(headers) if _MODEL_COL_RE.search(h)), None)
        if split_idx is not None and model_idx is not None:
            self._extract_long_paired(source_file, locator_prefix, headers, data_rows, split_idx, model_idx, corpus)
            return
        if split_idx is not None and len(num_cols) >= 2:
            self._extract_wide_paired(source_file, locator_prefix, headers, data_rows, split_idx, num_cols, corpus)
            return

        # 2. Check column-wise wide time-series / curve traces (monotonic x-axis col + >=2 signal cols)
        x_idx = next((i for i, h in enumerate(headers) if _X_AXIS_RE.match(h) and h in num_cols), None)
        if x_idx is not None and len(num_cols) >= 3:
            x_name = headers[x_idx]
            x_series = num_cols[x_name]
            is_mono = all(x_series[i + 1] >= x_series[i] for i in range(len(x_series) - 1)) or all(
                x_series[i + 1] <= x_series[i] for i in range(len(x_series) - 1)
            )
            if is_mono and len(x_series) >= 4:
                for col_i, h in enumerate(headers):
                    if col_i == x_idx or h not in num_cols:
                        continue
                    pairs = [
                        (xv, yv)
                        for r in data_rows
                        if x_idx < len(r) and col_i < len(r)
                        and (xv := _to_float(r[x_idx])) is not None
                        and (yv := _to_float(r[col_i])) is not None
                    ]
                    if len(pairs) >= 4:
                        b, c = _extract_batch_channel(h)
                        corpus.traces.append(
                            TraceSeries(
                                trace_id=h,
                                source_file=source_file,
                                locator=f"{locator_prefix}[col={h}]",
                                x_values=[p[0] for p in pairs],
                                y_values=[p[1] for p in pairs],
                                batch=b,
                                channel=c,
                            )
                        )
                return

        # 2b. Check row-wise wide trace table (e.g., sample_id,batch,channel,t_0,t_1,...,t_79)
        entity_idx = next((i for i, h in enumerate(headers) if _ENTITY_COL_RE.match(h)), None)
        seq_cols = [i for i, h in enumerate(headers) if h in num_cols and _SEQ_POINT_RE.match(h)]
        non_id_num_cols = [i for i, h in enumerate(headers) if h in num_cols and not _ID_LIKE_NUM_COL_RE.match(h)]
        row_trace_cols: list[int] = []
        if len(seq_cols) >= 6:
            row_trace_cols = seq_cols
        elif entity_idx is not None and len(non_id_num_cols) >= 6 and x_idx is None:
            row_trace_cols = non_id_num_cols

        if row_trace_cols and len(data_rows) >= 3:
            batch_col = next((i for i, h in enumerate(headers) if i not in row_trace_cols and _BATCH_RE.search(h)), None)
            chan_col = next((i for i, h in enumerate(headers) if i not in row_trace_cols and _CHAN_RE.search(h)), None)
            parsed_x: list[float] = []
            for ci in row_trace_cols:
                m_seq = _SEQ_POINT_RE.match(headers[ci])
                parsed_x.append(float(m_seq.group(1)) if m_seq else float(len(parsed_x)))
            use_parsed_x = len(parsed_x) == len(row_trace_cols) and all(
                parsed_x[k + 1] > parsed_x[k] for k in range(len(parsed_x) - 1)
            )
            base_x = parsed_x if use_parsed_x else [float(k) for k in range(len(row_trace_cols))]

            extracted_rows = 0
            for r_no, r in enumerate(data_rows):
                xs_row: list[float] = []
                ys_row: list[float] = []
                for x_val, ci in zip(base_x, row_trace_cols):
                    if ci < len(r) and (yv := _to_float(r[ci])) is not None:
                        xs_row.append(x_val)
                        ys_row.append(yv)
                if len(ys_row) < 4:
                    continue
                tid = (
                    str(r[entity_idx]).strip()
                    if (entity_idx is not None and entity_idx < len(r) and str(r[entity_idx]).strip())
                    else f"{Path(source_file).stem}_R{r_no + 1:03d}"
                )
                b_val = (
                    str(r[batch_col]).strip()
                    if (batch_col is not None and batch_col < len(r) and str(r[batch_col]).strip())
                    else _extract_batch_channel(tid)[0]
                )
                c_val = (
                    str(r[chan_col]).strip()
                    if (chan_col is not None and chan_col < len(r) and str(r[chan_col]).strip())
                    else _extract_batch_channel(tid)[1]
                )
                corpus.traces.append(
                    TraceSeries(
                        trace_id=tid,
                        source_file=source_file,
                        locator=f"{locator_prefix}[row={r_no + 2},id={tid}]",
                        x_values=xs_row,
                        y_values=ys_row,
                        batch=b_val,
                        channel=c_val,
                    )
                )
                extracted_rows += 1
            if extracted_rows >= 3:
                return

        # 3. Check long-format traces (entity_id + x + y)
        if entity_idx is not None and x_idx is not None:
            y_candidates = [i for i, h in enumerate(headers) if i not in (entity_idx, x_idx) and h in num_cols]
            if y_candidates:
                y_idx = y_candidates[0]
                grouped: dict[str, list[tuple[float, float]]] = defaultdict(list)
                for r in data_rows:
                    if max(entity_idx, x_idx, y_idx) < len(r):
                        eid = str(r[entity_idx]).strip()
                        xv = _to_float(r[x_idx])
                        yv = _to_float(r[y_idx])
                        if eid and xv is not None and yv is not None:
                            grouped[eid].append((xv, yv))
                for eid, pts in grouped.items():
                    if len(pts) >= 4:
                        pts.sort(key=lambda item: item[0])
                        b, c = _extract_batch_channel(eid)
                        corpus.traces.append(
                            TraceSeries(
                                trace_id=eid,
                                source_file=source_file,
                                locator=f"{locator_prefix}[entity={eid},col={headers[y_idx]}]",
                                x_values=[p[0] for p in pts],
                                y_values=[p[1] for p in pts],
                                batch=b,
                                channel=c,
                            )
                        )
                if grouped:
                    return

        # 4. Check two-group or multi-group comparisons for SAMPL statistics (capped fan-out)
        grp_idx = next((i for i, h in enumerate(headers) if _GROUP_COL_RE.match(h) and h not in num_cols), None)
        if grp_idx is not None and len(corpus.group_datasets) < _MAX_GROUP_COMPS_TOTAL:
            metric_candidates = [
                (col_i, h)
                for col_i, h in enumerate(headers)
                if col_i != grp_idx and h in num_cols and not _ID_LIKE_NUM_COL_RE.match(h)
            ][:_MAX_GROUP_METRICS_PER_TABLE]
            added_this_table = 0
            for col_i, h in metric_candidates:
                if added_this_table >= _MAX_GROUP_COMPS_PER_TABLE or len(corpus.group_datasets) >= _MAX_GROUP_COMPS_TOTAL:
                    break
                buckets: dict[str, list[float]] = defaultdict(list)
                for r in data_rows:
                    if max(grp_idx, col_i) < len(r):
                        gval = str(r[grp_idx]).strip()
                        fval = _to_float(r[col_i])
                        if gval and fval is not None:
                            buckets[gval].append(fval)
                valid_groups = [(g, vals) for g, vals in sorted(buckets.items()) if len(vals) >= 3]
                if 2 <= len(valid_groups) <= 5:
                    base_g, base_vals = valid_groups[0]
                    for other_g, other_vals in valid_groups[1:]:
                        if added_this_table >= _MAX_GROUP_COMPS_PER_TABLE or len(corpus.group_datasets) >= _MAX_GROUP_COMPS_TOTAL:
                            break
                        corpus.group_datasets.append(
                            GroupComparisonDataset(
                                dataset_id=f"{locator_prefix}:{h}:{base_g}_vs_{other_g}",
                                source_file=source_file,
                                locator=f"{locator_prefix}[group={headers[grp_idx]},metric={h}]",
                                group_a_name=base_g,
                                group_b_name=other_g,
                                metric_name=h,
                                values_a=base_vals,
                                values_b=other_vals,
                            )
                        )
                        added_this_table += 1

    def _extract_wide_paired(
        self,
        source_file: str,
        locator_prefix: str,
        headers: list[str],
        data_rows: list[list[Any]],
        split_idx: int,
        num_cols: dict[str, list[float]],
        corpus: DecodedCorpus,
    ) -> None:
        metric_cols = [i for i, h in enumerate(headers) if i != split_idx and h in num_cols]
        if len(metric_cols) < 2:
            return
        # Group columns sharing a metric suffix like _RMSE / _R2 / _acc / _f1 / _score
        suffix_buckets: dict[str, list[int]] = defaultdict(list)
        for ci in metric_cols:
            h = headers[ci]
            parts = h.rsplit("_", 1)
            suffix = parts[1].lower() if len(parts) == 2 else "metric"
            suffix_buckets[suffix].append(ci)

        pairs_to_compare: list[tuple[int, int, str]] = []
        for sfx, c_indices in suffix_buckets.items():
            if len(c_indices) >= 2:
                pairs_to_compare.append((c_indices[0], c_indices[1], sfx))
        if not pairs_to_compare:
            pairs_to_compare.append((metric_cols[0], metric_cols[1], "primary_metric"))

        for idx_a, idx_b, metric_lbl in pairs_to_compare:
            labels: list[str] = []
            va: list[float] = []
            vb: list[float] = []
            for r_no, r in enumerate(data_rows):
                if max(split_idx, idx_a, idx_b) < len(r):
                    fa = _to_float(r[idx_a])
                    fb = _to_float(r[idx_b])
                    if fa is not None and fb is not None:
                        labels.append(str(r[split_idx]).strip() or f"split_{r_no + 1}")
                        va.append(fa)
                        vb.append(fb)
            if len(va) >= 3:
                corpus.paired_datasets.append(
                    PairedDataset(
                        dataset_id=f"{source_file}:{headers[idx_a]}_vs_{headers[idx_b]}",
                        source_file=source_file,
                        locator=f"{locator_prefix}[{headers[idx_a]} vs {headers[idx_b]}]",
                        split_labels=labels,
                        estimator_a=headers[idx_a],
                        estimator_b=headers[idx_b],
                        metric_name=metric_lbl,
                        values_a=va,
                        values_b=vb,
                    )
                )

    def _extract_long_paired(
        self,
        source_file: str,
        locator_prefix: str,
        headers: list[str],
        data_rows: list[list[Any]],
        split_idx: int,
        model_idx: int,
        corpus: DecodedCorpus,
    ) -> None:
        num_cols = self._extract_numeric_columns(headers, data_rows)
        val_cols = [i for i, h in enumerate(headers) if i not in (split_idx, model_idx) and h in num_cols]
        for vi in val_cols:
            metric_name = headers[vi]
            table: dict[str, dict[str, float]] = defaultdict(dict)
            models_seen: list[str] = []
            for r in data_rows:
                if max(split_idx, model_idx, vi) < len(r):
                    sp = str(r[split_idx]).strip()
                    md = str(r[model_idx]).strip()
                    fv = _to_float(r[vi])
                    if sp and md and fv is not None:
                        table[sp][md] = fv
                        if md not in models_seen:
                            models_seen.append(md)
            if len(models_seen) >= 2:
                m_a, m_b = models_seen[0], models_seen[1]
                labels, va, vb = [], [], []
                for sp in sorted(table.keys()):
                    if m_a in table[sp] and m_b in table[sp]:
                        labels.append(sp)
                        va.append(table[sp][m_a])
                        vb.append(table[sp][m_b])
                if len(va) >= 3:
                    corpus.paired_datasets.append(
                        PairedDataset(
                            dataset_id=f"{source_file}:{metric_name}:{m_a}_vs_{m_b}",
                            source_file=source_file,
                            locator=f"{locator_prefix}[metric={metric_name},{m_a} vs {m_b}]",
                            split_labels=labels,
                            estimator_a=m_a,
                            estimator_b=m_b,
                            metric_name=metric_name,
                            values_a=va,
                            values_b=vb,
                        )
                    )

    def _decode_pdf(self, path: Path, rel: str, corpus: DecodedCorpus) -> list[str]:
        pages: list[str] = []
        for lg_name in ("pypdf", "pypdf._reader", "pdfplumber", "pdfminer"):
            logging.getLogger(lg_name).setLevel(logging.CRITICAL)

        sink = io.StringIO()
        with warnings.catch_warnings(), contextlib.redirect_stderr(sink):
            warnings.simplefilter("ignore")
            if _fitz is not None:
                try:
                    if hasattr(_fitz, "TOOLS") and hasattr(_fitz.TOOLS, "mupdf_display_errors"):
                        _fitz.TOOLS.mupdf_display_errors(False)
                    doc = _fitz.open(str(path))
                    pages = [doc.load_page(i).get_text("text") or "" for i in range(len(doc))]
                    doc.close()
                except Exception:
                    pages = []

            if not pages and _pdfplumber is not None:
                try:
                    with _pdfplumber.open(str(path)) as pdf:
                        pages = [pg.extract_text() or "" for pg in pdf.pages]
                except Exception:
                    pages = []

            if not pages and _pypdf is not None:
                try:
                    reader = _pypdf.PdfReader(str(path), strict=False)
                    pages = [pg.extract_text() or "" for pg in reader.pages]
                except Exception:
                    pages = []

        if not pages:
            pages = self._extract_pdf_text_stdlib(path)

        md_blocks: list[str] = []
        for idx, txt in enumerate(pages, start=1):
            cleaned = re.sub(r"[ \t]+", " ", txt).strip()
            if not cleaned:
                continue
            loc = f"{rel}::page_{idx}"
            md_blocks.append(f"## {rel} | Page {idx}\n\n{cleaned}")
            self._index_text_document(rel, loc, cleaned, corpus)
        return md_blocks

    def _extract_pdf_text_stdlib(self, path: Path) -> list[str]:
        raw = path.read_bytes()
        chunks: list[str] = []
        for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
            blob = m.group(1)
            try:
                blob = zlib.decompress(blob)
            except zlib.error:
                pass
            decoded = blob.decode("latin-1", errors="ignore")
            literals = re.findall(r"\(([^()\\]{3,})\)\s*Tj", decoded)
            if literals:
                chunks.append(" ".join(literals))
        return ["\n".join(chunks)] if chunks else []

    def _decode_json_material(self, path: Path, rel: str, corpus: DecodedCorpus) -> None:
        raw_txt = path.read_text(encoding="utf-8", errors="replace")
        self._index_text_document(rel, rel, raw_txt, corpus)
        try:
            obj = json.loads(raw_txt)
        except json.JSONDecodeError:
            return
        if isinstance(obj, list) and len(obj) >= 3 and isinstance(obj[0], dict):
            headers = list(obj[0].keys())
            rows = [[row.get(h) for h in headers] for row in obj]
            corpus.primary_data_sources.append(rel)
            self._extract_tabular_structures(rel, rel, headers, rows, corpus)

    def _index_tabular_body_text(
        self,
        source_file: str,
        locator_prefix: str,
        headers: list[str],
        data_rows: list[list[Any]],
        raw_lines: list[str] | None,
        corpus: DecodedCorpus,
    ) -> None:
        """Index verbatim delimited/XLSX body rows and non-numeric note cells for quote verification."""
        if raw_lines:
            bounded_raw = raw_lines[:_MAX_INDEXED_BODY_LINES]
            chunk_sz = 50
            for start in range(0, len(bounded_raw), chunk_sz):
                chunk = "\n".join(bounded_raw[start : start + chunk_sz])
                corpus.text_spans.append(
                    TextSpan(
                        source_file=source_file,
                        locator=f"{locator_prefix}:L{start + 1}-L{start + len(bounded_raw[start : start + chunk_sz])}",
                        text=chunk,
                    )
                )
        else:
            row_lines: list[str] = []
            for r in data_rows[:_MAX_INDEXED_BODY_LINES]:
                cells = [str(c).strip() for c in r if c is not None and str(c).strip() != ""]
                if cells:
                    row_lines.append(",".join(cells))
            if row_lines:
                corpus.text_spans.append(
                    TextSpan(
                        source_file=source_file,
                        locator=f"{locator_prefix}::rows_1_{len(row_lines)}",
                        text="\n".join(row_lines),
                    )
                )

        # Also capture distinct non-numeric text/note cells (even beyond line 500) and scan notes for ambiguities
        seen_notes: set[str] = set()
        note_count = 0
        for r_idx, row in enumerate(data_rows, start=2):
            if note_count >= _MAX_INDEXED_NOTE_CELLS:
                break
            for c_idx, cell in enumerate(row):
                if cell is None:
                    continue
                s = str(cell).strip()
                if len(s) < 6 or _to_float(s) is not None or s in seen_notes:
                    continue
                seen_notes.add(s)
                note_count += 1
                col_lbl = headers[c_idx] if c_idx < len(headers) else f"col_{c_idx}"
                loc = f"{locator_prefix}[row={r_idx},col={col_lbl}]"
                corpus.text_spans.append(TextSpan(source_file=source_file, locator=loc, text=s))
                if len(corpus.ambiguities) < 40:
                    for cat, pattern, detail in _AMBIGUITY_RULES:
                        if pattern.search(s):
                            corpus.ambiguities.append(
                                AmbiguityNotice(
                                    category=cat,
                                    source_file=source_file,
                                    locator=loc,
                                    snippet=s[:220],
                                    detail=detail,
                                )
                            )
                            break

    def _index_text_document(self, source_file: str, locator: str, text: str, corpus: DecodedCorpus) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        corpus.text_spans.append(TextSpan(source_file=source_file, locator=locator, text=cleaned))
        for line_no, ln in enumerate(cleaned.splitlines(), start=1):
            s = ln.strip()
            if len(s) < 10:
                continue
            for cat, pattern, detail in _AMBIGUITY_RULES:
                if pattern.search(s):
                    corpus.ambiguities.append(
                        AmbiguityNotice(
                            category=cat,
                            source_file=source_file,
                            locator=f"{locator}:L{line_no}",
                            snippet=s[:220],
                            detail=detail,
                        )
                    )
                    break
