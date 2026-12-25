"""Clean-room multimodal experimental data loader with strict ImportError-guarded optional decoders."""
from __future__ import annotations

import csv
import io
import json
import math
import re
import struct
import sys
import warnings
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True

UNIT_PATTERN = re.compile(
    r"(?<![A-Za-z])(mAh/g|mAh|mg/mL|ug/mL|µg/mL|ng/mL|g/L|mmol/L|mol/L|mM|uM|µM|"
    r"kN|MPa|GPa|kPa|Pa|mm|cm|um|µm|nm|degC|°C|mAU|AU|kHz|Hz|mV|mA|uA|µA|pct|%|hr|min|sec)(?![A-Za-z])"
)
FOLD_COLUMN_RX = re.compile(r"^(?:split|fold|cv_?fold|cv_?split|seed|partition|repeat)(?:_?(?:id|idx|num|no))?$", re.I)
SERIES_KEY_RX = re.compile(
    r"^(?:cell|trace|curve|specimen|sample|batch|lot|channel|well|run|trial|series|group|unit)(?:_?(?:id|name|code))?$",
    re.I,
)
AXIS_COLUMN_RX = re.compile(
    r"^(?:cycle|time|t_?s|t_?min|hour|day|step|index|disp|displacement|deflection|strain|stroke|extension|rt|retention|wavelength|x)(?:_|\(|$)",
    re.I,
)
JUDGE_FILE_RX = re.compile(r"(?:^|/)(?:judge|rubric|grader|eval_prompt|scoring_guide)[^/]*$", re.I)
CEILING_HINT_RX = re.compile(
    r"(?:ceiling|clamp|saturation|full[_ ]?scale|upper[_ ]?limit|max[_ ]?range|adc[_ ]?cap|load[_ ]?cell[_ ]?max)[^\d\-]{0,28}(\d+(?:\.\d+)?)",
    re.I,
)
IGNORE_FILENAMES = {"desktop.ini", "thumbs.db", ".ds_store"}


def parse_finite_number(raw_val: Any) -> Optional[float]:
    """Convert numeric scalar or clean numeric string to finite float, else None."""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, (int, float)):
        num = float(raw_val)
        return num if math.isfinite(num) else None
    text = str(raw_val).strip().replace(",", "")
    if not text or text.lower() in {"na", "n/a", "nan", "null", "none", "-", "--", "inf", "-inf"}:
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


@dataclass
class SourceSeries:
    """Raw paired (x, y) experimental trajectory decoded from CSV, XLSX, JSON, or MAT."""

    series_id: str
    origin: str
    xs: List[float]
    ys: List[float]
    x_label: str = "index"
    y_label: str = "signal"
    group_tags: Dict[str, str] = field(default_factory=dict)


@dataclass
class TabularDataset:
    """Normalized rectangular table (from CSV, TSV, XLSX sheet, or inline JSON readings)."""

    origin: str
    sheet_name: str
    headers: List[str]
    rows: List[List[Any]]
    role: str
    numeric_columns: List[str] = field(default_factory=list)
    units_by_column: Dict[str, List[str]] = field(default_factory=dict)
    nonempty_row_count: int = 0


@dataclass
class SheetProfile:
    """Compact metadata record for workbook and table inventory."""

    origin: str
    sheet_name: str
    role: str
    nonempty_rows: int
    column_count: int
    numeric_columns: List[str]
    units_detected: Dict[str, List[str]]
    traces_spawned: int = 0
    flagged_cells: int = 0


@dataclass
class MatlabRecord:
    """Summary of decoded MATLAB archive contents."""

    origin: str
    decoder_used: str
    variables: List[Dict[str, Any]]
    traces_spawned: int
    has_embedded_units: bool = False


@dataclass
class QuoteCandidate:
    """Verbatim source excerpt tied to exact file and page/line/row coordinates."""

    source: str
    location: str
    quote: str
    priority: int = 0


@dataclass
class DatasetBundle:
    """Complete multi-format ingestion container passed to SignalAnalysisEngine."""

    case_id: str
    input_state: str
    output_contract: Dict[str, Any] = field(default_factory=dict)
    case_metadata: Dict[str, Any] = field(default_factory=dict)
    declared_thresholds: Dict[str, float] = field(default_factory=dict)
    task_brief: str = ""
    discovered_files: List[str] = field(default_factory=list)
    segregated_judge_files: List[str] = field(default_factory=list)
    primary_numeric_sources: int = 0
    series_list: List[SourceSeries] = field(default_factory=list)
    tables: List[TabularDataset] = field(default_factory=list)
    sheet_profiles: List[SheetProfile] = field(default_factory=list)
    matlab_records: List[MatlabRecord] = field(default_factory=list)
    text_corpus: Dict[str, str] = field(default_factory=dict)
    quote_pool: List[QuoteCandidate] = field(default_factory=list)
    units_inventory: Dict[str, List[str]] = field(default_factory=dict)
    ambiguities: List[str] = field(default_factory=list)
    ceiling_hints: List[Dict[str, Any]] = field(default_factory=list)
    loader_notes: List[str] = field(default_factory=list)


class _StdlibXlsxFallback:
    """Pure-stdlib ZIP + XML reader for .xlsx workbooks when openpyxl is unavailable."""

    MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

    @classmethod
    def _col_index(cls, cell_ref: str) -> int:
        letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
        idx = 0
        for ch in letters:
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
        return max(0, idx - 1)

    @classmethod
    def read_sheets(cls, xlsx_path: Path) -> List[Tuple[str, List[List[Any]]]]:
        sheets: List[Tuple[str, List[List[Any]]]] = []
        with zipfile.ZipFile(xlsx_path, "r") as zf:
            names = set(zf.namelist())
            shared_strings: List[str] = []
            if "xl/sharedStrings.xml" in names:
                root_ss = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in root_ss.findall(f"{cls.MAIN_NS}si"):
                    parts = [t.text or "" for t in si.iter(f"{cls.MAIN_NS}t")]
                    shared_strings.append("".join(parts))

            rel_map: Dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                for rel in rel_root:
                    rid = rel.attrib.get("Id", "")
                    tgt = rel.attrib.get("Target", "").lstrip("/")
                    if rid and tgt:
                        rel_map[rid] = tgt if tgt.startswith("xl/") else f"xl/{tgt}"

            sheet_targets: List[Tuple[str, str]] = []
            if "xl/workbook.xml" in names:
                wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
                for sh in wb_root.iter(f"{cls.MAIN_NS}sheet"):
                    sname = sh.attrib.get("name", "Sheet")
                    rid = sh.attrib.get(f"{cls.REL_NS}id", "")
                    target = rel_map.get(rid, "")
                    if target in names:
                        sheet_targets.append((sname, target))

            for sname, target in sheet_targets:
                sh_root = ET.fromstring(zf.read(target))
                grid: List[List[Any]] = []
                for row_el in sh_root.iter(f"{cls.MAIN_NS}row"):
                    row_vals: Dict[int, Any] = {}
                    for c_el in row_el.findall(f"{cls.MAIN_NS}c"):
                        ci = cls._col_index(c_el.attrib.get("r", "A1"))
                        ctype = c_el.attrib.get("t", "")
                        if ctype == "inlineStr":
                            val = "".join(t.text or "" for t in c_el.iter(f"{cls.MAIN_NS}t"))
                        else:
                            v_el = c_el.find(f"{cls.MAIN_NS}v")
                            raw = v_el.text if v_el is not None else None
                            if raw is None:
                                val = None
                            elif ctype == "s":
                                s_idx = int(raw)
                                val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else raw
                            else:
                                val = raw
                        row_vals[ci] = val
                    if row_vals:
                        width = max(row_vals.keys()) + 1
                        grid.append([row_vals.get(i) for i in range(width)])
                sheets.append((sname, grid))
        return sheets


class FormatDecoderRegistry:
    """Extensible multi-format ingestion registry for scientific experimental workspaces."""

    def __init__(self) -> None:
        self._handlers: Dict[str, Callable[[Path, str, DatasetBundle], None]] = {
            ".csv": self._ingest_delimited,
            ".tsv": self._ingest_delimited,
            ".xlsx": self._ingest_workbook,
            ".xlsm": self._ingest_workbook,
            ".mat": self._ingest_matlab,
            ".pdf": self._ingest_pdf,
            ".json": self._ingest_json_file,
            ".md": self._ingest_prose_or_script,
            ".txt": self._ingest_prose_or_script,
            ".m": self._ingest_prose_or_script,
            ".log": self._ingest_prose_or_script,
            ".yaml": self._ingest_prose_or_script,
            ".yml": self._ingest_prose_or_script,
        }

    def load_workspace(self, input_target: Path) -> DatasetBundle:
        """Load either a directory (/input) or a single case.json file path cleanly."""
        target = Path(input_target)
        if not target.exists():
            return DatasetBundle(
                case_id="missing-input-case",
                input_state="missing_input",
                loader_notes=[f"Input target does not exist: {target.name}"],
            )

        if target.is_file():
            input_dir = target.parent
            case_file = target
            candidates = [target]
            # Include sibling data files only when case.json lives in a dedicated case directory
            for sibling in sorted(input_dir.iterdir()):
                if sibling.is_file() and sibling != target and sibling.name.lower() not in IGNORE_FILENAMES and not sibling.name.startswith("."):
                    if sibling.suffix.lower() in self._handlers:
                        candidates.append(sibling)
        else:
            input_dir = target
            case_file = input_dir / "case.json"
            candidates = [
                p
                for p in sorted(input_dir.rglob("*"))
                if p.is_file() and not p.name.startswith(".") and p.name.lower() not in IGNORE_FILENAMES
            ]

        case_doc: Dict[str, Any] = {}
        notes: List[str] = []
        if case_file.is_file():
            raw_text = case_file.read_text(encoding="utf-8-sig", errors="replace").strip()
            if raw_text:
                try:
                    parsed = json.loads(raw_text)
                    if isinstance(parsed, dict):
                        case_doc = parsed
                    else:
                        notes.append("case.json top-level payload is not a JSON object.")
                except json.JSONDecodeError as exc:
                    notes.append(f"case.json parse warning: {exc}")

        if not candidates or (len(candidates) == 1 and candidates[0] == case_file and not case_doc):
            cid = str(case_doc.get("case_id") or "empty-input-case")
            return DatasetBundle(
                case_id=cid,
                input_state="empty_input",
                loader_notes=notes or ["No experimental inputs or populated case.json detected."],
            )

        case_id = str(case_doc.get("case_id") or case_doc.get("id") or input_dir.name or "experimental-case").strip()
        raw_contract = case_doc.get("output_contract")
        contract = dict(raw_contract) if isinstance(raw_contract, dict) else {}

        thresholds: Dict[str, float] = {}
        raw_thr = case_doc.get("thresholds")
        if isinstance(raw_thr, dict):
            for tk, tv in raw_thr.items():
                fv = parse_finite_number(tv)
                if fv is not None:
                    thresholds[str(tk)] = fv

        bundle = DatasetBundle(
            case_id=case_id,
            input_state="ok",
            output_contract=contract,
            case_metadata={
                k: v
                for k, v in case_doc.items()
                if k in {"title", "metadata", "instrument", "controls", "task_instruction", "notes"}
            },
            declared_thresholds=thresholds,
            loader_notes=notes,
        )

        if case_doc:
            self._ingest_inline_case_readings(case_doc, bundle)

        for fpath in candidates:
            rel = fpath.relative_to(input_dir).as_posix() if fpath.is_relative_to(input_dir) else fpath.name
            bundle.discovered_files.append(rel)
            if JUDGE_FILE_RX.search(rel):
                bundle.segregated_judge_files.append(rel)
                bundle.loader_notes.append(f"Segregated auxiliary evaluation file from experimental readings: {rel}")
                continue
            handler = self._handlers.get(fpath.suffix.lower())
            if handler is not None:
                handler(fpath, rel, bundle)

        if not bundle.task_brief:
            bundle.task_brief = normalize_whitespace(
                str(case_doc.get("task_instruction") or case_doc.get("title") or "")
            )[:900]

        self._check_cross_source_unit_conflicts(bundle)
        self._rank_and_trim_quotes(bundle)
        return bundle

    def _harvest_text_signals(self, rel: str, text: str, bundle: DatasetBundle, loc_prefix: str = "L") -> None:
        units = sorted(set(UNIT_PATTERN.findall(text)))
        if units:
            bundle.units_inventory[rel] = units[:16]
        for hit in CEILING_HINT_RX.finditer(text):
            val = parse_finite_number(hit.group(1))
            if val is not None:
                snippet = normalize_whitespace(text[max(0, hit.start() - 20) : min(len(text), hit.end() + 30)])
                bundle.ceiling_hints.append({"source": rel, "value": val, "context": snippet})
        for idx, line in enumerate(text.splitlines(), start=1):
            clean = normalize_whitespace(line).lstrip("-*•# ").strip()
            if 22 <= len(clean) <= 230 and not clean.startswith(("{", "}", "[", "]")):
                bundle.quote_pool.append(QuoteCandidate(source=rel, location=f"{loc_prefix}{idx}", quote=clean))

    def _ingest_prose_or_script(self, fpath: Path, rel: str, bundle: DatasetBundle) -> None:
        text = fpath.read_text(encoding="utf-8-sig", errors="replace")
        if not text.strip():
            return
        # Check if a .txt file is actually a numeric 2-column trace file (common in 197-trace directories!)
        if fpath.suffix.lower() == ".txt":
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if len(lines) >= 5:
                sample_pairs: List[Tuple[float, float]] = []
                for ln in lines[:10]:
                    toks = re.split(r"[\s,;]+", ln)
                    if len(toks) >= 2:
                        fx, fy = parse_finite_number(toks[0]), parse_finite_number(toks[1])
                        if fx is not None and fy is not None:
                            sample_pairs.append((fx, fy))
                if len(sample_pairs) >= 5:
                    xs, ys = [], []
                    for ln in lines:
                        toks = re.split(r"[\s,;]+", ln)
                        if len(toks) >= 2:
                            fx, fy = parse_finite_number(toks[0]), parse_finite_number(toks[1])
                            if fx is not None and fy is not None:
                                xs.append(fx)
                                ys.append(fy)
                    if len(xs) >= 3:
                        bundle.series_list.append(SourceSeries(series_id=fpath.stem, origin=rel, xs=xs, ys=ys))
                        bundle.primary_numeric_sources += 1
                        bundle.ambiguities.append(f"{rel}: headerless raw numeric trace lacks explicit axis units.")
                        return

        bundle.text_corpus[rel] = text
        if fpath.name.lower() == "task.md":
            bundle.task_brief = normalize_whitespace(text)[:900]
        self._harvest_text_signals(rel, text, bundle)

    def _ingest_pdf(self, fpath: Path, rel: str, bundle: DatasetBundle) -> None:
        pages: List[Tuple[str, str]] = []
        stderr_sink = io.StringIO()
        fitz_mod: Any = None
        pypdf_reader_cls: Any = None

        try:
            import fitz as _fitz  # type: ignore

            fitz_mod = _fitz
        except ImportError:
            fitz_mod = None

        if fitz_mod is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                old_err = sys.stderr
                sys.stderr = stderr_sink
                try:
                    if hasattr(fitz_mod, "TOOLS") and hasattr(fitz_mod.TOOLS, "mupdf_display_errors"):
                        fitz_mod.TOOLS.mupdf_display_errors(False)
                    with fitz_mod.open(str(fpath)) as doc:
                        for pno, page in enumerate(doc, start=1):
                            ptxt = (page.get_text("text") or "").strip()
                            if ptxt:
                                pages.append((f"p.{pno}", ptxt))
                except Exception as exc:
                    bundle.loader_notes.append(f"PyMuPDF fallback notice for {rel}: {exc}")
                finally:
                    sys.stderr = old_err

        if not pages:
            try:
                from pypdf import PdfReader as _PdfReader  # type: ignore

                pypdf_reader_cls = _PdfReader
            except ImportError:
                pypdf_reader_cls = None
            if pypdf_reader_cls is not None:
                try:
                    reader = pypdf_reader_cls(str(fpath))
                    for pno, page in enumerate(reader.pages, start=1):
                        ptxt = (page.extract_text() or "").strip()
                        if ptxt:
                            pages.append((f"p.{pno}", ptxt))
                except Exception as exc:
                    bundle.loader_notes.append(f"pypdf read notice for {rel}: {exc}")

        if not pages:
            bundle.ambiguities.append(f"{rel}: PDF text could not be extracted (parser unavailable or image-only PDF).")
            return

        full_text = "\n\n".join(body for _, body in pages)
        bundle.text_corpus[rel] = full_text
        units = sorted(set(UNIT_PATTERN.findall(full_text)))
        if units:
            bundle.units_inventory[rel] = units[:16]
        for hit in CEILING_HINT_RX.finditer(full_text):
            val = parse_finite_number(hit.group(1))
            if val is not None:
                snippet = normalize_whitespace(full_text[max(0, hit.start() - 20) : min(len(full_text), hit.end() + 30)])
                bundle.ceiling_hints.append({"source": rel, "value": val, "context": snippet})
        for ploc, pbody in pages:
            for sent in re.split(r"(?<=[.。!?])\s+|\n+", pbody):
                clean = normalize_whitespace(sent).lstrip("-*• ").strip()
                if 24 <= len(clean) <= 230:
                    bundle.quote_pool.append(QuoteCandidate(source=rel, location=ploc, quote=clean, priority=4))

    def _ingest_inline_case_readings(self, case_doc: Dict[str, Any], bundle: DatasetBundle) -> None:
        raw_rows = None
        source_key = ""
        for key in ("readings", "measurements", "observations", "data", "rows", "records"):
            cand = case_doc.get(key)
            if isinstance(cand, list) and len(cand) >= 2:
                raw_rows = cand
                source_key = key
                break
        if raw_rows is None:
            return
        headers: List[str] = []
        body: List[List[Any]] = []
        if isinstance(raw_rows[0], dict):
            seen: List[str] = []
            for item in raw_rows:
                if isinstance(item, dict):
                    for k in item.keys():
                        if str(k) not in seen:
                            seen.append(str(k))
            headers = seen
            body = [[item.get(h) if isinstance(item, dict) else None for h in headers] for item in raw_rows]
        elif isinstance(raw_rows[0], list) and len(raw_rows) >= 3:
            headers = [str(c).strip() or f"col_{i+1}" for i, c in enumerate(raw_rows[0])]
            body = [list(r) for r in raw_rows[1:] if isinstance(r, list)]
        if headers and body:
            self._register_table("case.json", source_key, headers, body, bundle)

    def _ingest_json_file(self, fpath: Path, rel: str, bundle: DatasetBundle) -> None:
        raw_txt = fpath.read_text(encoding="utf-8-sig", errors="replace")
        if not raw_txt.strip():
            return
        bundle.text_corpus[rel] = raw_txt
        if rel == "case.json":
            return
        try:
            obj = json.loads(raw_txt)
        except json.JSONDecodeError:
            return
        if isinstance(obj, list) and len(obj) >= 2 and isinstance(obj[0], dict):
            headers = list(obj[0].keys())
            rows = [[row.get(h) for h in headers] for row in obj if isinstance(row, dict)]
            self._register_table(rel, "records", [str(h) for h in headers], rows, bundle)
        elif isinstance(obj, dict):
            for key, val in obj.items():
                if isinstance(val, list) and len(val) >= 2 and isinstance(val[0], dict):
                    headers = [str(h) for h in val[0].keys()]
                    rows = [[row.get(h) for h in headers] for row in val if isinstance(row, dict)]
                    self._register_table(rel, str(key), headers, rows, bundle)

    def _ingest_delimited(self, fpath: Path, rel: str, bundle: DatasetBundle) -> None:
        raw_txt = fpath.read_text(encoding="utf-8-sig", errors="replace")
        if not raw_txt.strip():
            return
        delim = "\t" if fpath.suffix.lower() == ".tsv" else ","
        rows = [r for r in csv.reader(io.StringIO(raw_txt), delimiter=delim) if any(c.strip() for c in r)]
        if not rows:
            return
        # Detect headerless 2-column numeric curve file
        if len(rows[0]) >= 2 and parse_finite_number(rows[0][0]) is not None and parse_finite_number(rows[0][1]) is not None:
            xs, ys = [], []
            for row in rows:
                if len(row) >= 2:
                    fx, fy = parse_finite_number(row[0]), parse_finite_number(row[1])
                    if fx is not None and fy is not None:
                        xs.append(fx)
                        ys.append(fy)
            if len(xs) >= 2:
                bundle.series_list.append(SourceSeries(series_id=fpath.stem, origin=rel, xs=xs, ys=ys))
                bundle.primary_numeric_sources += 1
                return
        headers = [c.strip() or f"col_{i+1}" for i, c in enumerate(rows[0])]
        self._register_table(rel, "", headers, rows[1:], bundle)
        if len(raw_txt) <= 18000:
            bundle.text_corpus[rel] = raw_txt

    def _ingest_workbook(self, fpath: Path, rel: str, bundle: DatasetBundle) -> None:
        sheets_raw: List[Tuple[str, List[List[Any]]]] = []
        openpyxl_mod: Any = None
        try:
            import openpyxl as _openpyxl  # type: ignore

            openpyxl_mod = _openpyxl
        except ImportError:
            openpyxl_mod = None

        if openpyxl_mod is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    wb = openpyxl_mod.load_workbook(str(fpath), data_only=True, read_only=True)
                    try:
                        for sname in wb.sheetnames:
                            ws = wb[sname]
                            rows = [list(r) for r in ws.iter_rows(values_only=True)]
                            sheets_raw.append((sname, rows))
                    finally:
                        wb.close()
                except Exception as exc:
                    bundle.loader_notes.append(f"openpyxl warning for {rel}, trying stdlib fallback: {exc}")

        if not sheets_raw:
            try:
                sheets_raw = _StdlibXlsxFallback.read_sheets(fpath)
            except Exception as exc:
                bundle.loader_notes.append(f"Workbook read failed for {rel}: {exc}")
                return

        for sname, raw_rows in sheets_raw:
            hdr_idx = self._find_header_row(raw_rows)
            if hdr_idx is None:
                bundle.sheet_profiles.append(
                    SheetProfile(
                        origin=rel,
                        sheet_name=sname,
                        role="empty_sheet",
                        nonempty_rows=0,
                        column_count=0,
                        numeric_columns=[],
                        units_detected={},
                    )
                )
                continue
            hdr_row = raw_rows[hdr_idx]
            headers = [
                str(cell).strip() if (cell is not None and str(cell).strip()) else f"col_{j+1}"
                for j, cell in enumerate(hdr_row)
            ]
            body = raw_rows[hdr_idx + 1 :]
            profile = self._register_table(rel, sname, headers, body, bundle)
            if profile.role == "metadata_or_legend":
                lines = []
                for r_i, row in enumerate(raw_rows[:30], start=1):
                    joined = normalize_whitespace(" | ".join(str(c).strip() for c in row if c is not None and str(c).strip()))
                    if len(joined) >= 12:
                        lines.append(joined)
                        bundle.quote_pool.append(QuoteCandidate(source=f"{rel}::{sname}", location=f"row-{r_i}", quote=joined[:220], priority=2))
                if lines:
                    meta_blob = "\n".join(lines)
                    bundle.text_corpus[f"{rel}::{sname}"] = meta_blob
                    units = sorted(set(UNIT_PATTERN.findall(meta_blob)))
                    if units:
                        bundle.units_inventory[f"{rel}::{sname}"] = units

    @staticmethod
    def _find_header_row(raw_rows: Sequence[Sequence[Any]]) -> Optional[int]:
        nonempty_indices = [
            idx for idx, row in enumerate(raw_rows[:12]) if any(c is not None and str(c).strip() != "" for c in row)
        ]
        if not nonempty_indices:
            return None
        # Prefer the first non-empty row with >= 2 populated string labels when followed by data rows
        for idx in nonempty_indices:
            populated = [str(c).strip() for c in raw_rows[idx] if c is not None and str(c).strip() != ""]
            if len(populated) >= 2 and any(parse_finite_number(v) is None for v in populated):
                return idx
        return nonempty_indices[0]

    def _register_table(
        self,
        origin: str,
        sheet_name: str,
        headers: List[str],
        body_rows: List[List[Any]],
        bundle: DatasetBundle,
    ) -> SheetProfile:
        loc_id = f"{origin}::{sheet_name}" if sheet_name else origin
        ncols = len(headers)
        col_valid: Dict[int, List[Tuple[int, float]]] = {i: [] for i in range(ncols)}
        nonempty = 0

        for r_i, row in enumerate(body_rows, start=2):
            if any(c is not None and str(c).strip() != "" for c in row):
                nonempty += 1
            for c_i in range(min(ncols, len(row))):
                fv = parse_finite_number(row[c_i])
                if fv is not None:
                    col_valid[c_i].append((r_i, fv))

        numeric_indices = [c_i for c_i, pts in col_valid.items() if len(pts) >= 2]
        max_pts = max((len(pts) for pts in col_valid.values()), default=0)

        if numeric_indices and max_pts >= 2:
            role = "primary_numeric_table"
            bundle.primary_numeric_sources += 1
        elif nonempty >= 1 or any(h and not h.startswith("col_") for h in headers):
            role = "metadata_or_legend"
        else:
            role = "empty_sheet"

        units_by_col: Dict[str, List[str]] = {}
        for c_i in numeric_indices:
            col_name = headers[c_i]
            found_u = sorted(set(UNIT_PATTERN.findall(col_name)))
            if found_u:
                units_by_col[col_name] = found_u
            elif role == "primary_numeric_table" and not FOLD_COLUMN_RX.match(col_name) and not SERIES_KEY_RX.match(col_name):
                if col_name.lower() not in {"index", "row", "id", "sample_no", "no", "n", "cycle", "step", "run", "replicate"}:
                    bundle.ambiguities.append(f"{loc_id}: column '{col_name}' carries numeric values without an explicit header unit.")

        if units_by_col:
            bundle.units_inventory[loc_id] = sorted({u for ulist in units_by_col.values() for u in ulist})

        table_obj = TabularDataset(
            origin=origin,
            sheet_name=sheet_name or "main",
            headers=headers,
            rows=body_rows,
            role=role,
            numeric_columns=[headers[i] for i in numeric_indices],
            units_by_column=units_by_col,
            nonempty_row_count=nonempty,
        )
        bundle.tables.append(table_obj)

        # Spawn multi-curve series if table is long-format grouped or wide-format multi-trace
        spawned = 0
        if role == "primary_numeric_table":
            has_fold = any(FOLD_COLUMN_RX.match(h.strip()) for h in headers)
            if not has_fold:
                spawned = self._extract_series_from_table(table_obj, col_valid, numeric_indices, bundle)

        profile = SheetProfile(
            origin=origin,
            sheet_name=sheet_name or "main",
            role=role,
            nonempty_rows=nonempty,
            column_count=ncols,
            numeric_columns=[headers[i] for i in numeric_indices[:12]],
            units_detected=units_by_col,
            traces_spawned=spawned,
        )
        bundle.sheet_profiles.append(profile)
        return profile

    def _extract_series_from_table(
        self,
        table: TabularDataset,
        col_valid: Dict[int, List[Tuple[int, float]]],
        numeric_indices: List[int],
        bundle: DatasetBundle,
    ) -> int:
        loc_id = f"{table.origin}::{table.sheet_name}" if table.sheet_name != "main" else table.origin
        headers = table.headers
        key_cols = [i for i, h in enumerate(headers) if SERIES_KEY_RX.match(h.strip())]
        axis_cols = [i for i, h in enumerate(headers) if AXIS_COLUMN_RX.match(h.strip()) and i in numeric_indices]

        # Long format: explicit entity/batch/cell/trace ID column + axis + value
        if key_cols:
            id_ci = key_cols[0]
            aux_tag_cols = [i for i in key_cols[1:] if i not in numeric_indices]
            non_key_nums = [i for i in numeric_indices if i != id_ci]
            if not non_key_nums:
                return 0
            x_ci = axis_cols[0] if (axis_cols and axis_cols[0] != id_ci) else (non_key_nums[0] if len(non_key_nums) >= 2 else None)
            y_candidates = [i for i in non_key_nums if i != x_ci]
            if not y_candidates:
                return 0
            y_ci = y_candidates[0]
            grouped: Dict[str, Tuple[List[float], List[float], Dict[str, str]]] = {}
            for row in table.rows:
                if id_ci >= len(row) or y_ci >= len(row):
                    continue
                yv = parse_finite_number(row[y_ci])
                if yv is None:
                    continue
                gid = str(row[id_ci]).strip() or "series"
                if gid not in grouped:
                    tags = {
                        headers[ti]: str(row[ti]).strip()
                        for ti in aux_tag_cols
                        if ti < len(row) and row[ti] is not None and str(row[ti]).strip()
                    }
                    grouped[gid] = ([], [], tags)
                xv = parse_finite_number(row[x_ci]) if (x_ci is not None and x_ci < len(row)) else float(len(grouped[gid][1]))
                if xv is not None:
                    grouped[gid][0].append(xv)
                    grouped[gid][1].append(yv)

            # Only materialize as trajectory curves if groups have >= 3 points each
            valid_groups = [(gid, vals) for gid, vals in grouped.items() if len(vals[1]) >= 3]
            if valid_groups:
                for gid, (gxs, gys, gtags) in valid_groups[:600]:
                    bundle.series_list.append(
                        SourceSeries(
                            series_id=gid,
                            origin=loc_id,
                            xs=gxs,
                            ys=gys,
                            x_label=headers[x_ci] if x_ci is not None else "index",
                            y_label=headers[y_ci],
                            group_tags=gtags,
                        )
                    )
                return len(valid_groups[:600])

        # Wide format: explicit x-axis column + multiple numeric curve columns
        if axis_cols and len(numeric_indices) >= 2:
            x_ci = axis_cols[0]
            y_cols = [i for i in numeric_indices if i != x_ci]
            spawned = 0
            for y_ci in y_cols[:400]:
                xs, ys = [], []
                for row in table.rows:
                    if max(x_ci, y_ci) < len(row):
                        fx, fy = parse_finite_number(row[x_ci]), parse_finite_number(row[y_ci])
                        if fx is not None and fy is not None:
                            xs.append(fx)
                            ys.append(fy)
                if len(xs) >= 3:
                    sid = headers[y_ci] if len(y_cols) > 1 else Path(table.origin).stem
                    bundle.series_list.append(
                        SourceSeries(
                            series_id=sid,
                            origin=loc_id,
                            xs=xs,
                            ys=ys,
                            x_label=headers[x_ci],
                            y_label=headers[y_ci],
                        )
                    )
                    spawned += 1
            return spawned
        return 0

    def _ingest_matlab(self, fpath: Path, rel: str, bundle: DatasetBundle) -> None:
        scipy_loadmat: Any = None
        h5py_mod: Any = None
        np_mod: Any = None

        try:
            import numpy as _np  # type: ignore

            np_mod = _np
        except ImportError:
            np_mod = None

        try:
            from scipy.io import loadmat as _loadmat  # type: ignore

            scipy_loadmat = _loadmat
        except ImportError:
            scipy_loadmat = None

        loaded: Optional[Dict[str, Any]] = None
        decoder_used = "mat_v5_header_fallback"

        if scipy_loadmat is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    loaded = scipy_loadmat(str(fpath), squeeze_me=True, struct_as_record=False)
                    decoder_used = "scipy.io.loadmat"
                except NotImplementedError:
                    try:
                        import h5py as _h5py  # type: ignore

                        h5py_mod = _h5py
                    except ImportError:
                        h5py_mod = None
                    if h5py_mod is not None:
                        try:
                            loaded = {}
                            with h5py_mod.File(str(fpath), "r") as hf:
                                for key in list(hf.keys())[:24]:
                                    node = hf[key]
                                    if hasattr(node, "shape"):
                                        loaded[key] = node[()]
                            decoder_used = "h5py"
                        except Exception:
                            loaded = None
                except Exception as exc:
                    bundle.loader_notes.append(f"MATLAB loadmat notice for {rel}: {exc}")
                    loaded = None

        var_summaries: List[Dict[str, Any]] = []
        spawned = 0
        embedded_units = False

        if loaded is not None and np_mod is not None:
            for vname, val in loaded.items():
                if str(vname).startswith("__"):
                    continue
                if UNIT_PATTERN.search(str(vname)):
                    embedded_units = True
                    bundle.units_inventory.setdefault(rel, [])
                    for u in UNIT_PATTERN.findall(str(vname)):
                        if u not in bundle.units_inventory[rel]:
                            bundle.units_inventory[rel].append(u)
                spawned += self._extract_matlab_var(str(vname), val, rel, np_mod, var_summaries, bundle)
        else:
            raw = fpath.read_bytes()
            header_txt = raw[:116].decode("ascii", errors="ignore").strip()
            version_code = struct.unpack("<H", raw[124:126])[0] if len(raw) >= 128 else 0
            var_summaries.append(
                {
                    "variable": "mat_v5_binary_header",
                    "header_text": header_txt[:80],
                    "version_hex": hex(version_code),
                    "byte_size": len(raw),
                }
            )
            bundle.ambiguities.append(
                f"{rel}: decoded via MAT v5 binary header fallback (scipy/numpy unavailable); numeric curve arrays require scientific Python stack."
            )

        if not embedded_units:
            bundle.ambiguities.append(f"{rel}: MATLAB archive variables carry no explicit embedded physical unit metadata; verify against accompanying SOP/script.")

        bundle.matlab_records.append(
            MatlabRecord(
                origin=rel,
                decoder_used=decoder_used,
                variables=var_summaries[:24],
                traces_spawned=spawned,
                has_embedded_units=embedded_units,
            )
        )
        if spawned > 0:
            bundle.primary_numeric_sources += 1

    def _extract_matlab_var(
        self,
        vname: str,
        val: Any,
        rel: str,
        np_mod: Any,
        var_summaries: List[Dict[str, Any]],
        bundle: DatasetBundle,
    ) -> int:
        added = 0
        if hasattr(val, "_fieldnames"):
            for fname in list(getattr(val, "_fieldnames", []))[:16]:
                sub = getattr(val, fname, None)
                added += self._extract_matlab_var(f"{vname}.{fname}", sub, rel, np_mod, var_summaries, bundle)
            return added

        if not isinstance(val, np_mod.ndarray):
            return 0

        var_summaries.append({"variable": vname, "shape": list(val.shape), "dtype": str(val.dtype)})

        if val.dtype.kind in ("i", "u", "f"):
            if val.ndim == 2 and min(val.shape) >= 2:
                nrows, ncols = val.shape
                if ncols == 2 and nrows >= 5:
                    xs = [float(z) for z in val[:, 0]]
                    ys = [float(z) for z in val[:, 1]]
                    bundle.series_list.append(SourceSeries(series_id=vname, origin=rel, xs=xs, ys=ys, y_label=vname))
                    return 1
                # Heuristic: rows represent individual traces when rows <= cols or 10 <= rows <= 600
                mat = val if (nrows <= ncols or (10 <= nrows <= 600 and ncols >= 8)) else val.T
                x_grid = [float(i) for i in range(mat.shape[1])]
                for idx in range(min(mat.shape[0], 600)):
                    ys = [float(z) for z in mat[idx]]
                    bundle.series_list.append(
                        SourceSeries(series_id=f"{vname}_T{idx + 1:03d}", origin=rel, xs=x_grid, ys=ys, y_label=vname)
                    )
                    added += 1
            elif val.ndim == 1 and val.size >= 4:
                ys = [float(z) for z in val]
                bundle.series_list.append(
                    SourceSeries(series_id=vname, origin=rel, xs=[float(i) for i in range(len(ys))], ys=ys, y_label=vname)
                )
                added += 1
        elif val.dtype == object and val.size >= 1:
            for idx, elem in enumerate(val.flat[:600], start=1):
                if isinstance(elem, np_mod.ndarray) and elem.dtype.kind in ("i", "u", "f"):
                    if elem.ndim == 2 and elem.shape[0] >= 3 and elem.shape[1] >= 2:
                        bundle.series_list.append(
                            SourceSeries(
                                series_id=f"{vname}_cell{idx:03d}",
                                origin=rel,
                                xs=[float(z) for z in elem[:, 0]],
                                ys=[float(z) for z in elem[:, 1]],
                                y_label=vname,
                            )
                        )
                        added += 1
                    elif elem.ndim == 1 and elem.size >= 3:
                        bundle.series_list.append(
                            SourceSeries(
                                series_id=f"{vname}_cell{idx:03d}",
                                origin=rel,
                                xs=[float(i) for i in range(elem.size)],
                                ys=[float(z) for z in elem],
                                y_label=vname,
                            )
                        )
                        added += 1
        return added

    def _check_cross_source_unit_conflicts(self, bundle: DatasetBundle) -> None:
        all_units = {u for ulist in bundle.units_inventory.values() for u in ulist}
        conflict_pairs = [
            ("mg/mL", "ug/mL"),
            ("mg/mL", "µg/mL"),
            ("mAh/g", "mAh"),
            ("kN", "N"),
            ("GPa", "MPa"),
            ("mM", "uM"),
        ]
        for ua, ub in conflict_pairs:
            if ua in all_units and ub in all_units:
                bundle.ambiguities.append(
                    f"Cross-source unit scale divergence detected ({ua} vs {ub}); retain both verbatim without silent conversion."
                )

    def _rank_and_trim_quotes(self, bundle: DatasetBundle) -> None:
        signal_words = re.compile(
            r"(?:anomal|outlier|threshold|saturation|clamp|ceiling|unit|mg/mL|ug/mL|mAh|split|fold|paired|wilcoxon|"
            r"replicate|control|calibrat|ambigu|dissolution|bending|strain|impedance|drift|异常|阈值|单位|对照|重复|饱和|标曲)",
            re.I,
        )
        dedup: Dict[str, QuoteCandidate] = {}
        for qc in bundle.quote_pool:
            if qc.source == "case.json":
                continue
            key = qc.quote.lower()
            src_boost = 5 if qc.source.lower().endswith(".pdf") else (3 if qc.source.lower() != "task.md" else 0)
            score = qc.priority + src_boost + len(signal_words.findall(qc.quote)) * 2 + (2 if re.search(r"\d", qc.quote) else 0)
            if score < 2:
                continue
            qc.priority = score
            if key not in dedup or score > dedup[key].priority:
                dedup[key] = qc
        ordered = sorted(dedup.values(), key=lambda c: (-c.priority, c.source, c.location))
        bundle.quote_pool = ordered[:16]
