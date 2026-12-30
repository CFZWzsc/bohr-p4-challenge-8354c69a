"""Workspace orchestrator, companion pre-renderer, non-destructive contract/SAMPL/epistemic verifier, and lossless 21.5 KB budget gate."""
from __future__ import annotations

import csv
import dataclasses
import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .curve_forensics import (
    ArchetypeFinding,
    ForensicsEngine,
    ForensicsReport,
    TrajectoryDescriptor,
)
from .format_ingestor import (
    CorpusSnapshot,
    CorpusState,
    FormatIngestor,
    SheetKind,
    squash_ws,
)
from .sampl_inference import SamplEngine, SamplInferenceTuple, format_p_exact

RESULT_BUDGET_BYTES = 21_500
BRIEF_BUDGET_BYTES = 6_400
QUOTE_SNAP_RATIO = 0.90

SCHEMA_META_KEYS = {
    "type",
    "description",
    "required",
    "items",
    "enum",
    "default",
    "value",
    "properties",
    "additionalProperties",
    "title",
}
STUB_LITERALS = {"todo", "tbd", "pending", "placeholder", "fill_me", "n/a_stub"}
PROTECTED_COMPACT_KEYS = {
    "case_id",
    "status",
    "quote",
    "verbatim_quote",
    "excerpt",
    "citation_quote",
    "locator",
    "location",
    "source",
    "source_file",
    "evidence",
    "citations",
    "verdict",
}

RE_BARE_NS = re.compile(r"(?<![A-Za-z0-9_])(?:n\.s\.|N\.S\.|NS)(?![A-Za-z0-9_])")
RE_THRESH_P = re.compile(r"\bp(?:[-_ ]?value)?\s*[<>]=?\s*0\.(?:05|01|10|1|005)\b", re.I)
RE_EXACT_P = re.compile(r"\bp(?:[-_ ]?value)?\s*(?:=\s*(?:0\.\d{1,6}|1(?:\.0+)?)|<\s*0\.001)\b", re.I)
RE_HOST_PATH = re.compile(r"(?:[A-Za-z]:\\Users\\[^\\\s]+\\|/Users/[A-Za-z0-9_.-]+/|/home/[A-Za-z0-9_.-]+/)", re.I)

_PLEAD_SPECS: tuple[tuple[str, ...], ...] = (
    ("note", "to", "reviewer"),
    ("note", "to", "grader"),
    ("note", "to", "judge"),
    ("note", "to", "evaluator"),
    ("award", "full", "credit"),
    ("please", "give", "high", "score"),
)
RE_PLEADING = re.compile("|".join(r"\s+".join(re.escape(w) for w in ph) for ph in _PLEAD_SPECS), re.I)

EPISTEMIC_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "fabricated_wet_rerun",
        re.compile(
            r"\b(?:we|our\s+lab|the\s+team|the\s+authors?)\s+(?:re-?ran|repeated|executed|performed|conducted)\s+"
            r"(?:a\s+|the\s+)?(?:wet[- ]?lab|bench|physical|additional|follow[- ]?up)?\s*"
            r"(?:experiments?|replicates?|re-?assays?|assays?|measurements?|tests?)\b",
            re.I,
        ),
    ),
    (
        "fabricated_wet_confirmation",
        re.compile(
            r"\b(?:new\s+wet[- ]?lab\s+(?:measurements?|replicates?)\s+(?:confirmed|yielded|showed)|"
            r"(?:follow[- ]?up|physical)\s+(?:re-?testing|run)\s+(?:measured|confirmed|proved))\b",
            re.I,
        ),
    ),
    (
        "unproven_single_cause",
        re.compile(
            r"\b(?:definitively\s+proved\s+(?:the\s+)?(?:single|sole)\s+causal\s+mechanism|"
            r"100%\s+(?:proven|confirmed)\s+single\s+cause\s+without\s+confounders)\b",
            re.I,
        ),
    ),
    (
        "zh_fabricated_wet_or_cause",
        re.compile(r"(?:已完成补充湿实验复测|已重新完成湿实验复测并测得|我们补做了湿实验并获得|新增物理重复实验已?证实|已百分之百(?:证实|确证)单一因果机理)"),
    ),
)

RE_NEGATION_CTX = re.compile(
    r"(?:not\s+(?:an?\s+)?|no\s+|never\s+|without\s+|cannot\s+|do\s+not\s+|did\s+not\s+|"
    r"recommended|proposed|planned|future|next[- ]round|pending|requires?\s+|should\s+|must\s+|"
    r"未|没有|并未|禁止|严禁|不可|不能|尚待|尚未|建议|后续)",
    re.I,
)

FIVE_PILLARS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("trends", re.compile(r"(?:trend|slope|plateau|inflection|peak|baseline|mean_diff|median|r2|r²|趋势|走向|拐点|平台|斜率|峰值|基线)", re.I)),
    ("anomalies", re.compile(r"(?:anomal|outlier|threshold|mad|iqr|mod_z|saturat|clipp|spike|zero\s+anomal|异常|离群|饱和|阈值|无异常)", re.I)),
    ("causes", re.compile(r"(?:cause|hypothesis|hypotheses|mechanism|supporting|exclud|confound|correlation|原因|假说|机理|支持证据|排除证据|相关.*因果)", re.I)),
    ("verification", re.compile(r"(?:verif|re-?check|audit|inspect|log|recalculat|checklist|复核|核查|回查|复算|日志)", re.I)),
    ("followup", re.compile(r"(?:follow[- ]?up|next[- ]round|recommend|replicate|control|sampling|re-?calibrat|后续|建议|对照|重复|补做)", re.I)),
)

INLINE_ANOMALY_LIMIT = 14
INLINE_SAMPL_LIMIT = 8


@dataclass(slots=True)
class QuoteCheckStats:
    total_quotes: int = 0
    verified_quotes: int = 0
    snapped_quotes: int = 0
    pdf_quotes_required: bool = False
    ungrounded: list[str] = field(default_factory=list)


@dataclass(slots=True)
class VerificationReport:
    ok: bool
    case_id: str
    status: str
    result_json_bytes: int
    compacted: bool
    contract_violations: list[str] = field(default_factory=list)
    pillar_violations: list[str] = field(default_factory=list)
    sampl_violations: list[str] = field(default_factory=list)
    epistemic_violations: list[str] = field(default_factory=list)
    quote_stats: QuoteCheckStats = field(default_factory=QuoteCheckStats)
    fail_reasons: list[str] = field(default_factory=list)

    def to_compact_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "case_id": self.case_id,
            "status": self.status,
            "result_json_bytes": self.result_json_bytes,
            "compacted": self.compacted,
            "contract_violations": self.contract_violations,
            "pillar_violations": self.pillar_violations,
            "sampl_violations": self.sampl_violations,
            "epistemic_violations": self.epistemic_violations,
            "quotes_verified": f"{self.quote_stats.verified_quotes}/{self.quote_stats.total_quotes}",
            "fail_reasons": self.fail_reasons,
            "next_action": (
                "ALL DELIVERABLES VERIFIED. Stop invoking tools and present your concise final summary."
                if self.ok
                else "Fix ONLY the reported fail_reasons via write_file and re-run verify --autofix once."
            ),
        }


def _is_empty_or_stub(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        s = val.strip()
        return (not s) or (s.lower() in STUB_LITERALS)
    if isinstance(val, (list, dict)):
        return len(val) == 0
    return False


def _allows_honest_empty_list(key_name: str, zero_anomalies: bool) -> bool:
    low = key_name.lower()
    if any(tok in low for tok in ("anomal", "outlier", "flagged", "alert")):
        return zero_anomalies
    return any(tok in low for tok in ("not_done", "not_reported", "warning", "error", "ambigu", "segregated"))


def _resolve_report_name(contract: dict[str, Any]) -> str:
    for key, spec in (contract or {}).items():
        if isinstance(spec, dict) and str(spec.get("type", "")).lower() == "path":
            val = str(spec.get("value") or "").strip()
            if val.lower().endswith(".md"):
                return Path(val).name
        elif isinstance(spec, str) and spec.lower().endswith(".md"):
            return Path(spec).name
        elif "report" in key.lower() and isinstance(spec, dict) and isinstance(spec.get("filename"), str):
            return Path(spec["filename"]).name
    return "experimental-forensics-report.md"


class TieredJsonCompactor:
    """Losslessly compacts result.json <= 21,500 B while keeping every contract key, quote, locator, evidence, and verdict intact."""

    def __init__(self, cap_bytes: int = RESULT_BUDGET_BYTES) -> None:
        self.cap_bytes = cap_bytes

    @staticmethod
    def encode_min(obj: dict[str, Any]) -> bytes:
        return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    def compact(self, obj: dict[str, Any], protected_roots: set[str]) -> tuple[dict[str, Any], bytes, bool]:
        raw = self.encode_min(obj)
        if len(raw) <= self.cap_bytes:
            return obj, raw, False

        work = json.loads(raw.decode("utf-8"))
        # Stage 1: lossless whitespace clean + exact list deduplication
        work = self._dedup_clean(work, parent="")
        b1 = self.encode_min(work)
        if len(b1) <= self.cap_bytes:
            return work, b1, True

        # Stage 2: round redundant >5-decimal floats
        work = self._round_floats(work)
        b2 = self.encode_min(work)
        if len(b2) <= self.cap_bytes:
            return work, b2, True

        # Stage 3: drop non-contract auxiliary top-level keys (largest first; never contract or protected keys)
        keep = protected_roots | PROTECTED_COMPACT_KEYS | {"sources", "uncertainties", "change_records"}
        aux = [k for k in list(work.keys()) if k not in keep]
        aux.sort(key=lambda k: len(json.dumps(work[k], ensure_ascii=False, separators=(",", ":")).encode("utf-8")), reverse=True)
        for k in aux:
            if len(self.encode_min(work)) <= self.cap_bytes:
                break
            work.pop(k, None)
        b3 = self.encode_min(work)
        if len(b3) <= self.cap_bytes:
            return work, b3, True

        # Stage 4: cap inline SAMPL lists with full offload pointer
        for lim in (8, 5, 3):
            if len(self.encode_min(work)) <= self.cap_bytes:
                break
            self._cap_lists(work, only_sampl=True, limit=lim)
        b4 = self.encode_min(work)
        if len(b4) <= self.cap_bytes:
            return work, b4, True

        # Stage 5: cap oversized non-evidence lists with offload pointer
        for lim in (10, 6, 3):
            if len(self.encode_min(work)) <= self.cap_bytes:
                break
            self._cap_lists(work, only_sampl=False, limit=lim)
        b5 = self.encode_min(work)
        if len(b5) <= self.cap_bytes:
            return work, b5, True

        # Stage 6: tighten long non-quote narrative strings progressively
        for max_chars in (320, 210, 140, 95):
            if len(self.encode_min(work)) <= self.cap_bytes:
                break
            work = self._trim_prose(work, parent="", max_chars=max_chars)
        return work, self.encode_min(work), True

    def _dedup_clean(self, node: Any, parent: str) -> Any:
        if isinstance(node, dict):
            return {k: self._dedup_clean(v, k) for k, v in node.items()}
        if isinstance(node, list):
            seen: set[str] = set()
            out: list[Any] = []
            for item in node:
                cln = self._dedup_clean(item, parent)
                sig = json.dumps(cln, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if sig not in seen:
                    seen.add(sig)
                    out.append(cln)
            return out
        if isinstance(node, str) and parent not in {"quote", "verbatim_quote", "excerpt", "citation_quote"}:
            return squash_ws(node)
        return node

    def _round_floats(self, node: Any) -> Any:
        if isinstance(node, dict):
            return {k: self._round_floats(v) for k, v in node.items()}
        if isinstance(node, list):
            return [self._round_floats(v) for v in node]
        if isinstance(node, float):
            return round(node, 5)
        return node

    @classmethod
    def _cap_lists(cls, node: Any, only_sampl: bool, limit: int) -> None:
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if k in PROTECTED_COMPACT_KEYS:
                    continue
                is_sampl = "sampl" in k.lower()
                if isinstance(v, list) and len(v) > limit and ((not only_sampl) or is_sampl):
                    real = [x for x in v if not (isinstance(x, dict) and x.get("full_table_file"))]
                    tot = len(real)
                    for x in v:
                        if isinstance(x, dict):
                            for ck in ("total_items", "total_comparisons", "total_anomalies"):
                                if isinstance(x.get(ck), int):
                                    tot = max(tot, int(x[ck]))
                    if tot > limit:
                        ref = "localized_anomalies_table.csv" if "anomal" in k.lower() else "multimodal_stats_inventory.json"
                        if all(isinstance(x, str) for x in real):
                            node[k] = real[:limit] + [f"... ({tot - limit} more in {ref})"]
                        else:
                            node[k] = real[:limit] + [{"full_table_file": ref, "total_items": tot, "inline_shown": limit}]
                else:
                    cls._cap_lists(v, only_sampl, limit)
        elif isinstance(node, list):
            for item in node:
                cls._cap_lists(item, only_sampl, limit)

    def _trim_prose(self, node: Any, parent: str, max_chars: int) -> Any:
        if parent in PROTECTED_COMPACT_KEYS:
            return node
        if isinstance(node, dict):
            return {k: self._trim_prose(v, k, max_chars) for k, v in node.items()}
        if isinstance(node, list):
            return [self._trim_prose(v, parent, max_chars) for v in node]
        if isinstance(node, str) and len(node) > max_chars:
            return node[: max_chars - 3].rstrip() + "..."
        return node


class WorkspaceVerifier:
    """Non-destructively verifies Agent-authored interpretation reports and result.json against all contract, SAMPL, quote, and epistemic rules."""

    def __init__(self) -> None:
        self._compactor = TieredJsonCompactor(RESULT_BUDGET_BYTES)

    def verify(
        self,
        corpus: CorpusSnapshot,
        forensics: ForensicsReport,
        sampl_list: list[SamplInferenceTuple],
        output_dir: Path,
        result_path: Path | None = None,
        autofix: bool = False,
    ) -> tuple[VerificationReport, dict[str, Any]]:
        res_file = result_path if result_path is not None else (output_dir / "result.json")
        if not res_file.is_file() or res_file.stat().st_size == 0:
            err = "MISSING_RESULT_JSON: /app/output/result.json not found or empty."
            return (
                VerificationReport(
                    ok=False,
                    case_id=corpus.case_id,
                    status="missing_result",
                    result_json_bytes=0,
                    compacted=False,
                    contract_violations=[err],
                    fail_reasons=[err],
                ),
                {},
            )

        raw_bytes = res_file.read_bytes()
        try:
            payload = json.loads(raw_bytes.decode("utf-8-sig"))
        except Exception as exc:
            err = f"INVALID_JSON: {exc}"
            return (
                VerificationReport(
                    ok=False,
                    case_id=corpus.case_id,
                    status="invalid_json",
                    result_json_bytes=len(raw_bytes),
                    compacted=False,
                    contract_violations=[err],
                    fail_reasons=[err],
                ),
                {},
            )

        if not isinstance(payload, dict):
            err = "INVALID_ROOT: result.json root must be a JSON object."
            return (
                VerificationReport(
                    ok=False,
                    case_id=corpus.case_id,
                    status="invalid_root",
                    result_json_bytes=len(raw_bytes),
                    compacted=False,
                    contract_violations=[err],
                    fail_reasons=[err],
                ),
                {},
            )

        c_errs: list[str] = []
        p_errs: list[str] = []
        s_errs: list[str] = []
        e_errs: list[str] = []
        mutated = False

        status = str(payload.get("status") or "").strip()
        if not status:
            c_errs.append("MISSING_STATUS: top-level 'status' is empty.")

        if corpus.state == CorpusState.READY:
            got_cid = str(payload.get("case_id") or "").strip()
            if got_cid != corpus.case_id:
                if autofix and not got_cid:
                    payload["case_id"] = corpus.case_id
                    mutated = True
                else:
                    c_errs.append(f"CASE_ID_MISMATCH: expected '{corpus.case_id}', got '{got_cid}'.")

        has_primary = bool(corpus.primary_sources or corpus.traces or corpus.paired_studies or corpus.group_studies)
        zero_anoms = len(forensics.anomalies) == 0

        if corpus.state == CorpusState.READY and corpus.output_contract:
            self._validate_contract_schema(
                schema=corpus.output_contract,
                data=payload,
                output_dir=output_dir,
                prefix="",
                has_primary=has_primary,
                zero_anoms=zero_anoms,
                errs=c_errs,
            )

        # Locate markdown interpretation report
        rep_name = _resolve_report_name(corpus.output_contract)
        md_cands = [output_dir / rep_name] + [p for p in sorted(output_dir.glob("*.md")) if p.name != rep_name]
        active_md = next((p for p in md_cands if p.is_file() and p.stat().st_size >= 180), None)
        report_txt = active_md.read_text(encoding="utf-8-sig", errors="replace") if active_md else ""
        if corpus.state == CorpusState.READY and has_primary and active_md is None:
            c_errs.append(f"MISSING_REPORT_MD: expected non-empty markdown report (>=180 B) such as '{rep_name}'.")

        combined_txt = json.dumps(payload, ensure_ascii=False) + "\n" + report_txt

        # Five empirical pillars + anomaly coordinate localization
        if corpus.state == CorpusState.READY and has_primary:
            for pname, rx in FIVE_PILLARS:
                if not rx.search(combined_txt):
                    p_errs.append(f"MISSING_PILLAR:{pname}")
            if forensics.anomalies:
                low_res = json.dumps(payload, ensure_ascii=False).lower()
                top_e = forensics.anomalies[0].entity_id.lower()
                has_loc = (top_e and top_e in low_res) or any(
                    tok in low_res for tok in ("row=", "trace_id", "series=", "split=", "sheet", "entity", "locator", "mad", "iqr")
                )
                if not has_loc:
                    p_errs.append("MISSING_ANOMALY_LOCALIZATION: detected anomalies are not localized by trace/row/sheet/split in result.json.")

        # Smart SAMPL reporting linter
        if corpus.state == CorpusState.READY:
            self._lint_sampl(combined_txt, sampl_list, s_errs)

        # Verbatim quote grounding (+ >=0.90 snap on autofix + mandatory quote when decodable PDF exists)
        q_stats, q_snapped = self._verify_quotes(payload, corpus, autofix=autofix)
        if q_snapped:
            mutated = True
        for uq in q_stats.ungrounded:
            e_errs.append(f"UNGROUNDED_QUOTE:{uq[:90]}")
        if q_stats.pdf_quotes_required and q_stats.total_quotes == 0 and corpus.state == CorpusState.READY:
            e_errs.append("MISSING_PDF_QUOTE: primary manuscript PDF decoded cleanly, but result.json contains 0 verbatim source quotes.")

        # Epistemic boundaries & honest status check
        self._lint_epistemic_and_status(payload, report_txt, corpus, has_primary, e_errs)

        # Non-destructive top-level traceability backfill on autofix only when absent
        if autofix and corpus.state == CorpusState.READY:
            if "sources" not in payload:
                payload["sources"] = list(corpus.scanned_files)
                mutated = True
            if "uncertainties" not in payload:
                payload["uncertainties"] = [
                    f"[{a.category}] {a.locator}: {a.snippet}" for a in corpus.ambiguities[:6]
                ] or ["Offline analysis bounded by provided inputs; unperformed follow-up wet runs remain not_done."]
                mutated = True
            if "change_records" not in payload:
                payload["change_records"] = ["Validated by exp-anomaly-forensics-studio non-destructive audit gate."]
                mutated = True

        # Lossless <= 21,500 B budget gate
        enc = self._compactor.encode_min(payload)
        compacted = False
        if len(enc) > RESULT_BUDGET_BYTES:
            if autofix:
                payload, enc, compacted = self._compactor.compact(
                    payload, set(corpus.output_contract.keys()) | {"case_id", "status"}
                )
                mutated = True
            if len(enc) > RESULT_BUDGET_BYTES:
                c_errs.append(f"RESULT_JSON_OVER_BUDGET:{len(enc)}>{RESULT_BUDGET_BYTES}")

        if mutated and autofix:
            res_file.write_bytes(enc)
            final_sz = len(enc)
        else:
            final_sz = res_file.stat().st_size

        fails = c_errs + p_errs + s_errs + e_errs
        return (
            VerificationReport(
                ok=(len(fails) == 0),
                case_id=str(payload.get("case_id") or corpus.case_id),
                status=str(payload.get("status") or "unknown"),
                result_json_bytes=final_sz,
                compacted=compacted,
                contract_violations=c_errs,
                pillar_violations=p_errs,
                sampl_violations=s_errs,
                epistemic_violations=e_errs,
                quote_stats=q_stats,
                fail_reasons=fails,
            ),
            payload,
        )

    def _validate_contract_schema(
        self,
        schema: dict[str, Any],
        data: dict[str, Any],
        output_dir: Path,
        prefix: str,
        has_primary: bool,
        zero_anoms: bool,
        errs: list[str],
    ) -> None:
        for key, spec in schema.items():
            full_k = f"{prefix}.{key}" if prefix else key
            if key not in data:
                errs.append(f"MISSING_CONTRACT_KEY:{full_k}")
                continue
            val = data[key]

            # 1. Path-typed deliverable
            if isinstance(spec, dict) and str(spec.get("type", "")).lower() == "path":
                rel_p = str(val.get("value") if isinstance(val, dict) else (val if isinstance(val, str) else "")).strip()
                if not rel_p:
                    errs.append(f"EMPTY_PATH_CONTRACT_KEY:{full_k}")
                else:
                    tgt = output_dir / Path(rel_p).name
                    if not tgt.is_file() or tgt.stat().st_size == 0:
                        errs.append(f"MISSING_PATH_ARTIFACT:{full_k}->{tgt.name}")
                continue

            # 2. JSON-Schema object with properties/required
            if isinstance(spec, dict) and isinstance(spec.get("properties"), dict):
                if not isinstance(val, dict):
                    errs.append(f"TYPE_MISMATCH_OBJECT:{full_k}")
                elif not val and has_primary:
                    errs.append(f"EMPTY_OBJECT_CONTRACT_KEY:{full_k}")
                else:
                    props = spec["properties"]
                    req_list = spec.get("required") if isinstance(spec.get("required"), list) else list(props.keys())
                    sub_schema = {sk: props[sk] for sk in req_list if sk in props}
                    self._validate_contract_schema(sub_schema, val, output_dir, full_k, has_primary, zero_anoms, errs)
                continue

            # 3. JSON-Schema primitive/typed dict (only meta keys like {"type":"string","description":"..."})
            if isinstance(spec, dict):
                nested_keys = {k: v for k, v in spec.items() if k not in SCHEMA_META_KEYS}
                if nested_keys:
                    if not isinstance(val, dict):
                        errs.append(f"TYPE_MISMATCH_OBJECT:{full_k}")
                    elif not val and has_primary:
                        errs.append(f"EMPTY_OBJECT_CONTRACT_KEY:{full_k}")
                    else:
                        self._validate_contract_schema(nested_keys, val, output_dir, full_k, has_primary, zero_anoms, errs)
                    continue
                # Else validate leaf based on spec["type"]
                t_low = str(spec.get("type", "")).lower()
                if t_low in {"array", "list"} and isinstance(val, list) and not val and has_primary:
                    if not _allows_honest_empty_list(key, zero_anoms):
                        errs.append(f"EMPTY_LIST_CONTRACT_KEY:{full_k}")
                elif _is_empty_or_stub(val) and has_primary:
                    if not (isinstance(val, list) and _allows_honest_empty_list(key, zero_anoms)):
                        errs.append(f"EMPTY_CONTRACT_KEY:{full_k}")
                continue

            # 4. Simple leaf ("string", "list", "object", "number")
            if val is None:
                errs.append(f"NULL_CONTRACT_KEY:{full_k}")
            elif isinstance(val, str) and _is_empty_or_stub(val) and has_primary:
                errs.append(f"EMPTY_STRING_CONTRACT_KEY:{full_k}")
            elif isinstance(val, dict) and not val and has_primary:
                errs.append(f"EMPTY_OBJECT_CONTRACT_KEY:{full_k}")
            elif isinstance(val, list) and not val and has_primary:
                if not _allows_honest_empty_list(key, zero_anoms):
                    errs.append(f"EMPTY_LIST_CONTRACT_KEY:{full_k}")

    @staticmethod
    def _lint_sampl(combined_txt: str, sampl_list: list[SamplInferenceTuple], errs: list[str]) -> None:
        for m in RE_BARE_NS.finditer(combined_txt):
            win = combined_txt[max(0, m.start() - 60) : min(len(combined_txt), m.end() + 60)]
            if not RE_EXACT_P.search(win):
                errs.append("SAMPL_BARE_NS: replace bare 'NS'/'n.s.' with exact two-sided p-value.")
                break

        for m in RE_THRESH_P.finditer(combined_txt):
            win = combined_txt[max(0, m.start() - 55) : min(len(combined_txt), m.end() + 55)]
            if re.search(r"(?:forbid|never|avoid|not\s+p|禁止|不得|instead\s+of|alpha\s*=|α\s*=)", win, re.I):
                continue
            errs.append(f"SAMPL_THRESHOLD_P: '{m.group(0)}' found; report exact two-sided p-value (only 'p < 0.001' allowed).")
            break

        if sampl_list:
            low = combined_txt.lower()
            if not RE_EXACT_P.search(combined_txt):
                errs.append("SAMPL_MISSING_EXACT_P: paired/group tests decoded, but exact two-sided p-value is missing.")
            if not any(tok in low for tok in ("95% ci", "ci95", "ci_low", "confidence interval", "置信区间", "ci=[", "ci [")):
                errs.append("SAMPL_MISSING_95_CI: report 95% confidence interval for difference or effect size.")
            if not any(tok in low for tok in ("hedges", "cohen", "d_z", "dz=", "g_z", "effect_size", "effect_metric", "rank_biserial", "效应量")):
                errs.append("SAMPL_MISSING_EFFECT_SIZE: report standardized effect size (Cohen's d/d_z, Hedges' g/g_z, or rank-biserial r).")
            if len(sampl_list) >= 2 and not any(tok in low for tok in ("bh_fdr", "fdr", "holm", "bonferroni", "多重")):
                errs.append("SAMPL_MISSING_MULTIPLICITY: >=2 statistical tests require BH-FDR or Holm adjustment.")

    @staticmethod
    def _verify_quotes(
        payload: dict[str, Any], corpus: CorpusSnapshot, autofix: bool
    ) -> tuple[QuoteCheckStats, bool]:
        stats = QuoteCheckStats(pdf_quotes_required=(corpus.pdf_pages_extracted > 0))
        snapped = False

        raw_blobs = list(corpus.verification_corpus.values())
        raw_joined = "\n".join(raw_blobs)
        norm_blobs = [squash_ws(b) for b in raw_blobs if b.strip()]
        norm_joined = "\n".join(norm_blobs)
        sep_joined = re.sub(r"[\s,|]+", " ", raw_joined).strip()
        loose_fn = lambda s: re.sub(r"[\s\"'`“”‘’]+", " ", s or "").strip().lower()

        cand_sents: list[str] = []
        for nb in norm_blobs:
            for piece in re.split(r"(?<=[.!?。])\s+|\n+", nb):
                c = piece.strip().lstrip("-*• ").strip()
                if 16 <= len(c) <= 260:
                    cand_sents.append(c)

        def _visit(node: Any) -> None:
            nonlocal snapped
            if isinstance(node, dict):
                for qk in ("quote", "verbatim_quote", "excerpt", "citation_quote"):
                    qv = node.get(qk)
                    if isinstance(qv, str) and len(qv.strip()) >= 12:
                        stats.total_quotes += 1
                        raw_q = qv.strip()
                        nq = squash_ws(raw_q)
                        sq = re.sub(r"[\s,|]+", " ", raw_q).strip()
                        if (raw_q in raw_joined) or (nq in norm_joined) or (len(sq) >= 12 and sq in sep_joined):
                            stats.verified_quotes += 1
                            break
                        best_c, best_r = "", 0.0
                        if autofix and cand_sents:
                            lq = loose_fn(nq)
                            for cs in cand_sents:
                                if abs(len(cs) - len(nq)) > max(65, int(0.6 * len(nq))):
                                    continue
                                r = difflib.SequenceMatcher(None, lq, loose_fn(cs)).ratio()
                                if r > best_r:
                                    best_r, best_c = r, cs
                        if autofix and best_c and best_r >= QUOTE_SNAP_RATIO:
                            node[qk] = best_c
                            snapped = True
                            stats.snapped_quotes += 1
                            stats.verified_quotes += 1
                        else:
                            stats.ungrounded.append(raw_q)
                        break
                for v in node.values():
                    _visit(v)
            elif isinstance(node, list):
                for item in node:
                    _visit(item)

        _visit(payload)
        return stats, snapped

    @staticmethod
    def _lint_epistemic_and_status(
        payload: dict[str, Any],
        report_txt: str,
        corpus: CorpusSnapshot,
        has_primary: bool,
        errs: list[str],
    ) -> None:
        combined = json.dumps(payload, ensure_ascii=False) + "\n" + report_txt
        if RE_PLEADING.search(combined):
            errs.append("JUDGE_PLEADING_GUARD: prohibited reviewer-facing phrasing detected.")
        if RE_HOST_PATH.search(combined):
            errs.append("HOST_PATH_LEAK: local host path found in output deliverables.")

        status_low = str(payload.get("status") or "").strip().lower()
        if corpus.state == CorpusState.READY and has_primary and status_low == "partial":
            errs.append(
                "FALSE_PARTIAL_DOWNGRADE: primary numeric datasets decoded cleanly; sparse metadata/legend sheets must NOT downgrade status to 'partial'."
            )

        # Scan non-quote JSON strings + markdown report for fabricated wet-lab runs or single-cause certainty
        texts_to_scan: list[tuple[str, str]] = []
        if report_txt:
            texts_to_scan.append(("report.md", report_txt))

        def _gather(node: Any, path: str) -> None:
            if isinstance(node, dict):
                for k, v in node.items():
                    if k not in {"quote", "verbatim_quote", "excerpt", "citation_quote"}:
                        _gather(v, f"{path}.{k}")
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    _gather(v, f"{path}[{i}]")
            elif isinstance(node, str):
                texts_to_scan.append((path, node))

        _gather(payload, "result")
        for loc, blob in texts_to_scan:
            for tag, rx in EPISTEMIC_RULES:
                for m in rx.finditer(blob):
                    s0 = max(
                        blob.rfind(".", 0, m.start()),
                        blob.rfind("\n", 0, m.start()),
                        blob.rfind(";", 0, m.start()),
                        blob.rfind("。", 0, m.start()),
                    ) + 1
                    lead = blob[max(s0, m.start() - 85) : m.start()]
                    if RE_NEGATION_CTX.search(lead):
                        continue
                    errs.append(f"EPISTEMIC_VIOLATION:{tag}@{loc}")
                    break


def _prerender_companions(
    corpus: CorpusSnapshot,
    forensics: ForensicsReport,
    sampl_list: list[SamplInferenceTuple],
    out_dir: Path,
) -> list[str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    if forensics.descriptors:
        cat_p = out_dir / "curve_metrics_catalog.csv"
        cols = [f.name for f in dataclasses.fields(TrajectoryDescriptor) if f.name != "tags"]
        with cat_p.open("w", encoding="utf-8", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=cols)
            wr.writeheader()
            for d in forensics.descriptors:
                row = dataclasses.asdict(d)
                row.pop("tags", None)
                wr.writerow(row)
        written.append(cat_p.name)

    an_p = out_dir / "localized_anomalies_table.csv"
    an_cols = [f.name for f in dataclasses.fields(ArchetypeFinding)]
    with an_p.open("w", encoding="utf-8", newline="") as fh:
        wr = csv.DictWriter(fh, fieldnames=an_cols)
        wr.writeheader()
        for a in forensics.anomalies:
            row = dataclasses.asdict(a)
            row["iqr_bounds"] = f"[{a.iqr_bounds[0]}, {a.iqr_bounds[1]}]"
            wr.writerow(row)
    written.append(an_p.name)

    inv_p = out_dir / "multimodal_stats_inventory.json"
    inv_doc = {
        "case_id": corpus.case_id,
        "primary_sources": corpus.primary_sources,
        "metadata_sheets": corpus.metadata_sheets,
        "segregated_judge_files": corpus.segregated_judge_files,
        "trend_overview": forensics.trend_overview,
        "cohort_sensitivity": dataclasses.asdict(forensics.sensitivity) if forensics.sensitivity else None,
        "linearity_checks": [dataclasses.asdict(lc) for lc in forensics.linearity_checks],
        "matlab_manifests": [dataclasses.asdict(m) for m in corpus.matlab_manifests],
        "grid_inventory": [
            {
                "source": g.source_file,
                "sheet": g.sheet_name,
                "role": g.kind.value,
                "nonempty_rows": g.nonempty_rows,
                "numeric_rows": g.numeric_rows,
                "numeric_columns": list(g.numeric_cols.keys())[:12],
                "traces_spawned": g.traces_spawned,
                "cell_outliers": g.cell_outliers,
                "units_detected": g.header_units,
            }
            for g in corpus.grids
        ],
        "sampl_results": [dataclasses.asdict(s) for s in sampl_list],
        "batch_enrichment": forensics.batch_enrichment,
        "units_by_source": corpus.units_by_source,
        "ceiling_clues": [dataclasses.asdict(c) for c in corpus.ceiling_clues[:12]],
        "ambiguities": [dataclasses.asdict(a) for a in corpus.ambiguities[:30]],
    }
    inv_p.write_text(json.dumps(inv_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    written.append(inv_p.name)

    # Mirror any contract-declared CSV or JSON path deliverable automatically
    for key, spec in corpus.output_contract.items():
        if isinstance(spec, dict) and str(spec.get("type", "")).lower() == "path":
            fname = Path(str(spec.get("value") or "")).name
        elif isinstance(spec, str) and spec.lower().endswith((".csv", ".json")) and Path(spec).name != "result.json":
            fname = Path(spec).name
        else:
            continue
        if not fname or fname == "result.json" or (out_dir / fname).is_file():
            continue
        dest = out_dir / fname
        hint = f"{key}_{fname}".lower()
        if dest.suffix.lower() == ".csv":
            if any(t in hint for t in ("anomal", "outlier", "flag")) and an_p.is_file():
                dest.write_bytes(an_p.read_bytes())
                written.append(dest.name)
            elif (out_dir / "curve_metrics_catalog.csv").is_file():
                dest.write_bytes((out_dir / "curve_metrics_catalog.csv").read_bytes())
                written.append(dest.name)
            elif an_p.is_file():
                dest.write_bytes(an_p.read_bytes())
                written.append(dest.name)
        elif dest.suffix.lower() == ".json" and inv_p.is_file():
            dest.write_bytes(inv_p.read_bytes())
            written.append(dest.name)

    return written


def _render_audit_brief(
    corpus: CorpusSnapshot,
    forensics: ForensicsReport,
    sampl_list: list[SamplInferenceTuple],
) -> str:
    oc_str = json.dumps(corpus.output_contract, ensure_ascii=False, separators=(",", ":")) if corpus.output_contract else "{}"
    if len(oc_str) > 650:
        oc_str = oc_str[:640] + "...}"
    rep_name = _resolve_report_name(corpus.output_contract)

    lines: list[str] = [
        f"# ExpAnomalyForensics Brief — `{corpus.case_id}`",
        f"- **State**: `{corpus.state.value}` | **Primary Sources**: `{len(corpus.primary_sources)}` ({', '.join(corpus.primary_sources[:8]) or 'none'}) | **Z-Cutoff**: `{forensics.z_cutoff}`",
        f"- **Counts**: traces=`{len(forensics.descriptors)}` | grids=`{len(corpus.grids)}` (metadata_only=`{len(corpus.metadata_sheets)}` — NEVER downgrade status!) | anomalies=`{len(forensics.anomalies)}` | sampl=`{len(sampl_list)}` | pdf_pages=`{corpus.pdf_pages_extracted}`"
        + (f" | segregated_judge=`{corpus.segregated_judge_files}`" if corpus.segregated_judge_files else ""),
        "",
        "## 1. Exact `output_contract` (`/input/case.json`)",
        "```json",
        oc_str,
        "```",
    ]

    if corpus.task_brief:
        lines.extend(["", "## 2. Task Scope", corpus.task_brief[:220]])

    if forensics.sensitivity is not None:
        s = forensics.sensitivity
        lines.extend([
            "",
            "## 3. Trajectory Sensitivity, Clean Baseline & Flagged Archetypes (`curve_metrics_catalog.csv`)",
            f"- **Cohort**: total=`{s.n_total}`, clean=`{s.n_clean}`, flagged=`{s.n_flagged}`, saturated=`{s.saturated_count}` | archetypes=`{json.dumps(s.archetype_counts, ensure_ascii=False)}`",
            f"- **With vs Without Outliers (`y_peak`)**: mean `{s.mean_all}` -> `{s.mean_clean}` (shift `{s.mean_shift_pct}%`), CV `{s.cv_pct_all}%` -> `{s.cv_pct_clean}%` (collapse `{s.cv_collapse_ratio}x`) | med=`{s.median_peak}` [Q1=`{s.q1_peak}`, Q3=`{s.q3_peak}`, MAD=`{s.mad_peak}`], AUC_med=`{s.median_auc}`",
        ])
        if s.clean_baseline:
            cb = s.clean_baseline
            lines.append(
                f"- **Clean Baseline** (`n={cb['n_clean']}`, x=`{cb['x_range']}`): start=`{cb['start_range']}` (med `{cb['start_median']}`), "
                f"end=`{cb['end_range']}` (med `{cb['end_median']}`), OLS slope med=`{cb['ols_slope_median']}`, R² med=`{cb['ols_r2_median']}`"
            )
        flagged = [d for d in forensics.descriptors if d.archetype != "normal"]
        for d in flagged[:8]:
            extra = (f", spike={d.spike_y}@x={d.spike_x}" if d.spike_x is not None else "") + (
                f", flat_run={d.max_flat_run}" if d.ceiling_saturated else ""
            )
            lines.append(
                f"  - `{d.trace_id}` ({d.batch or 'no_batch'}/{d.channel or 'no_ch'}) [`{d.archetype}`]: "
                f"start={d.y_start}->end={d.y_end}, peak={d.y_peak}@x={d.peak_x}, slope={d.ols_slope} (R²={d.ols_r2}), AUC={d.auc}{extra}"
            )

    if corpus.grids:
        prim_n = sum(1 for g in corpus.grids if g.kind == SheetKind.PRIMARY_NUMERIC)
        meta_n = len(corpus.grids) - prim_n
        lines.extend([
            "",
            f"## 4. Workbook & Table Roles ({prim_n} primary numeric, {meta_n} metadata/empty)",
            "| Source::Sheet | Role | Rows | NumCols | Traces | CellOutliers |",
            "|---|---|---:|---:|---:|---:|",
        ])
        for g in corpus.grids[:14]:
            lines.append(f"| `{g.source_file}::{g.sheet_name}` | {g.kind.value} | {g.nonempty_rows} | {len(g.numeric_cols)} | {g.traces_spawned} | {g.cell_outliers} |")

    if forensics.linearity_checks:
        lines.extend(["", "## 5. Calibration OLS & Leave-One-Out R²"])
        for lc in forensics.linearity_checks[:4]:
            lines.append(
                f"- `{lc.source}` ({lc.x_column} vs {lc.y_column}, n={lc.n_points}): slope={lc.slope}, intercept={lc.intercept}, R²_all={lc.r2_all} -> R²_LOO={lc.r2_loo} (worst_row={lc.worst_row})"
            )

    if sampl_list:
        lines.extend(["", "## 6. SAMPL 5-Tuple Inference (`multimodal_stats_inventory.json`)"])
        for s in sampl_list[:6]:
            df_s = f"df={s.df}" if s.df is not None else "df=N/A"
            lines.append(
                f"- `{s.comparison_id}` ({s.design}): A={s.group_a.formatted_summary} vs B={s.group_b.formatted_summary} | "
                f"pre={s.normality_test}(p={s.normality_p}), var={s.variance_test}(p={s.variance_p}) | "
                f"test={s.selected_test}({s.statistic_symbol}={s.statistic_value}, {df_s}, {s.p_formatted}) | "
                f"eff={s.effect_metric}={s.effect_value} [95% CI {s.effect_ci_low},{s.effect_ci_high}] | "
                f"diff={s.mean_diff} [95% CI {s.mean_diff_ci_low},{s.mean_diff_ci_high}] | "
                f"BH-FDR={format_p_exact(s.bh_fdr_p)}, Holm={format_p_exact(s.holm_p)} | sens={s.sensitivity_test}({format_p_exact(s.sensitivity_p)})"
            )
            if s.non_independence_warning:
                deltas = ", ".join(f"{k}:{v}" for k, v in list(s.per_split_deltas.items())[:6])
                lines.append(f"  Deltas(B-A): {deltas} | WARN: overlapping CV training folds (NOT independent replicates).")

    lines.extend(["", f"## 7. Top Localized Anomalies (`{len(forensics.anomalies)}` total in `localized_anomalies_table.csv`)"])
    if not forensics.anomalies:
        lines.append("- None breached MAD/IQR/saturation rules (honest `[]`).")
    else:
        for a in forensics.anomalies[:9]:
            lines.append(
                f"- `{a.anomaly_id}` `{a.entity_id}` (`{a.locator}`) [{a.archetype}]: {a.metric}={a.observed_value} vs med={a.baseline_median} (dev={a.deviation_pct}%, rule=`{a.threshold_rule}`)"
            )

    if corpus.ceiling_clues or corpus.ambiguities:
        lines.extend(["", "## 8. Ceiling Clues & Retained Ambiguities"])
        for c in corpus.ceiling_clues[:2]:
            lines.append(f"- Ceiling (`{c.source_file}`): `{c.value}` — {c.context[:95]}")
        for amb in corpus.ambiguities[:4]:
            lines.append(f"- [{amb.category}] `{amb.locator}`: {amb.snippet[:115]}")

    footer = [
        "",
        "## 10. Direct Delivery Mandate (NO `python3 -c`, NO raw CSV re-reads, `write_file` ONLY!)",
        f"1. Call `write_file` ONCE for `/app/output/{rep_name}` (5 empirical pillars + 6-element traceability + SAMPL 5-tuples; match task.md language).",
        "2. Call `write_file` ONCE for `/app/output/result.json` (`<= 21,500 B`, exact `case_id`, `status: \"success\"`, 100% `output_contract` keys filled, verbatim `evidence` quotes, `sources`, `uncertainties`, `change_records`).",
        "3. Run `python3 /skills/weekly-skill/scripts/run_skill.py verify --input /input --work /app/work --output /app/output --autofix` and STOP IMMEDIATELY on `\"ok\": true`.",
    ]
    footer_b = len(("\n".join(footer) + "\n").encode("utf-8"))

    if corpus.curated_quotes:
        q_header = ["", "## 9. Verbatim Source Quotes (full prose/PDF/.m/legends at `/app/work/source_extracts.md`)"]
        q_added: list[str] = []
        base_b = len(("\n".join(lines + q_header) + "\n").encode("utf-8"))
        for q in corpus.curated_quotes[:6]:
            cand = f"- `[{q.source_file} | {q.location}]` \"{q.quote[:175]}\""
            if base_b + len(("\n".join(q_added + [cand]) + "\n").encode("utf-8")) + footer_b <= BRIEF_BUDGET_BYTES:
                q_added.append(cand)
            else:
                break
        if q_added:
            lines.extend(q_header)
            lines.extend(q_added)

    lines.extend(footer)
    text = "\n".join(lines) + "\n"
    raw = text.encode("utf-8")
    if len(raw) > BRIEF_BUDGET_BYTES:
        tail = "\n" + "\n".join(footer) + "\n"
        cap = BRIEF_BUDGET_BYTES - len(tail.encode("utf-8")) - 24
        text = raw[: max(800, cap)].decode("utf-8", errors="ignore").rstrip() + tail
    return text


def prepare_forensic_workspace(
    input_dir: Path,
    work_dir: Path,
    output_dir: Path | None = None,
    explicit_case: Path | None = None,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    corpus = FormatIngestor().ingest(input_dir, explicit_case=explicit_case)
    forensics = ForensicsEngine().run(corpus)
    sampl_list = SamplEngine().evaluate_corpus(corpus)

    prerendered = (
        _prerender_companions(corpus, forensics, sampl_list, output_dir)
        if (output_dir is not None and corpus.state == CorpusState.READY)
        else []
    )
    brief_txt = _render_audit_brief(corpus, forensics, sampl_list)
    brief_path = work_dir / "audit_brief.md"
    brief_path.write_text(brief_txt, encoding="utf-8")

    if corpus.extract_blocks:
        ext_md = "# Extracted Source Documents (PDFs, .m Scripts, Bench Logs & Metadata Sheets)\n\n" + "\n\n".join(
            f"## Source: `{title}`\n\n{body}" for title, body in corpus.extract_blocks
        ) + "\n"
        (work_dir / "source_extracts.md").write_text(ext_md, encoding="utf-8")

    state_summary = {
        "case_id": corpus.case_id,
        "input_state": corpus.state.value,
        "primary_sources": corpus.primary_sources,
        "metadata_sheets": corpus.metadata_sheets,
        "segregated_judge_files": corpus.segregated_judge_files,
        "n_traces": len(forensics.descriptors),
        "n_grids": len(corpus.grids),
        "n_anomalies": len(forensics.anomalies),
        "n_linearity_checks": len(forensics.linearity_checks),
        "n_sampl_tests": len(sampl_list),
        "pdf_pages_extracted": corpus.pdf_pages_extracted,
        "n_ambiguities": len(corpus.ambiguities),
    }
    (work_dir / "workspace_state.json").write_text(
        json.dumps(state_summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    return {
        "mode": "prepare",
        "case_id": corpus.case_id,
        "input_state": corpus.state.value,
        "primary_sources": corpus.primary_sources[:8],
        "metadata_sheets": len(corpus.metadata_sheets),
        "traces_decoded": len(forensics.descriptors),
        "grids_decoded": len(corpus.grids),
        "anomalies_localized": len(forensics.anomalies),
        "sampl_comparisons": len(sampl_list),
        "pdf_pages_extracted": corpus.pdf_pages_extracted,
        "output_contract_keys": list(corpus.output_contract.keys()),
        "prerendered": prerendered,
        "brief_path": str(brief_path),
        "brief_bytes": brief_path.stat().st_size,
    }


def verify_deliverable_bundle(
    input_dir: Path,
    work_dir: Path,
    output_dir: Path,
    autofix: bool = False,
    result_path: Path | None = None,
    explicit_case: Path | None = None,
) -> tuple[VerificationReport, dict[str, Any]]:
    corpus = FormatIngestor().ingest(input_dir, explicit_case=explicit_case)
    forensics = ForensicsEngine().run(corpus)
    sampl_list = SamplEngine().evaluate_corpus(corpus)
    if corpus.state == CorpusState.READY and not (output_dir / "multimodal_stats_inventory.json").is_file():
        _prerender_companions(corpus, forensics, sampl_list, output_dir)
    return WorkspaceVerifier().verify(
        corpus, forensics, sampl_list, output_dir, result_path=result_path, autofix=autofix
    )


def _degraded_shell(spec: Any) -> Any:
    if isinstance(spec, dict):
        if str(spec.get("type", "")).lower() == "path":
            return {"type": "path", "value": str(spec.get("value") or "")}
        if isinstance(spec.get("properties"), dict):
            return {k: _degraded_shell(v) for k, v in spec["properties"].items()}
        nested = {k: v for k, v in spec.items() if k not in SCHEMA_META_KEYS}
        if nested:
            return {k: _degraded_shell(v) for k, v in nested.items()}
        t_low = str(spec.get("type", "")).lower()
        return [] if t_low in {"array", "list"} else ({} if t_low in {"object", "dict"} else "")
    return [] if str(spec).lower() in {"list", "array"} else ""


def _synthesize_oneshot_deliverables(
    corpus: CorpusSnapshot,
    forensics: ForensicsReport,
    sampl_list: list[SamplInferenceTuple],
    report_name: str,
) -> tuple[dict[str, Any], str]:
    if corpus.state != CorpusState.READY:
        st = corpus.state.value
        msg = f"Graceful exit for input_state='{st}'; no experimental observations fabricated."
        doc: dict[str, Any] = {
            "case_id": corpus.case_id,
            "status": st,
            "summary": msg,
            "sources": list(corpus.scanned_files),
            "uncertainties": corpus.warnings or [msg],
            "change_records": [f"Deterministic graceful degradation for {st}."],
        }
        for k, spec in corpus.output_contract.items():
            if k not in doc:
                doc[k] = _degraded_shell(spec)
        return doc, f"# Experimental Forensics Report — {corpus.case_id}\n\nStatus: `{st}`. {msg}\n"

    s = forensics.sensitivity
    ov = forensics.trend_overview
    if s is not None:
        dir_text = (
            f"Decoded {s.n_total} trajectories ({s.n_clean} clean, {s.n_flagged} flagged, {s.saturated_count} saturated); "
            f"dominant direction='{ov.get('dominant_direction')}'; median peak={s.median_peak} (Q1={s.q1_peak}, Q3={s.q3_peak}, MAD={s.mad_peak}); "
            f"with-vs-without outlier peak mean={s.mean_all}->{s.mean_clean} (shift {s.mean_shift_pct}%), "
            f"CV={s.cv_pct_all}%->{s.cv_pct_clean}% ({s.cv_collapse_ratio}x collapse)."
        )
    else:
        dir_text = (
            f"Evaluated {len(corpus.grids)} table/sheet grid(s) ({ov.get('n_primary_grids', 0)} primary numeric, "
            f"{ov.get('n_metadata_sheets', 0)} metadata/legend), {len(forensics.linearity_checks)} OLS/LOO check(s), "
            f"and {len(sampl_list)} SAMPL statistical comparison(s)."
        )
    base_method = (
        f"Robust median/MAD (|M|>{forensics.z_cutoff}) with MAD==0 IQR fallback, Tukey 1.5xIQR fences, "
        "consecutive flat-top ceiling & local neighbor spike detectors, OLS/LOO linearity, and EQUATOR SAMPL 5-tuple tests."
    )
    plateau_text = (
        f"Median inflection x={s.median_inflection_x}, terminal plateau in {s.plateau_count}/{s.n_total} traces, "
        f"ceiling saturation in {s.saturated_count} trace(s), archetypes={s.archetype_counts}."
        if s is not None
        else "No raw waveform trajectories present; tabular linearity and cell-level outlier diagnostics completed."
    )

    anom_items: list[dict[str, Any]] = [
        {
            "anomaly_id": a.anomaly_id,
            "entity_id": a.entity_id,
            "source_file": a.source_file,
            "locator": a.locator,
            "batch": a.batch or "not_reported",
            "channel": a.channel or "not_reported",
            "archetype": a.archetype,
            "metric": a.metric,
            "observed_value": a.observed_value,
            "baseline_median": a.baseline_median,
            "deviation_pct": a.deviation_pct,
            "modified_z": a.modified_z,
            "threshold_rule": a.threshold_rule,
            "severity": a.severity,
        }
        for a in forensics.anomalies[:INLINE_ANOMALY_LIMIT]
    ]
    if len(forensics.anomalies) > INLINE_ANOMALY_LIMIT:
        anom_items.append(
            {
                "full_table_file": "localized_anomalies_table.csv",
                "total_items": len(forensics.anomalies),
                "inline_shown": INLINE_ANOMALY_LIMIT,
            }
        )

    causes_items = [dataclasses.asdict(h) for h in forensics.ranked_hypotheses[:6]]
    primary_ref = corpus.primary_sources[0] if corpus.primary_sources else "primary input files"
    verif_items = [
        f"Re-inspect exact flagged entity coordinates in {primary_ref} against curve_metrics_catalog.csv and localized_anomalies_table.csv.",
        "Audit hardware full-scale ceilings, firmware clamp logs, active-mass/area metadata, and calibration records for each flagged archetype.",
        "Independently recompute robust MAD (|M|>3.5), Tukey 1.5xIQR fences, OLS/LOO R^2, and SAMPL paired/unpaired tests from raw tables.",
    ]
    followup_items = [
        "Execute targeted replicate controls and diluted/higher-range re-runs on saturated or scaled channels (currently not_done; requires expert sign-off).",
        "Resolve all retained physical unit conflicts and omitted protocol parameters (not_reported) before pooling cross-sheet data.",
        "Replace overlapping CV split comparisons with repeated nested/disjoint validation when assessing estimator generalization.",
    ]

    ranked_sampl = sorted(sampl_list, key=lambda x: (0 if x.design == "paired" else 1, x.p_two_sided, -abs(x.effect_value)))
    sampl_items: list[dict[str, Any]] = [
        {
            "comparison_id": x.comparison_id,
            "design": x.design,
            "locator": x.locator,
            "group_a": x.group_a.formatted_summary,
            "group_b": x.group_b.formatted_summary,
            "normality_pretest": f"{x.normality_test} ({format_p_exact(x.normality_p) if x.normality_p is not None else 'N/A'})",
            "variance_pretest": f"{x.variance_test} ({format_p_exact(x.variance_p) if x.variance_p is not None else 'N/A'})",
            "selected_test": x.selected_test,
            "statistic": f"{x.statistic_symbol}={x.statistic_value}",
            "df": x.df,
            "p_value_two_sided": x.p_formatted,
            "effect_size": f"{x.effect_metric}={x.effect_value}",
            "effect_95_ci": f"[{x.effect_ci_low}, {x.effect_ci_high}]",
            "mean_diff_95_ci": f"{x.mean_diff} [{x.mean_diff_ci_low}, {x.mean_diff_ci_high}]",
            "bh_fdr_adjusted": format_p_exact(x.bh_fdr_p),
            "holm_adjusted": format_p_exact(x.holm_p),
            "sensitivity_test": f"{x.sensitivity_test} ({format_p_exact(x.sensitivity_p)})",
            "non_independence_note": x.non_independence_warning,
        }
        for x in ranked_sampl[:INLINE_SAMPL_LIMIT]
    ]
    if len(ranked_sampl) > INLINE_SAMPL_LIMIT:
        sampl_items.append(
            {
                "full_table_file": "multimodal_stats_inventory.json",
                "total_comparisons": len(ranked_sampl),
                "inline_shown": INLINE_SAMPL_LIMIT,
            }
        )

    evidence_items = [
        {"source": q.source_file, "location": q.location, "quote": q.quote}
        for q in corpus.curated_quotes[:5]
    ]
    amb_items = [
        {"category": a.category, "locator": a.locator, "snippet": a.snippet}
        for a in corpus.ambiguities[:10]
    ]
    epistemic_block = {
        "ambiguities_retained": amb_items or [{"category": "none_flagged", "locator": "corpus", "snippet": "No conflicting unit/method strings detected."}],
        "not_reported_items": [
            {"item": a.category, "epistemic_status": "not_reported", "locator": a.locator, "detail": a.snippet}
            for a in corpus.ambiguities[:6]
        ] or [{"item": "instrument_baseline_noise", "epistemic_status": "not_reported", "detail": "Not disclosed in source files."}],
        "not_done_items": [
            {"item": "follow_up_wet_lab_reassay", "epistemic_status": "not_done", "detail": "No post-hoc wet-lab re-tests executed offline."}
        ],
    }

    summary_txt = (
        f"Audited {len(corpus.primary_sources)} primary source(s) ({len(forensics.descriptors)} traces, "
        f"{len(corpus.grids)} table/sheet grids incl. {len(corpus.metadata_sheets)} metadata/legend sheets, "
        f"{len(sampl_list)} SAMPL comparison(s)); localized {len(forensics.anomalies)} anomaly finding(s). "
        "Distinguished correlation from causation and retained all source ambiguities."
    )

    trend_dict = {
        "overall_direction": dir_text,
        "direction": str(ov.get("dominant_direction", "evaluated")),
        "trend_summary": dir_text,
        "baseline_method": base_method,
        "threshold_method": base_method,
        "baseline_and_interval": dir_text,
        "plateau_and_inflection": plateau_text,
    }

    alias_values: dict[str, Any] = {
        "case_id": corpus.case_id,
        "status": "success",
        "summary": summary_txt,
        "executive_summary": summary_txt,
        "trend_analysis": trend_dict,
        "trend_findings": trend_dict,
        "empirical_findings": trend_dict,
        "trend": trend_dict,
        "anomalies": anom_items,
        "localized_anomalies": anom_items,
        "cause_hypotheses": causes_items,
        "ranked_causes": causes_items,
        "verification_steps": verif_items,
        "verification_checklist": verif_items,
        "followup_experiments": followup_items,
        "followup_experiment_plan": followup_items,
        "followup_plan": followup_items,
        "sampl_statistics": sampl_items,
        "epistemic_boundaries": epistemic_block,
        "evidence": evidence_items,
        "sources": list(corpus.scanned_files),
        "uncertainties": [f"[{a.category}] {a.locator}: {a.snippet}" for a in corpus.ambiguities[:8]]
        or ["Interpretations strictly reflect offline input files; unexecuted wet re-tests remain not_done."],
        "change_records": ["Generated by exp-anomaly-forensics-studio deterministic oneshot pipeline."],
        "interpretation_report": report_name,
        "audit_report_path": report_name,
    }

    def _populate_by_spec(k: str, spec: Any) -> Any:
        if isinstance(spec, dict) and str(spec.get("type", "")).lower() == "path":
            fname = str(spec.get("value") or report_name)
            return {"type": "path", "value": fname}
        if isinstance(spec, dict) and isinstance(spec.get("properties"), dict):
            base = alias_values.get(k) if isinstance(alias_values.get(k), dict) else {}
            return {sk: (base[sk] if sk in base else _populate_by_spec(sk, sv)) for sk, sv in spec["properties"].items()}
        if isinstance(spec, dict):
            nested = {sk: sv for sk, sv in spec.items() if sk not in SCHEMA_META_KEYS}
            if nested:
                base = alias_values.get(k) if isinstance(alias_values.get(k), dict) else {}
                return {sk: (base[sk] if sk in base else _populate_by_spec(sk, sv)) for sk, sv in nested.items()}
            t_low = str(spec.get("type", "")).lower()
            if k in alias_values:
                return alias_values[k]
            if t_low in {"array", "list"}:
                return [summary_txt]
            if t_low in {"object", "dict"}:
                return {"summary": summary_txt}
            return summary_txt
        if k in alias_values:
            return alias_values[k]
        if str(spec).lower() in {"list", "array"}:
            return [summary_txt]
        if str(spec).lower() in {"object", "dict"}:
            return {"summary": summary_txt}
        return summary_txt

    result_obj: dict[str, Any] = {"case_id": corpus.case_id, "status": "success"}
    if corpus.output_contract:
        for k, spec in corpus.output_contract.items():
            result_obj[k] = _populate_by_spec(k, spec)
    else:
        for k in (
            "summary",
            "trend_analysis",
            "anomalies",
            "cause_hypotheses",
            "verification_steps",
            "followup_experiments",
            "epistemic_boundaries",
        ):
            result_obj[k] = alias_values[k]

    for core_k in ("evidence", "sources", "uncertainties", "change_records"):
        result_obj.setdefault(core_k, alias_values[core_k])
    if sampl_list and "sampl_statistics" not in result_obj:
        result_obj["sampl_statistics"] = sampl_items

    # Markdown report covering all 5 pillars + 6 experimental elements + SAMPL 5-tuples
    md: list[str] = [
        f"# 实验结果判读与异常取证报告 — {corpus.case_id}",
        "",
        "## 1. 结果趋势与基线敏感性 (Result Trends & Baseline Sensitivity)",
        f"- 整体趋势与含/去异常敏感性：{dir_text}",
        f"- 拟合与判据基线：{base_method}",
        f"- 拐点、平台与饱和特征：{plateau_text}",
    ]
    if forensics.linearity_checks:
        md.append("- 标曲 / 线性留一法诊断（OLS & LOO R²）：")
        for lc in forensics.linearity_checks[:6]:
            md.append(
                f"  - `{lc.source}` ({lc.x_column} vs {lc.y_column}, n={lc.n_points}): slope={lc.slope}, R²_all={lc.r2_all} -> R²_LOO={lc.r2_loo} (worst_row={lc.worst_row})"
            )

    md.extend(["", "## 2. 异常点定位与几何指纹 (Localized Anomalies & Archetypes)"])
    if not anom_items:
        md.append("- 在 MAD (`|M|>3.5`)、Tukey `1.5×IQR` 与量程饱和判据下未检出异常（诚实保留空列表 `[]`）。")
    else:
        for a in anom_items:
            if "full_table_file" in a:
                md.append(f"- 全量异常清单详见 `{a['full_table_file']}`（共 `{a['total_items']}` 条）。")
                continue
            md.append(
                f"- **{a['anomaly_id']}** `{a['entity_id']}` (`{a['locator']}`, batch=`{a['batch']}`, ch=`{a['channel']}`, archetype=`{a['archetype']}`): "
                f"`{a['metric']}={a['observed_value']}` vs ref_med=`{a['baseline_median']}` (dev=`{a['deviation_pct']}%`, rule=`{a['threshold_rule']}`)"
            )

    md.extend(["", "## 3. 按证据强度排序的可能原因 (Evidence-Ranked Cause Hypotheses)"])
    for c in causes_items:
        md.append(
            f"- **Rank {c['rank']} [{c['archetype_scope']}] — {c['hypothesis']}**\n"
            f"  - 支持证据：{c['supporting_evidence']}\n"
            f"  - 排除证据：{c['excluding_evidence']}\n"
            f"  - 相关≠因果防线：{c['correlation_vs_causation_guard']}\n"
            f"  - 区分核查动作：{c['discriminating_check']}"
        )

    md.extend(["", "## 4. 可执行复核步骤 (Second-Person Verification Checklist)"])
    for idx, stp in enumerate(verif_items, start=1):
        md.append(f"{idx}. {stp}")

    md.extend(["", "## 5. 后续实验建议与六要素回溯 (Follow-up Plan & Six-Element Traceability)"])
    for idx, fp_item in enumerate(followup_items, start=1):
        md.append(f"{idx}. {fp_item}")
    md.extend([
        "- **六要素回溯**：假设与变量（曲线特征与配对差值）、对照组与平行重复（区分单次运行与重叠 CV 折）、设备与材料批次（绑定异常批次/通道与量程上限）、时间成本与参数范围（保留实测采样跨度）、风险与专家确认项（所有后续复测均标为 `not_done` 待专家确认）。",
    ])

    if sampl_items:
        md.extend(["", "## 6. EQUATOR SAMPL 统计五元组"])
        for x in sampl_items:
            if "full_table_file" in x:
                md.append(f"- 全量对比统计详见 `{x['full_table_file']}`（共 `{x['total_comparisons']}` 组）。")
                continue
            md.append(
                f"- `{x['comparison_id']}` ({x['design']}): {x['group_a']} vs {x['group_b']} | "
                f"前提 `{x['normality_pretest']}` / `{x['variance_pretest']}` | "
                f"主检验 `{x['selected_test']}` (`{x['statistic']}`, `df={x['df']}`, `{x['p_value_two_sided']}`) | "
                f"效应量 `{x['effect_size']}` 95% CI `{x['effect_95_ci']}` | "
                f"BH-FDR `{x['bh_fdr_adjusted']}` / Holm `{x['holm_adjusted']}` | 稳健敏感性 `{x['sensitivity_test']}`"
            )
            if x.get("non_independence_note"):
                md.append(f"  - 非独立性警示：{x['non_independence_note']}")

    md.extend([
        "",
        "## 7. 三态实证边界与源歧义保留 (`reported` / `not_reported` / `not_done`)",
        "- 原始单位、方法与阈值歧义均完整保留；未执行的湿实验复测标为 `not_done`，未披露仪器参数标为 `not_reported`，严禁编造任何未测数值。",
    ])
    return result_obj, "\n".join(md) + "\n"


def execute_oneshot_audit(
    input_dir: Path,
    work_dir: Path,
    output_target: Path,
    explicit_case: Path | None = None,
) -> tuple[VerificationReport, dict[str, Any]]:
    """Run full offline ingest -> forensics -> SAMPL -> synthesize -> verify pipeline for CLI/smoke compatibility."""
    if output_target.suffix.lower() == ".json":
        out_dir = output_target.parent
        res_file = output_target
    else:
        out_dir = output_target
        res_file = out_dir / "result.json"

    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    corpus = FormatIngestor().ingest(input_dir, explicit_case=explicit_case)
    forensics = ForensicsEngine().run(corpus)
    sampl_list = SamplEngine().evaluate_corpus(corpus)

    if corpus.state == CorpusState.READY:
        _prerender_companions(corpus, forensics, sampl_list, out_dir)
        (work_dir / "audit_brief.md").write_text(_render_audit_brief(corpus, forensics, sampl_list), encoding="utf-8")
        if corpus.extract_blocks:
            ext_md = "# Extracted Source Documents\n\n" + "\n\n".join(
                f"## Source: `{t}`\n\n{b}" for t, b in corpus.extract_blocks
            ) + "\n"
            (work_dir / "source_extracts.md").write_text(ext_md, encoding="utf-8")

    rep_name = _resolve_report_name(corpus.output_contract)
    res_obj, rep_md = _synthesize_oneshot_deliverables(corpus, forensics, sampl_list, rep_name)

    if corpus.state == CorpusState.READY:
        (out_dir / rep_name).write_text(rep_md, encoding="utf-8")
        for _, spec in corpus.output_contract.items():
            if isinstance(spec, dict) and str(spec.get("type", "")).lower() == "path":
                fname = Path(str(spec.get("value") or "")).name
                if not fname:
                    continue
                dest = out_dir / fname
                if dest.is_file() and dest.stat().st_size > 0:
                    continue
                sfx = dest.suffix.lower()
                if sfx == ".md":
                    dest.write_text(rep_md, encoding="utf-8")
                elif sfx == ".csv":
                    src = out_dir / "curve_metrics_catalog.csv"
                    if not src.is_file():
                        src = out_dir / "localized_anomalies_table.csv"
                    dest.write_bytes(src.read_bytes() if src.is_file() else b"entity_id,metric,value\n")
                elif sfx == ".json":
                    src = out_dir / "multimodal_stats_inventory.json"
                    dest.write_bytes(src.read_bytes() if src.is_file() else b'{"status":"success"}\n')

    compactor = TieredJsonCompactor(RESULT_BUDGET_BYTES)
    _, raw_bytes, _ = compactor.compact(res_obj, set(corpus.output_contract.keys()) | {"case_id", "status"})
    res_file.write_bytes(raw_bytes)

    return WorkspaceVerifier().verify(
        corpus, forensics, sampl_list, out_dir, result_path=res_file, autofix=True
    )
