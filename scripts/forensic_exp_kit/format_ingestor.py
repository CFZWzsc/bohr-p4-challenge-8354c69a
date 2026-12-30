"""Multimodal offline experimental corpus ingestor with strict ImportError-guarded decoders and pure-Python fallbacks."""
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
from typing import Any, Callable

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    try:
        import numpy as _NP
    except ImportError:
        _NP = None

    try:
        import scipy.io as _SCIPY_IO
    except ImportError:
        _SCIPY_IO = None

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
        import pdfplumber as _PDFPLUMBER
    except ImportError:
        _PDFPLUMBER = None

    try:
        import pypdf as _PYPDF
    except ImportError:
        _PYPDF = None


class CorpusState(str, Enum):
    READY = "ok"
    MISSING_INPUT = "missing_input"
    EMPTY_INPUT = "empty_input"


class SheetKind(str, Enum):
    PRIMARY_NUMERIC = "primary_numeric"
    METADATA_LEGEND = "metadata_or_legend"
    EMPTY = "empty_sheet"


@dataclass(slots=True)
class SignalTrace:
    trace_id: str
    source_file: str
    locator: str
    xs: list[float]
    ys: list[float]
    x_label: str = "index"
    y_label: str = "value"
    batch: str = ""
    channel: str = ""
    tags: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class PairedSplitTable:
    study_id: str
    source_file: str
    locator: str
    split_ids: list[str]
    estimator_a: str
    estimator_b: str
    metric_name: str
    values_a: list[float]
    values_b: list[float]


@dataclass(slots=True)
class GroupSplitTable:
    study_id: str
    source_file: str
    locator: str
    group_a: str
    group_b: str
    metric_name: str
    values_a: list[float]
    values_b: list[float]


@dataclass(slots=True)
class GridRecord:
    source_file: str
    sheet_name: str
    kind: SheetKind
    total_rows: int
    nonempty_rows: int
    numeric_rows: int
    header_row: int
    headers: list[str]
    body_rows: list[list[Any]] = field(default_factory=list)
    numeric_cols: dict[str, list[tuple[int, float]]] = field(default_factory=dict)
    header_units: dict[str, list[str]] = field(default_factory=dict)
    traces_spawned: int = 0
    cell_outliers: int = 0
    legend_lines: list[str] = field(default_factory=list)


@dataclass(slots=True)
class MatlabManifest:
    source_file: str
    decoder: str
    variables: list[dict[str, Any]]
    traces_spawned: int
    has_embedded_units: bool = False


@dataclass(slots=True)
class CeilingClue:
    source_file: str
    value: float
    context: str


@dataclass(slots=True)
class AmbiguityItem:
    category: str
    source_file: str
    locator: str
    snippet: str
    rationale: str


@dataclass(slots=True)
class QuoteRecord:
    source_file: str
    location: str
    quote: str
    rank_score: int = 0


@dataclass(slots=True)
class CorpusSnapshot:
    input_target: str
    state: CorpusState
    case_id: str
    case_payload: dict[str, Any] = field(default_factory=dict)
    output_contract: dict[str, Any] = field(default_factory=dict)
    declared_thresholds: dict[str, float] = field(default_factory=dict)
    task_brief: str = ""
    scanned_files: list[str] = field(default_factory=list)
    segregated_judge_files: list[str] = field(default_factory=list)
    primary_sources: list[str] = field(default_factory=list)
    metadata_sheets: list[str] = field(default_factory=list)
    traces: list[SignalTrace] = field(default_factory=list)
    paired_studies: list[PairedSplitTable] = field(default_factory=list)
    group_studies: list[GroupSplitTable] = field(default_factory=list)
    grids: list[GridRecord] = field(default_factory=list)
    matlab_manifests: list[MatlabManifest] = field(default_factory=list)
    units_by_source: dict[str, list[str]] = field(default_factory=dict)
    ceiling_clues: list[CeilingClue] = field(default_factory=list)
    ambiguities: list[AmbiguityItem] = field(default_factory=list)
    curated_quotes: list[QuoteRecord] = field(default_factory=list)
    verification_corpus: dict[str, str] = field(default_factory=dict)
    extract_blocks: list[tuple[str, str]] = field(default_factory=list)
    pdf_files: list[str] = field(default_factory=list)
    pdf_pages_extracted: int = 0
    warnings: list[str] = field(default_factory=list)


# Schema-alias normalization patterns (lossless union across rheology, battery, bending, Cefixime, Iris, kinetics, membrane)
RE_UNIT = re.compile(
    r"(?<![A-Za-z])(mAh/g|mAh|mg/mL|ug/mL|µg/mL|ng/mL|g/L|mmol/L|mol/L|mM|uM|µM|umol/L|µmol/L|"
    r"LMH|mL/min|L/\(m2\*h\)|kN|MPa|GPa|kPa|Pa|mm|cm|um|µm|nm|degC|°C|mAU\*s|mAU|AU|kHz|Hz|mV|mA|uA|µA|pct|%|hr|min|sec|N)(?![A-Za-z])"
)
RE_FOLD_COL = re.compile(r"^(?:split|fold|cv_?fold|cv_?split|cv|seed|partition|repeat|rep|iter)(?:_?(?:id|idx|num|no))?$", re.I)
RE_MODEL_COL = re.compile(r"^(?:model|estimator|method|algorithm|classifier|regressor|pipeline)(?:_?(?:id|name))?$", re.I)
RE_ENTITY_COL = re.compile(
    r"^(?:cell|trace|curve|specimen|sample|reactor|coupon|membrane|well|channel|sensor|lane|run|trial|series|unit|entity)(?:_?(?:id|name|code|no|num))?$|^id$",
    re.I,
)
RE_GROUP_COL = re.compile(
    r"^(?:batch|lot|rack|arm|treatment|condition|cohort|formulation|group|class|category|species|status)(?:_?(?:id|name|code))?$",
    re.I,
)
RE_AXIS_COL = re.compile(
    r"^(?:time|t|t_?s|t_?min|t_?hr|sec|min|hour|day|cycle|step|disp|displacement|deflection|strain|stroke|extension|rt|retention|wavelength|freq|conc|concentration|index|idx|x)(?:_|\(|$)",
    re.I,
)
RE_SEQ_POINT = re.compile(r"^(?:t|time|pt|p|step|s|x|cyc|cycle|d|idx|col|v)[_\-]?(\d+(?:\.\d+)?)$", re.I)
RE_ID_OR_AXIS_SKIP = re.compile(
    r"^(?:id|row|index|idx|sample_no|rep|replicate|run_no|serial|no|n|cycle|time|t|step|t_s|t_min|time_s|time_min|x)$",
    re.I,
)
RE_BATCH_TAG = re.compile(r"(?:batch|lot|blk|l|b)[_\-]?([a-z0-9]+)", re.I)
RE_CHAN_TAG = re.compile(r"(?:ch|chan|channel|well|cell|sensor|lane|p)[_\-]?([a-z0-9]+)", re.I)
RE_JUDGE_FILE = re.compile(r"(?:^|/)(?:judge|rubric|grader|eval_prompt|scoring_guide)[^/]*$", re.I)
RE_CEILING = re.compile(
    r"(?:ceiling|clamp(?:ing)?|saturation|full[_ ]?scale|upper[_ ]?(?:range[_ ]?)?limit|max[_ ]?range|adc[_ ]?cap|load[_ ]?cell[_ ]?(?:max|ceiling)(?:_[a-zA-Z]+)?|flowmeter[_ ]?cap)[^\d\-]{0,30}(\d+(?:\.\d+)?)",
    re.I,
)
RE_NUMERIC_CLEAN = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
RE_COL_LETTERS = re.compile(r"^([A-Z]+)")

IGNORED_SYSTEM_FILES = {"desktop.ini", "thumbs.db", ".ds_store"}
PROMPT_DOCS_SKIP_AMBIGUITY = {"task.md", "demo_guide.md", "readme.md"}

AMBIGUITY_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "unit",
        re.compile(
            r"(?:unit\s+ambigu|uncalibrated|arbitrary\s+unit|\ba\.u\.|"
            r"(?:mg/mL|ug/mL|µg/mL|mAh/g|mAh|LMH|mL/min|kN|MPa|mM|umol/L).{0,45}(?:vs\.?|versus|whereas|inconsistent|mismatch|without\s+confirmed|not\s+reported))",
            re.I,
        ),
        "Source document flags conflicting physical units, missing calibration factor, or uncalibrated export scale.",
    ),
    (
        "method",
        re.compile(
            r"(?:not_reported|not_done|not\s+performed|not\s+reported|unreported|not\s+specified|"
            r"overlapping\s+training|blank\s+(?:subtraction|dark[- ]control).{0,25}(?:not|missing|unknown))",
            re.I,
        ),
        "Protocol step, control run, baseline parameter, or resampling independence constraint is explicitly restricted or omitted.",
    ),
    (
        "threshold",
        re.compile(
            r"(?:adc[_ ]?cap|load[_ ]?cell[_ ]?(?:max|ceiling)|upper\s+range\s+limit|detector\s+saturation|firmware\s+clamping|nominal\s+limit|\bLOD\b|\bLOQ\b)",
            re.I,
        ),
        "Hardware ceiling, detector saturation limit, or analytical detection cutoff requires explicit retention.",
    ),
)

UNIT_CONFLICT_PAIRS: tuple[tuple[set[str], set[str], str], ...] = (
    ({"mg/mL"}, {"ug/mL", "µg/mL"}, "Concentration scale conflict: mg/mL vs ug/mL across sources"),
    ({"mAh/g"}, {"mAh"}, "Capacity normalization conflict: specific capacity (mAh/g) vs raw cell capacity (mAh)"),
    ({"kN"}, {"N"}, "Force scale conflict: kN vs N across sources"),
    ({"MPa"}, {"kPa", "Pa"}, "Stress/pressure scale conflict: MPa vs kPa/Pa across sources"),
    ({"LMH", "L/(m2*h)"}, {"mL/min"}, "Permeate flux vs volumetric flow conflict: LMH vs mL/min"),
    ({"mM"}, {"uM", "µM", "umol/L", "µmol/L"}, "Molar concentration scale conflict: mM vs uM/umol/L"),
)

MAT_DTYPE_SPEC: dict[int, tuple[str, int]] = {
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

MAX_GROUP_METRICS_PER_GRID = 5
MAX_GROUP_PAIRS_PER_GRID = 10
MAX_GROUP_STUDIES_TOTAL = 32
MAX_BODY_ROWS_INDEXED = 500
MAX_NOTE_CELLS_INDEXED = 900


def squash_ws(text: str) -> str:
    return " ".join((text or "").split())


def parse_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        fv = float(raw)
        return fv if math.isfinite(fv) else None
    s = str(raw).strip().replace(",", "")
    if not s or s.lower() in {"na", "n/a", "nan", "null", "none", "-", "--", "inf", "-inf"}:
        return None
    if RE_NUMERIC_CLEAN.match(s):
        fv = float(s)
        return fv if math.isfinite(fv) else None
    return None


def infer_batch_channel(label: str) -> tuple[str, str]:
    bm = RE_BATCH_TAG.search(label)
    cm = RE_CHAN_TAG.search(label)
    return (bm.group(0) if bm else "", cm.group(0) if cm else "")


def _col_ref_to_idx(ref: str) -> int:
    m = RE_COL_LETTERS.match(ref.upper())
    if not m:
        return 0
    acc = 0
    for ch in m.group(1):
        acc = acc * 26 + (ord(ch) - ord("A") + 1)
    return max(0, acc - 1)


class PureMatV5Decoder:
    """Stdlib MATLAB Level-5 binary parser supporting compressed and uncompressed numeric matrices."""

    def read_matrices(self, fpath: Path) -> tuple[dict[str, list[list[float]]], str]:
        try:
            raw = fpath.read_bytes()
        except OSError:
            return {}, ""
        if len(raw) < 128 or raw[:8] == b"\x89HDF\r\n\x1a\n":
            return {}, ""
        header_txt = raw[:116].decode("ascii", errors="ignore").strip()
        endian = "<" if raw[126:128] == b"IM" else (">" if raw[126:128] == b"MI" else "<")
        return self._walk_elements(raw[128:], endian), header_txt

    def _next_tag(self, buf: bytes, pos: int, endian: str) -> tuple[int, bytes, int]:
        if pos + 8 > len(buf):
            return 0, b"", len(buf)
        w0, w1 = struct.unpack_from(f"{endian}II", buf, pos)
        small = (w0 >> 16) & 0xFFFF
        if small:
            return (w0 & 0xFFFF), buf[pos + 4 : pos + 4 + small], pos + 8
        start = pos + 8
        end = min(start + w1, len(buf))
        stride = (w1 + 7) & ~7
        return w0, buf[start:end], start + stride

    def _walk_elements(self, buf: bytes, endian: str) -> dict[str, list[list[float]]]:
        found: dict[str, list[list[float]]] = {}
        pos = 0
        while pos + 8 <= len(buf):
            dtype, payload, nxt = self._next_tag(buf, pos, endian)
            if nxt <= pos:
                break
            pos = nxt
            if dtype == 15:
                try:
                    found.update(self._walk_elements(zlib.decompress(payload), endian))
                except zlib.error:
                    continue
            elif dtype == 14:
                dec = self._unpack_matrix(payload, endian)
                if dec is not None:
                    found[dec[0]] = dec[1]
        return found

    def _unpack_matrix(self, payload: bytes, endian: str) -> tuple[str, list[list[float]]] | None:
        pos = 0
        ft, fb, pos = self._next_tag(payload, pos, endian)
        if ft not in (5, 6) or len(fb) < 8:
            return None
        mx_class = struct.unpack_from(f"{endian}I", fb, 0)[0] & 0xFF
        if mx_class not in range(6, 16):
            return None
        dt, db, pos = self._next_tag(payload, pos, endian)
        if dt != 5 or len(db) < 8:
            return None
        dims = list(struct.unpack_from(f"{endian}{len(db) // 4}i", db, 0))
        _, nb, pos = self._next_tag(payload, pos, endian)
        vname = nb.decode("ascii", errors="ignore").strip("\x00").strip() or "mat_var"
        rt, rb, _ = self._next_tag(payload, pos, endian)
        spec = MAT_DTYPE_SPEC.get(rt)
        if spec is None:
            return None
        ch, sz = spec
        cnt = len(rb) // sz
        if cnt <= 0:
            return None
        flat = [float(v) for v in struct.unpack_from(f"{endian}{cnt}{ch}", rb, 0)]
        rows = max(dims[0], 1)
        cols = max(dims[1], 1) if len(dims) > 1 else 1
        if rows * cols > len(flat):
            return vname, [flat]
        mat = [[flat[r + c * rows] for c in range(cols)] for r in range(rows)]
        return vname, mat


class OpenXmlWorkbookReader:
    """Reads .xlsx/.xlsm via openpyxl when installed, falling back to pure-Python zipfile + ElementTree."""

    NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    NS_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

    def load_sheets(self, fpath: Path) -> list[tuple[str, list[list[Any]]]]:
        if _OPENPYXL is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    wb = _OPENPYXL.load_workbook(str(fpath), data_only=True, read_only=True)
                    try:
                        out = [(name, [list(r) for r in wb[name].iter_rows(values_only=True)]) for name in wb.sheetnames]
                    finally:
                        wb.close()
                    return out
                except Exception:
                    pass
        return self._fallback_zip_xml(fpath)

    def _fallback_zip_xml(self, fpath: Path) -> list[tuple[str, list[list[Any]]]]:
        out: list[tuple[str, list[list[Any]]]] = []
        try:
            zf = zipfile.ZipFile(fpath, "r")
        except (zipfile.BadZipFile, OSError):
            return out
        with zf:
            names = set(zf.namelist())
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                try:
                    ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                    for si in ss_root.findall(f"{self.NS_MAIN}si"):
                        shared.append("".join(t.text or "" for t in si.iter(f"{self.NS_MAIN}t")))
                except ET.ParseError:
                    shared = []
            rel_map: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                try:
                    for rel in ET.fromstring(zf.read("xl/_rels/workbook.xml.rels")):
                        rid = rel.attrib.get("Id", "")
                        tgt = rel.attrib.get("Target", "").lstrip("/")
                        if rid and tgt:
                            rel_map[rid] = tgt if tgt.startswith("xl/") else f"xl/{tgt}"
                except ET.ParseError:
                    pass
            targets: list[tuple[str, str]] = []
            if "xl/workbook.xml" in names:
                try:
                    for sh in ET.fromstring(zf.read("xl/workbook.xml")).iter(f"{self.NS_MAIN}sheet"):
                        sname = sh.attrib.get("name", "Sheet")
                        rid = sh.attrib.get(f"{self.NS_REL}id", "")
                        if rid in rel_map and rel_map[rid] in names:
                            targets.append((sname, rel_map[rid]))
                except ET.ParseError:
                    pass
            if not targets:
                for nm in sorted(names):
                    if nm.startswith("xl/worksheets/sheet") and nm.endswith(".xml"):
                        targets.append((Path(nm).stem, nm))
            for sname, tgt in targets:
                try:
                    root = ET.fromstring(zf.read(tgt))
                except ET.ParseError:
                    continue
                grid: list[list[Any]] = []
                for row_el in root.iter(f"{self.NS_MAIN}row"):
                    cells: dict[int, Any] = {}
                    hi_col = -1
                    for c_el in row_el.findall(f"{self.NS_MAIN}c"):
                        ci = _col_ref_to_idx(c_el.attrib.get("r", "A1"))
                        ctype = c_el.attrib.get("t", "")
                        val: Any = None
                        if ctype == "inlineStr":
                            val = "".join(t.text or "" for t in c_el.iter(f"{self.NS_MAIN}t"))
                        else:
                            v_el = c_el.find(f"{self.NS_MAIN}v")
                            if v_el is not None and v_el.text is not None:
                                rv = v_el.text
                                if ctype == "s" and rv.isdigit() and int(rv) < len(shared):
                                    val = shared[int(rv)]
                                elif ctype == "b":
                                    val = rv == "1"
                                elif ctype in ("str", "e"):
                                    val = rv
                                else:
                                    nv = parse_float(rv)
                                    val = nv if nv is not None else rv
                        cells[ci] = val
                        hi_col = max(hi_col, ci)
                    if hi_col >= 0:
                        grid.append([cells.get(i) for i in range(hi_col + 1)])
                out.append((sname, grid))
        return out


class FormatIngestor:
    """Dispatches ingestion across .mat, .m, .xlsx, .csv/.tsv, .pdf, .json, .md/.txt/.log and inline case.json payloads."""

    def __init__(self) -> None:
        self._mat_stdlib = PureMatV5Decoder()
        self._xlsx = OpenXmlWorkbookReader()
        self._dispatch: dict[str, Callable[[Path, str, CorpusSnapshot], None]] = {
            ".mat": self._load_mat,
            ".xlsx": self._load_xlsx,
            ".xlsm": self._load_xlsx,
            ".csv": self._load_delimited,
            ".tsv": self._load_delimited,
            ".pdf": self._load_pdf,
            ".json": self._load_json_doc,
            ".m": self._load_prose_or_script,
            ".md": self._load_prose_or_script,
            ".txt": self._load_prose_or_script,
            ".log": self._load_prose_or_script,
            ".yaml": self._load_prose_or_script,
            ".yml": self._load_prose_or_script,
            ".bib": self._load_prose_or_script,
            ".rst": self._load_prose_or_script,
        }

    def ingest(self, input_target: Path, explicit_case: Path | None = None) -> CorpusSnapshot:
        target = Path(input_target)
        if explicit_case is not None:
            if not explicit_case.is_file():
                return CorpusSnapshot(
                    input_target=str(explicit_case),
                    state=CorpusState.MISSING_INPUT,
                    case_id="missing_case",
                    warnings=[f"Case manifest not found: {explicit_case.name}"],
                )
            base_dir = explicit_case.parent
            case_file = explicit_case
        else:
            if not target.exists():
                return CorpusSnapshot(
                    input_target=str(target),
                    state=CorpusState.MISSING_INPUT,
                    case_id="missing_case",
                    warnings=[f"Input path does not exist: {target.name}"],
                )
            if target.is_file():
                base_dir = target.parent
                case_file = target
            else:
                base_dir = target
                case_file = base_dir / "case.json"

        case_obj: dict[str, Any] = {}
        parse_warn = ""
        if case_file.is_file():
            raw_c = case_file.read_text(encoding="utf-8-sig", errors="replace").strip()
            if raw_c:
                try:
                    loaded = json.loads(raw_c)
                    if isinstance(loaded, dict):
                        case_obj = loaded
                    else:
                        parse_warn = "case.json root is not a JSON object."
                except json.JSONDecodeError as exc:
                    parse_warn = f"Invalid case.json syntax: {exc.msg}"

        candidates = [
            p
            for p in sorted(base_dir.rglob("*"))
            if p.is_file()
            and "__pycache__" not in p.parts
            and not p.name.startswith(".")
            and p.name.lower() not in IGNORED_SYSTEM_FILES
        ]
        non_case = [p for p in candidates if p != case_file]

        if (not candidates) or (not case_obj and not non_case):
            return CorpusSnapshot(
                input_target=str(base_dir),
                state=CorpusState.EMPTY_INPUT,
                case_id=str(case_obj.get("case_id") or "empty_case"),
                scanned_files=[p.relative_to(base_dir).as_posix() for p in candidates],
                warnings=[w for w in (parse_warn, "Empty case.json and no experimental input files.") if w],
            )

        case_id = str(case_obj.get("case_id") or case_obj.get("id") or base_dir.name or "experimental_case").strip()
        raw_oc = case_obj.get("output_contract")
        output_contract = dict(raw_oc) if isinstance(raw_oc, dict) else {}

        thresholds: dict[str, float] = {}
        raw_thr = case_obj.get("thresholds")
        if isinstance(raw_thr, dict):
            for tk, tv in raw_thr.items():
                fv = parse_float(tv)
                if fv is not None:
                    thresholds[str(tk)] = fv

        snap = CorpusSnapshot(
            input_target=str(base_dir),
            state=CorpusState.READY,
            case_id=case_id,
            case_payload=case_obj,
            output_contract=output_contract,
            declared_thresholds=thresholds,
            scanned_files=[p.relative_to(base_dir).as_posix() for p in candidates],
        )
        if parse_warn:
            snap.warnings.append(parse_warn)

        if case_file.is_file():
            snap.verification_corpus["case.json"] = case_file.read_text(encoding="utf-8-sig", errors="replace")
            self._extract_inline_case_payload(case_obj, snap)

        for fp in non_case:
            rel = fp.relative_to(base_dir).as_posix()
            if RE_JUDGE_FILE.search(rel):
                snap.segregated_judge_files.append(rel)
                snap.warnings.append(f"Segregated auxiliary evaluation file: {rel}")
                continue
            handler = self._dispatch.get(fp.suffix.lower())
            if handler is not None:
                handler(fp, rel, snap)
            else:
                snap.warnings.append(f"Skipped unsupported file extension: {rel}")

        if not snap.task_brief:
            snap.task_brief = squash_ws(str(case_obj.get("task_instruction") or case_obj.get("title") or ""))[:850]

        self._detect_cross_source_unit_conflicts(snap)
        self._rank_curated_quotes(snap)
        return snap

    def _extract_inline_case_payload(self, case_obj: dict[str, Any], snap: CorpusSnapshot) -> None:
        # Inline paired split lists
        for split_key in ("splits", "cv_splits", "folds", "paired_results", "benchmark_splits"):
            lst = case_obj.get(split_key)
            if isinstance(lst, list) and len(lst) >= 3 and isinstance(lst[0], dict):
                num_keys = [k for k in lst[0].keys() if parse_float(lst[0].get(k)) is not None and not RE_FOLD_COL.match(str(k))]
                if len(num_keys) >= 2:
                    sids = [
                        str(item.get("split_id") or item.get("split") or item.get("fold") or f"split_{i + 1}")
                        for i, item in enumerate(lst)
                    ]
                    va = [float(parse_float(item.get(num_keys[0])) or 0.0) for item in lst]
                    vb = [float(parse_float(item.get(num_keys[1])) or 0.0) for item in lst]
                    snap.paired_studies.append(
                        PairedSplitTable(
                            study_id=f"case.json:{num_keys[0]}_vs_{num_keys[1]}",
                            source_file="case.json",
                            locator=f"case.json::{split_key}[{num_keys[0]} vs {num_keys[1]}]",
                            split_ids=sids,
                            estimator_a=str(num_keys[0]),
                            estimator_b=str(num_keys[1]),
                            metric_name=split_key,
                            values_a=va,
                            values_b=vb,
                        )
                    )
                    if "case.json" not in snap.primary_sources:
                        snap.primary_sources.append("case.json")

        # Inline tabular observations
        for tbl_key in ("readings", "measurements", "observations", "data", "rows", "records"):
            cand = case_obj.get(tbl_key)
            if not (isinstance(cand, list) and len(cand) >= 2):
                continue
            headers: list[str] = []
            rows: list[list[Any]] = []
            if isinstance(cand[0], dict):
                seen: list[str] = []
                for item in cand:
                    if isinstance(item, dict):
                        for k in item.keys():
                            if str(k) not in seen:
                                seen.append(str(k))
                headers = seen
                rows = [[item.get(h) if isinstance(item, dict) else None for h in headers] for item in cand]
            elif isinstance(cand[0], list) and len(cand) >= 3:
                headers = [str(c).strip() or f"col_{i + 1}" for i, c in enumerate(cand[0])]
                rows = [list(r) for r in cand[1:] if isinstance(r, list)]
            if headers and rows:
                self._ingest_grid("case.json", tbl_key, headers, rows, 0, snap, raw_lines=None)
                break

    def _harvest_prose_metadata(
        self,
        rel: str,
        locator: str,
        text: str,
        snap: CorpusSnapshot,
        quote_boost: int = 1,
        scan_ambiguities: bool = True,
    ) -> None:
        units = sorted(set(RE_UNIT.findall(text)))
        if units:
            existing = set(snap.units_by_source.get(rel, []))
            snap.units_by_source[rel] = sorted(existing | set(units))[:18]

        for m in RE_CEILING.finditer(text):
            fv = parse_float(m.group(1))
            if fv is not None:
                ctx = squash_ws(text[max(0, m.start() - 25) : min(len(text), m.end() + 45)])
                snap.ceiling_clues.append(CeilingClue(source_file=rel, value=fv, context=ctx))

        is_prompt_doc = Path(rel).name.lower() in PROMPT_DOCS_SKIP_AMBIGUITY
        for ln_no, line in enumerate(text.splitlines(), start=1):
            clean = squash_ws(line).lstrip("-*•# ").strip()
            if len(clean) < 12:
                continue
            if scan_ambiguities and not is_prompt_doc and len(snap.ambiguities) < 40:
                for cat, pat, rat in AMBIGUITY_PATTERNS:
                    if pat.search(clean):
                        snap.ambiguities.append(
                            AmbiguityItem(
                                category=cat,
                                source_file=rel,
                                locator=f"{locator}:L{ln_no}",
                                snippet=clean[:200],
                                rationale=rat,
                            )
                        )
                        break
            if 24 <= len(clean) <= 220 and not clean.startswith(("{", "}", "[", "]", "|---")):
                snap.curated_quotes.append(
                    QuoteRecord(source_file=rel, location=f"{locator}:L{ln_no}", quote=clean, rank_score=quote_boost)
                )

    def _load_prose_or_script(self, fp: Path, rel: str, snap: CorpusSnapshot) -> None:
        try:
            text = fp.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            snap.warnings.append(f"Failed reading text file {rel}: {exc}")
            return
        if not text.strip():
            return

        # Detect headerless 2-column raw curve .txt files (e.g., 197 raw bending traces folder)
        if fp.suffix.lower() == ".txt":
            non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if len(non_empty) >= 5:
                probe_ok = 0
                for ln in non_empty[:8]:
                    toks = re.split(r"[\s,;]+", ln)
                    if len(toks) >= 2 and parse_float(toks[0]) is not None and parse_float(toks[1]) is not None:
                        probe_ok += 1
                if probe_ok >= 5:
                    xs, ys = [], []
                    for ln in non_empty:
                        toks = re.split(r"[\s,;]+", ln)
                        if len(toks) >= 2:
                            fx, fy = parse_float(toks[0]), parse_float(toks[1])
                            if fx is not None and fy is not None:
                                xs.append(fx)
                                ys.append(fy)
                    if len(xs) >= 3:
                        b, c = infer_batch_channel(fp.stem)
                        snap.traces.append(
                            SignalTrace(
                                trace_id=fp.stem,
                                source_file=rel,
                                locator=rel,
                                xs=xs,
                                ys=ys,
                                batch=b,
                                channel=c,
                            )
                        )
                        if rel not in snap.primary_sources:
                            snap.primary_sources.append(rel)
                        snap.ambiguities.append(
                            AmbiguityItem(
                                category="unit",
                                source_file=rel,
                                locator=rel,
                                snippet=f"Headerless 2-column raw curve file '{rel}' contains no embedded axis units.",
                                rationale="Physical units for headerless trace must be confirmed against bench metadata.",
                            )
                        )
                        return

        snap.verification_corpus[rel] = text
        snap.extract_blocks.append((rel, text.strip()))
        if fp.name.lower() == "task.md":
            snap.task_brief = squash_ws(text)[:850]
        boost = 4 if fp.suffix.lower() in {".m", ".log"} else (1 if fp.name.lower() == "task.md" else 3)
        self._harvest_prose_metadata(rel, rel, text, snap, quote_boost=boost)

    def _load_pdf(self, fp: Path, rel: str, snap: CorpusSnapshot) -> None:
        snap.pdf_files.append(rel)
        pages: list[tuple[int, str]] = []
        for lg in ("pypdf", "pypdf._reader", "pdfplumber", "pdfminer"):
            logging.getLogger(lg).setLevel(logging.CRITICAL)

        sink = io.StringIO()
        with warnings.catch_warnings(), contextlib.redirect_stderr(sink):
            warnings.simplefilter("ignore")
            if _FITZ is not None:
                try:
                    if hasattr(_FITZ, "TOOLS") and hasattr(_FITZ.TOOLS, "mupdf_display_errors"):
                        _FITZ.TOOLS.mupdf_display_errors(False)
                    with _FITZ.open(str(fp)) as doc:
                        for i, pg in enumerate(doc, start=1):
                            txt = (pg.get_text("text") or "").strip()
                            if txt:
                                pages.append((i, txt))
                except Exception:
                    pages = []

            if not pages and _PDFPLUMBER is not None:
                try:
                    with _PDFPLUMBER.open(str(fp)) as pdf:
                        for i, pg in enumerate(pdf.pages, start=1):
                            txt = (pg.extract_text() or "").strip()
                            if txt:
                                pages.append((i, txt))
                except Exception:
                    pages = []

            if not pages and _PYPDF is not None:
                try:
                    reader = _PYPDF.PdfReader(str(fp), strict=False)
                    for i, pg in enumerate(reader.pages, start=1):
                        txt = (pg.extract_text() or "").strip()
                        if txt:
                            pages.append((i, txt))
                except Exception:
                    pages = []

        if not pages:
            stdlib_txt = self._extract_pdf_stream_fallback(fp)
            if stdlib_txt:
                pages.append((1, stdlib_txt))

        if not pages:
            snap.warnings.append(f"PDF text extraction yielded 0 pages for {rel} (corrupt, encrypted, or image-only PDF).")
            snap.ambiguities.append(
                AmbiguityItem(
                    category="method",
                    source_file=rel,
                    locator=rel,
                    snippet=f"PDF '{rel}' could not be decoded into selectable text offline.",
                    rationale="Corrupt or image-only PDF prevents automated verbatim text extraction; manual inspection required.",
                )
            )
            return

        joined_pages: list[str] = []
        for pno, body in pages:
            cleaned = re.sub(r"[ \t]+", " ", body).strip()
            joined_pages.append(cleaned)
            snap.extract_blocks.append((f"{rel} | Page {pno}", cleaned))
            snap.pdf_pages_extracted += 1
            for sent in re.split(r"(?<=[.!?。])\s+|\n+", cleaned):
                q = squash_ws(sent).lstrip("-*• ").strip()
                if 24 <= len(q) <= 220:
                    snap.curated_quotes.append(
                        QuoteRecord(source_file=rel, location=f"p.{pno}", quote=q, rank_score=6)
                    )
            self._harvest_prose_metadata(rel, f"{rel}::p.{pno}", cleaned, snap, quote_boost=5)

        snap.verification_corpus[rel] = "\n\n".join(joined_pages)

    @staticmethod
    def _extract_pdf_stream_fallback(fp: Path) -> str:
        try:
            raw = fp.read_bytes()
        except OSError:
            return ""
        chunks: list[str] = []
        for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
            blob = m.group(1)
            try:
                blob = zlib.decompress(blob)
            except zlib.error:
                pass
            txt = blob.decode("latin-1", errors="ignore")
            lits = re.findall(r"\(([^()\\]{3,})\)\s*Tj", txt)
            if lits:
                chunks.append(" ".join(lits))
        return "\n".join(chunks)

    def _load_mat(self, fp: Path, rel: str, snap: CorpusSnapshot) -> None:
        vars_meta: list[dict[str, Any]] = []
        traces_before = len(snap.traces)
        decoder_used = "stdlib_mat_v5"
        has_units = False

        raw_head = fp.read_bytes()[:16] if fp.is_file() else b""
        loaded_dict: dict[str, Any] | None = None

        if raw_head.startswith(b"\x89HDF\r\n\x1a\n") and _H5PY is not None:
            try:
                loaded_dict = {}
                with _H5PY.File(str(fp), "r") as hf:
                    def _collect(name: str, obj: Any) -> None:
                        if hasattr(obj, "shape") and len(obj.shape) in (1, 2) and obj.size >= 4:
                            try:
                                loaded_dict[name.lstrip("/")] = obj[()]  # type: ignore[index]
                            except Exception:
                                pass
                    hf.visititems(_collect)
                decoder_used = "h5py_v73"
            except Exception as exc:
                snap.warnings.append(f"HDF5 MAT read warning ({rel}): {exc}")
                loaded_dict = None

        if loaded_dict is None and _SCIPY_IO is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    loaded_dict = _SCIPY_IO.loadmat(str(fp), squeeze_me=True, struct_as_record=False)
                    decoder_used = "scipy_loadmat"
                except Exception:
                    loaded_dict = None

        if loaded_dict is not None and _NP is not None:
            # First pass: collect optional 1D axis vectors
            axis_by_len: dict[int, list[float]] = {}
            for k, val in loaded_dict.items():
                if k.startswith("__"):
                    continue
                if isinstance(val, _NP.ndarray) and val.dtype.kind in ("i", "u", "f") and val.ndim == 1 and val.size >= 4:
                    axis_by_len[int(val.size)] = [float(z) for z in val.tolist()]

            for k, val in loaded_dict.items():
                if k.startswith("__"):
                    continue
                if RE_UNIT.search(k):
                    has_units = True
                self._extract_numpy_mat_object(k, val, rel, axis_by_len, vars_meta, snap)
        else:
            mats, hdr_txt = self._mat_stdlib.read_matrices(fp)
            axis_by_len = {}
            for k, m in mats.items():
                if len(m) == 1 and len(m[0]) >= 4:
                    axis_by_len[len(m[0])] = list(m[0])
                elif len(m) >= 4 and len(m[0]) == 1:
                    axis_by_len[len(m)] = [r[0] for r in m]
            for k, m in mats.items():
                if RE_UNIT.search(k):
                    has_units = True
                r_cnt, c_cnt = len(m), (len(m[0]) if m else 0)
                vars_meta.append({"var": k, "shape": [r_cnt, c_cnt], "dtype": "float64"})
                if (r_cnt == 1 or c_cnt == 1) and len(mats) > 1:
                    continue
                self._register_2d_mat_traces(k, m, rel, axis_by_len, snap)
            if not mats and hdr_txt:
                vars_meta.append({"var": "mat_v5_header", "header": hdr_txt[:90]})

        added = len(snap.traces) - traces_before
        snap.matlab_manifests.append(
            MatlabManifest(
                source_file=rel,
                decoder=decoder_used,
                variables=vars_meta[:24],
                traces_spawned=added,
                has_embedded_units=has_units,
            )
        )
        if added > 0:
            if rel not in snap.primary_sources:
                snap.primary_sources.append(rel)
            if not has_units:
                snap.ambiguities.append(
                    AmbiguityItem(
                        category="unit",
                        source_file=rel,
                        locator=rel,
                        snippet=f"MATLAB archive '{rel}' ({added} traces) carries no explicit physical units inside matrix variable names.",
                        rationale="Confirm physical units against companion .m scripts or lab protocol before conversion.",
                    )
                )
            snap.verification_corpus[rel] = (
                f"MATLAB archive {rel} ({decoder_used}): "
                + ", ".join(f"{v.get('var')}({v.get('shape')})" for v in vars_meta[:12])
            )
        else:
            snap.warnings.append(f"No numeric trajectories extracted from MATLAB archive {rel}")

    def _extract_numpy_mat_object(
        self,
        name: str,
        val: Any,
        rel: str,
        axis_by_len: dict[int, list[float]],
        vars_meta: list[dict[str, Any]],
        snap: CorpusSnapshot,
    ) -> None:
        if _NP is None:
            return
        if hasattr(val, "_fieldnames"):
            for fn in getattr(val, "_fieldnames", [])[:20]:
                sub = getattr(val, fn, None)
                self._extract_numpy_mat_object(f"{name}.{fn}", sub, rel, axis_by_len, vars_meta, snap)
            return
        if not isinstance(val, _NP.ndarray):
            return
        vars_meta.append({"var": name, "shape": list(val.shape), "dtype": str(val.dtype)})
        if val.dtype.kind in ("i", "u", "f"):
            if val.ndim == 2 and min(val.shape) >= 2:
                rows = [[float(z) if math.isfinite(float(z)) else 0.0 for z in row] for row in val.tolist()]
                self._register_2d_mat_traces(name, rows, rel, axis_by_len, snap)
            elif val.ndim == 1 and val.size >= 4 and len(axis_by_len) <= 1:
                ys = [float(z) if math.isfinite(float(z)) else 0.0 for z in val.tolist()]
                snap.traces.append(
                    SignalTrace(
                        trace_id=name,
                        source_file=rel,
                        locator=f"{rel}::{name}",
                        xs=[float(i) for i in range(len(ys))],
                        ys=ys,
                        batch=name,
                    )
                )
        elif val.dtype == object and val.size >= 1:
            for ci, cell in enumerate(val.flat[:600], start=1):
                if isinstance(cell, _NP.ndarray) and cell.dtype.kind in ("i", "u", "f"):
                    if cell.ndim == 2 and cell.shape[0] >= 2 and cell.shape[1] >= 2:
                        xs = [float(z) for z in cell[:, 0].tolist()]
                        ys = [float(z) for z in cell[:, 1].tolist()]
                        snap.traces.append(
                            SignalTrace(
                                trace_id=f"{name}_cell{ci:03d}",
                                source_file=rel,
                                locator=f"{rel}::{name}[cell={ci}]",
                                xs=xs,
                                ys=ys,
                                batch=name,
                                channel=f"cell_{ci}",
                            )
                        )
                    elif cell.ndim == 1 and cell.size >= 3:
                        ys = [float(z) for z in cell.tolist()]
                        snap.traces.append(
                            SignalTrace(
                                trace_id=f"{name}_cell{ci:03d}",
                                source_file=rel,
                                locator=f"{rel}::{name}[cell={ci}]",
                                xs=[float(i) for i in range(len(ys))],
                                ys=ys,
                                batch=name,
                                channel=f"cell_{ci}",
                            )
                        )

    @staticmethod
    def _register_2d_mat_traces(
        name: str,
        mat: list[list[float]],
        rel: str,
        axis_by_len: dict[int, list[float]],
        snap: CorpusSnapshot,
    ) -> None:
        nrows = len(mat)
        ncols = len(mat[0]) if mat else 0
        if nrows < 2 or ncols < 2:
            return
        if ncols == 2 and nrows > 5:
            snap.traces.append(
                SignalTrace(
                    trace_id=name,
                    source_file=rel,
                    locator=f"{rel}::{name}",
                    xs=[r[0] for r in mat],
                    ys=[r[1] for r in mat],
                    batch=name,
                )
            )
            return
        # Decide rows-as-traces vs cols-as-traces
        if ncols in axis_by_len and nrows not in axis_by_len:
            rows_as_traces = True
        elif nrows in axis_by_len and ncols not in axis_by_len:
            rows_as_traces = False
        else:
            rows_as_traces = (nrows <= ncols) or (10 <= nrows <= 600 and ncols >= 8)

        if rows_as_traces:
            xs = axis_by_len.get(ncols, [float(i) for i in range(ncols)])
            for r_i, row in enumerate(mat[:600], start=1):
                tid = f"{name}_T{r_i:03d}"
                snap.traces.append(
                    SignalTrace(
                        trace_id=tid,
                        source_file=rel,
                        locator=f"{rel}::{name}[row={r_i}]",
                        xs=list(xs[: len(row)]),
                        ys=list(row),
                        batch=name,
                        channel=f"row_{r_i}",
                    )
                )
        else:
            xs = axis_by_len.get(nrows, [float(i) for i in range(nrows)])
            for c_i in range(min(ncols, 600)):
                ys = [mat[r][c_i] for r in range(nrows)]
                tid = f"{name}_C{c_i + 1:03d}"
                snap.traces.append(
                    SignalTrace(
                        trace_id=tid,
                        source_file=rel,
                        locator=f"{rel}::{name}[col={c_i + 1}]",
                        xs=list(xs[: len(ys)]),
                        ys=ys,
                        batch=name,
                        channel=f"col_{c_i + 1}",
                    )
                )

    def _load_xlsx(self, fp: Path, rel: str, snap: CorpusSnapshot) -> None:
        raw_sheets = self._xlsx.load_sheets(fp)
        if not raw_sheets:
            snap.warnings.append(f"Workbook unreadable or empty: {rel}")
            return

        primary_in_wb = False
        for sname, raw_rows in raw_sheets:
            nonempty = [r for r in raw_rows if any(c is not None and str(c).strip() != "" for c in r)]
            if not nonempty:
                snap.grids.append(
                    GridRecord(
                        source_file=rel,
                        sheet_name=sname,
                        kind=SheetKind.EMPTY,
                        total_rows=len(raw_rows),
                        nonempty_rows=0,
                        numeric_rows=0,
                        header_row=0,
                        headers=[],
                    )
                )
                continue

            h_idx, headers, body = self._detect_header(nonempty)
            grid = self._ingest_grid(rel, sname, headers, body, h_idx, snap, raw_lines=None)
            if grid.kind == SheetKind.PRIMARY_NUMERIC:
                primary_in_wb = True
            elif grid.kind == SheetKind.METADATA_LEGEND:
                snap.metadata_sheets.append(f"{rel}::{sname}")
                legend_lines: list[str] = []
                for ri, row in enumerate(nonempty[:35], start=1):
                    joined = squash_ws(" | ".join(str(c).strip() for c in row if c is not None and str(c).strip() != ""))
                    if len(joined) >= 10:
                        legend_lines.append(joined)
                        if len(joined) >= 18:
                            snap.curated_quotes.append(
                                QuoteRecord(source_file=f"{rel}::{sname}", location=f"row-{ri}", quote=joined[:215], rank_score=4)
                            )
                grid.legend_lines = legend_lines[:10]
                if legend_lines:
                    blob = "\n".join(legend_lines)
                    snap.verification_corpus[f"{rel}::{sname}"] = blob
                    snap.extract_blocks.append((f"{rel}::{sname}", blob))
                    self._harvest_prose_metadata(f"{rel}::{sname}", f"{rel}::{sname}", blob, snap, quote_boost=3)

        if primary_in_wb and rel not in snap.primary_sources:
            snap.primary_sources.append(rel)

    def _load_delimited(self, fp: Path, rel: str, snap: CorpusSnapshot) -> None:
        raw_bytes = fp.read_bytes()
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1", errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if not lines:
            return
        delim = "\t" if (fp.suffix.lower() == ".tsv" or lines[0].count("\t") > lines[0].count(",")) else ","
        if delim == "," and lines[0].count(";") > lines[0].count(","):
            delim = ";"
        rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
        if not rows:
            return

        # Headerless 2-col raw curve CSV/TSV
        first_nums = [parse_float(c) for c in rows[0]]
        if len(rows[0]) == 2 and all(v is not None for v in first_nums):
            xs, ys = [], []
            for r in rows:
                if len(r) >= 2:
                    fx, fy = parse_float(r[0]), parse_float(r[1])
                    if fx is not None and fy is not None:
                        xs.append(fx)
                        ys.append(fy)
            if len(xs) >= 2:
                b, c = infer_batch_channel(fp.stem)
                snap.traces.append(
                    SignalTrace(trace_id=fp.stem, source_file=rel, locator=rel, xs=xs, ys=ys, batch=b, channel=c)
                )
                if rel not in snap.primary_sources:
                    snap.primary_sources.append(rel)
                return

        if sum(1 for v in first_nums if v is not None) >= max(2, int(0.8 * len(rows[0]))):
            headers = [f"col_{i}" for i in range(len(rows[0]))]
            h_idx, body = 0, rows
        else:
            h_idx, headers, body = self._detect_header(rows)

        if not body:
            return
        grid = self._ingest_grid(rel, "", headers, body, h_idx, snap, raw_lines=lines)
        if grid.kind == SheetKind.PRIMARY_NUMERIC and rel not in snap.primary_sources:
            snap.primary_sources.append(rel)

    def _load_json_doc(self, fp: Path, rel: str, snap: CorpusSnapshot) -> None:
        raw = fp.read_text(encoding="utf-8-sig", errors="replace")
        if not raw.strip():
            return
        snap.verification_corpus[rel] = raw
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            snap.warnings.append(f"Corrupt JSON material file: {rel}")
            return
        if isinstance(obj, list) and len(obj) >= 2 and isinstance(obj[0], dict):
            headers = [str(k) for k in obj[0].keys()]
            rows = [[row.get(h) for h in headers] for row in obj if isinstance(row, dict)]
            grid = self._ingest_grid(rel, "records", headers, rows, 0, snap, raw_lines=None)
            if grid.kind == SheetKind.PRIMARY_NUMERIC and rel not in snap.primary_sources:
                snap.primary_sources.append(rel)
        elif isinstance(obj, dict):
            for k, val in obj.items():
                if isinstance(val, list) and len(val) >= 2 and isinstance(val[0], dict):
                    headers = [str(hk) for hk in val[0].keys()]
                    rows = [[row.get(h) for h in headers] for row in val if isinstance(row, dict)]
                    grid = self._ingest_grid(rel, str(k), headers, rows, 0, snap, raw_lines=None)
                    if grid.kind == SheetKind.PRIMARY_NUMERIC and rel not in snap.primary_sources:
                        snap.primary_sources.append(rel)

    @staticmethod
    def _detect_header(rows: list[list[Any]]) -> tuple[int, list[str], list[list[Any]]]:
        best_i = 0
        best_score = -1e9
        for i in range(min(len(rows), 10)):
            non_empty = [str(c).strip() for c in rows[i] if c is not None and str(c).strip() != ""]
            if len(non_empty) < 2:
                continue
            txt_c = sum(1 for c in non_empty if parse_float(c) is None)
            num_c = len(non_empty) - txt_c
            nxt_nums = sum(1 for c in rows[i + 1] if parse_float(c) is not None) if i + 1 < len(rows) else 0
            score = txt_c * 2.2 - num_c * 1.4 + nxt_nums * 1.2
            if score > best_score:
                best_score = score
                best_i = i
        width = max((len(r) for r in rows[best_i : best_i + 25]), default=len(rows[best_i]))
        hdr_row = rows[best_i]
        raw_hdrs = [
            str(hdr_row[j]).strip() if (j < len(hdr_row) and hdr_row[j] is not None and str(hdr_row[j]).strip()) else f"col_{j + 1}"
            for j in range(width)
        ]
        seen: dict[str, int] = defaultdict(int)
        dedup: list[str] = []
        for h in raw_hdrs:
            seen[h] += 1
            dedup.append(h if seen[h] == 1 else f"{h}_{seen[h]}")
        return best_i, dedup, rows[best_i + 1 :]

    def _ingest_grid(
        self,
        source_file: str,
        sheet_name: str,
        headers: list[str],
        body_rows: list[list[Any]],
        header_row: int,
        snap: CorpusSnapshot,
        raw_lines: list[str] | None,
    ) -> GridRecord:
        loc_tag = f"{source_file}::{sheet_name}" if sheet_name else source_file
        ncols = len(headers)
        col_pts: dict[int, list[tuple[int, float]]] = defaultdict(list)
        nonempty = 0
        numeric_rows = 0

        for r_idx, row in enumerate(body_rows, start=header_row + 2):
            if any(c is not None and str(c).strip() != "" for c in row):
                nonempty += 1
            row_n = 0
            for ci in range(min(ncols, len(row))):
                fv = parse_float(row[ci])
                if fv is not None:
                    col_pts[ci].append((r_idx, fv))
                    row_n += 1
            if row_n >= 1:
                numeric_rows += 1

        valid_num_cols = [ci for ci, pts in col_pts.items() if len(pts) >= 2]
        max_pts = max((len(pts) for pts in col_pts.values()), default=0)

        if valid_num_cols and max_pts >= 2 and numeric_rows >= 2:
            kind = SheetKind.PRIMARY_NUMERIC
        elif nonempty >= 1 or any(h and not h.startswith("col_") for h in headers):
            kind = SheetKind.METADATA_LEGEND
        else:
            kind = SheetKind.EMPTY

        # Header unit inventory & missing-unit ambiguity check
        hdr_units: dict[str, list[str]] = {}
        for ci in valid_num_cols:
            h = headers[ci]
            u_hits = sorted(set(RE_UNIT.findall(h)))
            if u_hits:
                hdr_units[h] = u_hits
            elif kind == SheetKind.PRIMARY_NUMERIC and not (
                RE_FOLD_COL.match(h) or RE_ENTITY_COL.match(h) or RE_GROUP_COL.match(h) or RE_ID_OR_AXIS_SKIP.match(h)
            ):
                if len(snap.ambiguities) < 40 and not re.search(r"(?:acc|f1|r2|auc|rmse|mae|score|ratio|pct|rate)", h, re.I):
                    snap.ambiguities.append(
                        AmbiguityItem(
                            category="unit",
                            source_file=source_file,
                            locator=f"{loc_tag}[col={h}]",
                            snippet=f"{loc_tag}: numeric column '{h}' has no explicit unit in header.",
                            rationale="Header omits physical unit; retain raw numeric scale without silent coercion.",
                        )
                    )
        if hdr_units:
            existing = set(snap.units_by_source.get(loc_tag, []))
            snap.units_by_source[loc_tag] = sorted(existing | {u for ul in hdr_units.values() for u in ul})[:18]

        # Index tabular text for quote verification (body lines + distinct non-numeric notes)
        self._index_tabular_verification_text(source_file, loc_tag, headers, body_rows, raw_lines, snap)

        num_cols_named = {headers[ci]: col_pts[ci] for ci in valid_num_cols}
        grid = GridRecord(
            source_file=source_file,
            sheet_name=sheet_name or "main",
            kind=kind,
            total_rows=len(body_rows) + 1,
            nonempty_rows=nonempty,
            numeric_rows=numeric_rows,
            header_row=header_row,
            headers=headers,
            body_rows=body_rows if kind == SheetKind.PRIMARY_NUMERIC else [],
            numeric_cols=num_cols_named,
            header_units=hdr_units,
        )

        if kind == SheetKind.PRIMARY_NUMERIC:
            grid.traces_spawned = self._dispatch_tabular_semantics(loc_tag, grid, snap)

        snap.grids.append(grid)
        return grid

    def _index_tabular_verification_text(
        self,
        source_file: str,
        loc_tag: str,
        headers: list[str],
        body_rows: list[list[Any]],
        raw_lines: list[str] | None,
        snap: CorpusSnapshot,
    ) -> None:
        hdr_blob = " | ".join(h for h in headers if h)
        chunks = [hdr_blob]
        if raw_lines:
            chunks.extend(raw_lines[:MAX_BODY_ROWS_INDEXED])
        else:
            for r in body_rows[:MAX_BODY_ROWS_INDEXED]:
                vals = [str(c).strip() for c in r if c is not None and str(c).strip() != ""]
                if vals:
                    chunks.append(",".join(vals))

        seen_notes: set[str] = set()
        note_cnt = 0
        for r_i, row in enumerate(body_rows, start=2):
            if note_cnt >= MAX_NOTE_CELLS_INDEXED:
                break
            for c_i, cell in enumerate(row):
                if cell is None:
                    continue
                s = str(cell).strip()
                if len(s) < 12 or parse_float(s) is not None or s in seen_notes:
                    continue
                seen_notes.add(s)
                note_cnt += 1
                chunks.append(s)
                # Substantive text note inside a table (e.g., notes column) is eligible as a quote & ambiguity check
                if " " in s and len(s) >= 24:
                    col_lbl = headers[c_i] if c_i < len(headers) else f"col_{c_i + 1}"
                    snap.curated_quotes.append(
                        QuoteRecord(source_file=source_file, location=f"row={r_i},col={col_lbl}", quote=s[:210], rank_score=2)
                    )
                    if len(snap.ambiguities) < 40:
                        for cat, pat, rat in AMBIGUITY_PATTERNS:
                            if pat.search(s):
                                snap.ambiguities.append(
                                    AmbiguityItem(
                                        category=cat,
                                        source_file=source_file,
                                        locator=f"{loc_tag}[row={r_i},col={col_lbl}]",
                                        snippet=s[:200],
                                        rationale=rat,
                                    )
                                )
                                break

        snap.verification_corpus[loc_tag] = "\n".join(chunks)

    def _dispatch_tabular_semantics(self, loc_tag: str, grid: GridRecord, snap: CorpusSnapshot) -> int:
        headers = grid.headers
        body = grid.body_rows
        num_set = set(grid.numeric_cols.keys())

        # 1. Paired multi-split benchmark (long or wide)
        fold_ci = next((i for i, h in enumerate(headers) if RE_FOLD_COL.match(h.strip())), None)
        model_ci = next((i for i, h in enumerate(headers) if RE_MODEL_COL.match(h.strip())), None)
        if fold_ci is not None and model_ci is not None:
            self._extract_long_paired(loc_tag, grid, fold_ci, model_ci, snap)
            return 0
        if fold_ci is not None and len(num_set) >= 2:
            self._extract_wide_paired(loc_tag, grid, fold_ci, snap)
            return 0

        # 2. Long-format multi-curve table (entity_id + optional batch/channel + x_axis + signal)
        ent_ci = next((i for i, h in enumerate(headers) if RE_ENTITY_COL.match(h.strip())), None)
        axis_ci = next(
            (i for i, h in enumerate(headers) if RE_AXIS_COL.match(h.strip()) and h in num_set and not re.match(r"^conc", h.strip(), re.I)),
            None,
        )
        if ent_ci is not None and axis_ci is not None and ent_ci != axis_ci:
            y_cands = [i for i, h in enumerate(headers) if i not in (ent_ci, axis_ci) and h in num_set and not RE_ID_OR_AXIS_SKIP.match(h)]
            if y_cands:
                y_ci = y_cands[0]
                tag_cols = [
                    i
                    for i, h in enumerate(headers)
                    if i not in (ent_ci, axis_ci, y_ci) and (RE_GROUP_COL.match(h.strip()) or RE_ENTITY_COL.match(h.strip())) and h not in num_set
                ]
                grouped: dict[str, tuple[list[tuple[float, float]], dict[str, str]]] = {}
                for row in body:
                    if max(ent_ci, axis_ci, y_ci) >= len(row):
                        continue
                    eid = str(row[ent_ci]).strip()
                    xv = parse_float(row[axis_ci])
                    yv = parse_float(row[y_ci])
                    if not eid or xv is None or yv is None:
                        continue
                    if eid not in grouped:
                        tags = {
                            headers[ti]: str(row[ti]).strip()
                            for ti in tag_cols
                            if ti < len(row) and row[ti] is not None and str(row[ti]).strip()
                        }
                        grouped[eid] = ([], tags)
                    grouped[eid][0].append((xv, yv))
                valid_groups = [(gid, pts, tgs) for gid, (pts, tgs) in grouped.items() if len(pts) >= 3]
                if valid_groups:
                    for gid, pts, tgs in valid_groups[:600]:
                        pts.sort(key=lambda item: item[0])
                        b_inf, c_inf = infer_batch_channel(gid)
                        b_val = next((v for k, v in tgs.items() if re.search(r"batch|lot|group|rack", k, re.I)), b_inf)
                        c_val = next((v for k, v in tgs.items() if re.search(r"chan|well|cell|sensor|lane", k, re.I)), c_inf)
                        snap.traces.append(
                            SignalTrace(
                                trace_id=gid,
                                source_file=grid.source_file,
                                locator=f"{loc_tag}[entity={gid},y={headers[y_ci]}]",
                                xs=[p[0] for p in pts],
                                ys=[p[1] for p in pts],
                                x_label=headers[axis_ci],
                                y_label=headers[y_ci],
                                batch=b_val,
                                channel=c_val,
                                tags=tgs,
                            )
                        )
                    return len(valid_groups[:600])

        # 3. Column-wise wide trajectories (monotonic x-axis + >= 2 signal columns)
        if axis_ci is not None and len(num_set) >= 2:
            x_vals = [v for _, v in grid.numeric_cols[headers[axis_ci]]]
            is_mono = len(x_vals) >= 4 and (
                all(x_vals[i + 1] >= x_vals[i] for i in range(len(x_vals) - 1))
                or all(x_vals[i + 1] <= x_vals[i] for i in range(len(x_vals) - 1))
            )
            y_cols = [i for i, h in enumerate(headers) if i != axis_ci and h in num_set]
            if is_mono and (len(y_cols) >= 2 or (len(y_cols) == 1 and len(x_vals) >= 6)):
                spawned = 0
                for y_ci in y_cols[:400]:
                    pairs = [
                        (xv, yv)
                        for r in body
                        if max(axis_ci, y_ci) < len(r)
                        and (xv := parse_float(r[axis_ci])) is not None
                        and (yv := parse_float(r[y_ci])) is not None
                    ]
                    if len(pairs) >= 3:
                        tid = headers[y_ci] if len(y_cols) > 1 else Path(grid.source_file).stem
                        b_val, c_val = infer_batch_channel(tid)
                        snap.traces.append(
                            SignalTrace(
                                trace_id=tid,
                                source_file=grid.source_file,
                                locator=f"{loc_tag}[col={headers[y_ci]}]",
                                xs=[p[0] for p in pairs],
                                ys=[p[1] for p in pairs],
                                x_label=headers[axis_ci],
                                y_label=headers[y_ci],
                                batch=b_val,
                                channel=c_val,
                            )
                        )
                        spawned += 1
                if spawned > 0:
                    return spawned

        # 4. Row-wise wide trajectories (e.g., sample_id, batch, channel, t_0, t_1, ..., t_79)
        seq_cols = [i for i, h in enumerate(headers) if h in num_set and RE_SEQ_POINT.match(h)]
        non_id_nums = [i for i, h in enumerate(headers) if h in num_set and not RE_ID_OR_AXIS_SKIP.match(h)]
        row_cols = seq_cols if len(seq_cols) >= 6 else (non_id_nums if (ent_ci is not None and len(non_id_nums) >= 6 and axis_ci is None) else [])
        if row_cols and len(body) >= 3:
            b_col = next((i for i, h in enumerate(headers) if i not in row_cols and RE_GROUP_COL.match(h.strip())), None)
            c_col = next((i for i, h in enumerate(headers) if i not in row_cols and re.search(r"chan|well|sensor|lane", h, re.I)), None)
            parsed_x = []
            for ci in row_cols:
                m = RE_SEQ_POINT.match(headers[ci])
                parsed_x.append(float(m.group(1)) if m else float(len(parsed_x)))
            use_px = len(parsed_x) == len(row_cols) and all(parsed_x[k + 1] > parsed_x[k] for k in range(len(parsed_x) - 1))
            base_x = parsed_x if use_px else [float(k) for k in range(len(row_cols))]
            spawned = 0
            for r_no, r in enumerate(body[:600], start=grid.header_row + 2):
                xs_r, ys_r = [], []
                for xv, ci in zip(base_x, row_cols):
                    if ci < len(r) and (yv := parse_float(r[ci])) is not None:
                        xs_r.append(xv)
                        ys_r.append(yv)
                if len(ys_r) < 4:
                    continue
                tid = (
                    str(r[ent_ci]).strip()
                    if (ent_ci is not None and ent_ci < len(r) and str(r[ent_ci]).strip())
                    else f"{Path(grid.source_file).stem}_R{r_no:03d}"
                )
                b_inf, c_inf = infer_batch_channel(tid)
                b_val = str(r[b_col]).strip() if (b_col is not None and b_col < len(r) and str(r[b_col]).strip()) else b_inf
                c_val = str(r[c_col]).strip() if (c_col is not None and c_col < len(r) and str(r[c_col]).strip()) else c_inf
                snap.traces.append(
                    SignalTrace(
                        trace_id=tid,
                        source_file=grid.source_file,
                        locator=f"{loc_tag}[row={r_no},id={tid}]",
                        xs=xs_r,
                        ys=ys_r,
                        batch=b_val,
                        channel=c_val,
                    )
                )
                spawned += 1
            if spawned >= 3:
                return spawned

        # 5. Unpaired two/multi-group statistical comparison table (skip ID/axis columns!)
        grp_ci = next((i for i, h in enumerate(headers) if RE_GROUP_COL.match(h.strip()) and h not in num_set), None)
        if grp_ci is not None and len(snap.group_studies) < MAX_GROUP_STUDIES_TOTAL:
            m_cands = [
                (ci, h)
                for ci, h in enumerate(headers)
                if ci != grp_ci and h in num_set and not RE_ID_OR_AXIS_SKIP.match(h) and not RE_AXIS_COL.match(h)
            ][:MAX_GROUP_METRICS_PER_GRID]
            added_here = 0
            for ci, h in m_cands:
                if added_here >= MAX_GROUP_PAIRS_PER_GRID or len(snap.group_studies) >= MAX_GROUP_STUDIES_TOTAL:
                    break
                buckets: dict[str, list[float]] = defaultdict(list)
                for r in body:
                    if max(grp_ci, ci) < len(r):
                        g = str(r[grp_ci]).strip()
                        fv = parse_float(r[ci])
                        if g and fv is not None:
                            buckets[g].append(fv)
                valid_grps = [(g, vals) for g, vals in sorted(buckets.items()) if len(vals) >= 3]
                if 2 <= len(valid_grps) <= 5:
                    ga, va = valid_grps[0]
                    for gb, vb in valid_grps[1:]:
                        if added_here >= MAX_GROUP_PAIRS_PER_GRID or len(snap.group_studies) >= MAX_GROUP_STUDIES_TOTAL:
                            break
                        snap.group_studies.append(
                            GroupSplitTable(
                                study_id=f"{loc_tag}:{h}:{ga}_vs_{gb}",
                                source_file=grid.source_file,
                                locator=f"{loc_tag}[group={headers[grp_ci]},metric={h}]",
                                group_a=ga,
                                group_b=gb,
                                metric_name=h,
                                values_a=va,
                                values_b=vb,
                            )
                        )
                        added_here += 1
        return 0

    def _extract_wide_paired(self, loc_tag: str, grid: GridRecord, fold_ci: int, snap: CorpusSnapshot) -> None:
        headers = grid.headers
        m_cols = [i for i, h in enumerate(headers) if i != fold_ci and h in grid.numeric_cols]
        if len(m_cols) < 2:
            return
        sfx_map: dict[str, list[int]] = defaultdict(list)
        for ci in m_cols:
            parts = headers[ci].rsplit("_", 1)
            sfx = parts[1].lower() if len(parts) == 2 else "metric"
            sfx_map[sfx].append(ci)

        pairs: list[tuple[int, int, str]] = [
            (idxs[0], idxs[1], sfx) for sfx, idxs in sfx_map.items() if len(idxs) >= 2
        ]
        if not pairs:
            pairs = [(m_cols[0], m_cols[1], "primary_metric")]

        for ia, ib, m_lbl in pairs:
            sids, va, vb = [], [], []
            for r_no, r in enumerate(grid.body_rows, start=grid.header_row + 2):
                if max(fold_ci, ia, ib) < len(r):
                    fa, fb = parse_float(r[ia]), parse_float(r[ib])
                    if fa is not None and fb is not None:
                        sids.append(str(r[fold_ci]).strip() or f"split_{r_no}")
                        va.append(fa)
                        vb.append(fb)
            if len(va) >= 3:
                snap.paired_studies.append(
                    PairedSplitTable(
                        study_id=f"{loc_tag}:{headers[ia]}_vs_{headers[ib]}",
                        source_file=grid.source_file,
                        locator=f"{loc_tag}[{headers[ia]} vs {headers[ib]}]",
                        split_ids=sids,
                        estimator_a=headers[ia],
                        estimator_b=headers[ib],
                        metric_name=m_lbl,
                        values_a=va,
                        values_b=vb,
                    )
                )

    def _extract_long_paired(
        self, loc_tag: str, grid: GridRecord, fold_ci: int, model_ci: int, snap: CorpusSnapshot
    ) -> None:
        headers = grid.headers
        val_cols = [i for i, h in enumerate(headers) if i not in (fold_ci, model_ci) and h in grid.numeric_cols]
        for vi in val_cols:
            m_name = headers[vi]
            table: dict[str, dict[str, float]] = defaultdict(dict)
            models: list[str] = []
            for r in grid.body_rows:
                if max(fold_ci, model_ci, vi) < len(r):
                    sp = str(r[fold_ci]).strip()
                    md = str(r[model_ci]).strip()
                    fv = parse_float(r[vi])
                    if sp and md and fv is not None:
                        table[sp][md] = fv
                        if md not in models:
                            models.append(md)
            if len(models) >= 2:
                ma, mb = models[0], models[1]
                sids, va, vb = [], [], []
                for sp in sorted(table.keys()):
                    if ma in table[sp] and mb in table[sp]:
                        sids.append(sp)
                        va.append(table[sp][ma])
                        vb.append(table[sp][mb])
                if len(va) >= 3:
                    snap.paired_studies.append(
                        PairedSplitTable(
                            study_id=f"{loc_tag}:{m_name}:{ma}_vs_{mb}",
                            source_file=grid.source_file,
                            locator=f"{loc_tag}[metric={m_name},{ma} vs {mb}]",
                            split_ids=sids,
                            estimator_a=ma,
                            estimator_b=mb,
                            metric_name=m_name,
                            values_a=va,
                            values_b=vb,
                        )
                    )

    @staticmethod
    def _detect_cross_source_unit_conflicts(snap: CorpusSnapshot) -> None:
        all_units = {u for ulist in snap.units_by_source.values() for u in ulist}
        for set_a, set_b, msg in UNIT_CONFLICT_PAIRS:
            if (all_units & set_a) and (all_units & set_b):
                srcs = [src for src, ul in snap.units_by_source.items() if set(ul) & (set_a | set_b)]
                snap.ambiguities.insert(
                    0,
                    AmbiguityItem(
                        category="unit",
                        source_file=srcs[0] if srcs else "corpus",
                        locator=", ".join(srcs[:4]),
                        snippet=f"{msg} (sources: {', '.join(srcs[:4])}).",
                        rationale="Conflicting physical units across sheets/files must not be silently coerced or pooled.",
                    ),
                )

    @staticmethod
    def _rank_curated_quotes(snap: CorpusSnapshot) -> None:
        kw = re.compile(
            r"(?:outlier|anomal|threshold|limit|unit|mg/mL|ug/mL|mAh|LMH|assay|dissolution|bending|"
            r"saturation|clamp|ceiling|split|paired|wilcoxon|control|replicate|calibrat|ambigu|overlapping|"
            r"异常|阈值|单位|对照|重复|拟合|趋势|饱和|量程)",
            re.I,
        )
        dedup: list[QuoteRecord] = []
        seen: set[str] = set()
        for q in snap.curated_quotes:
            low = q.quote.lower()
            if low in seen or q.source_file == "case.json":
                continue
            # Reject raw CSV data rows from curated quotes
            if re.match(r"^[+-]?\d+(?:\.\d+)?(?:,[+-]?\d+(?:\.\d+)?){2,}$", q.quote.replace(" ", "")):
                continue
            seen.add(low)
            score = q.rank_score * 3 + len(kw.findall(q.quote)) * 2 + (2 if re.search(r"\d", q.quote) else 0)
            q.rank_score = score
            dedup.append(q)
        dedup.sort(key=lambda r: (-r.rank_score, r.source_file, r.location))
        snap.curated_quotes = dedup[:16]
