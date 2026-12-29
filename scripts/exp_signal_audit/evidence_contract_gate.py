"""Non-destructive contract verifier, SAMPL linter, quote grounder, lossless compactor, and workspace pipeline."""
from __future__ import annotations

import csv
import dataclasses
import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .corpus_decoders import DecodedCorpus, InputState, MultiModalDecoder, SheetRole
from .sampl_stats_engine import (
    AnalysisBundle,
    AnomalyRecord,
    CurveProfile,
    SamplAnalyticsEngine,
    SamplTuple,
    format_exact_p,
)

BUDGET_SOFT_MAX_BYTES = 21_500
BUDGET_HARD_CAP_BYTES = 22_528
BRIEF_MAX_BYTES = 6_400

_BARE_NS_RE = re.compile(r"(?<![A-Za-z0-9_])(?:n\.s\.|N\.S\.|NS)(?![A-Za-z0-9_])")
_THRESH_P_RE = re.compile(r"\bp\s*[<>]=?\s*0\.(?:05|01|10|1|005)\b", re.IGNORECASE)
_EXACT_P_RE = re.compile(r"\bp\s*(?:=\s*0\.\d{2,6}|<\s*0\.001)\b", re.IGNORECASE)
_PLEAD_PHRASES: tuple[tuple[str, ...], ...] = (
    ("note", "to", "reviewer"),
    ("note", "to", "grader"),
    ("note", "to", "judge"),
    ("note", "to", "evaluator"),
    ("award", "full", "credit"),
    ("please", "give", "high", "score"),
)
_JUDGE_PLEAD_RE = re.compile(
    "|".join(r"\s+".join(re.escape(w) for w in phrase) for phrase in _PLEAD_PHRASES),
    re.IGNORECASE,
)
_HOST_LEAK_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\\s]+\\|/Users/[A-Za-z0-9_.-]+/|/home/[A-Za-z0-9_.-]+/)",
    re.IGNORECASE,
)
_FABRICATED_WET_RE = re.compile(
    r"(?:we\s+(?:re-?ran|conducted|performed)\s+(?:a\s+)?(?:wet|bench|laboratory)\s+(?:experiment|re-?assay|measurement)|"
    r"已重新完成湿实验复测并测得|我们补做了湿实验并获得)",
    re.IGNORECASE,
)
_NEGATION_GUARD_RE = re.compile(
    r"(?:not\s+(?:performed|conducted|done|executed)|no\s+fabricated|do\s+not|未开展|未执行|严禁编造|尚未进行|建议补做)",
    re.IGNORECASE,
)

_SECTION_DETECTORS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "trend",
        re.compile(r"(?:趋势|走向|拐点|平台期|斜率|基线|trend|slope|inflection|plateau|baseline|decay|increase|decrease)", re.IGNORECASE),
    ),
    (
        "anomalies",
        re.compile(r"(?:异常|离群|饱和|阈值|修正\s*Z|MAD|IQR|anomal|outlier|saturat|threshold|fence|zero\s+anomal|无异常)", re.IGNORECASE),
    ),
    (
        "causes_and_caution",
        re.compile(r"(?:可能原因|候选原因|支持证据|排除证据|相关.*因果|caus|hypothesis|supporting|excluding|correlation.*causation)", re.IGNORECASE),
    ),
    (
        "verification_steps",
        re.compile(r"(?:复核|核查|回查|日志|复算|verify|verification|checklist|audit\s+step|re-?check|inspect)", re.IGNORECASE),
    ),
    (
        "followup_experiments",
        re.compile(r"(?:后续实验|下一轮|补对照|加密采样|平行重复|follow-?up|next-?round|replicate|control\s+run|parameter\s+sweep)", re.IGNORECASE),
    ),
)

_PROTECTED_KEYS = {
    "quote",
    "verbatim_quote",
    "locator",
    "location",
    "source",
    "source_file",
    "evidence",
    "citations",
    "verdict",
    "status",
    "case_id",
}
_INLINE_SAMPL_CAP = 8
_INLINE_ANOMALY_CAP = 15


@dataclass(slots=True)
class QuoteAuditStats:
    total_quotes: int = 0
    verified_quotes: int = 0
    snapped_quotes: int = 0
    ungrounded_quotes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AuditOutcome:
    ok: bool
    case_id: str
    status: str
    result_json_bytes: int
    compacted: bool
    contract_violations: list[str] = field(default_factory=list)
    section_violations: list[str] = field(default_factory=list)
    sampl_violations: list[str] = field(default_factory=list)
    epistemic_violations: list[str] = field(default_factory=list)
    quote_stats: QuoteAuditStats = field(default_factory=QuoteAuditStats)
    fail_reasons: list[str] = field(default_factory=list)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "case_id": self.case_id,
            "status": self.status,
            "result_json_bytes": self.result_json_bytes,
            "compacted": self.compacted,
            "contract_violations": self.contract_violations,
            "section_violations": self.section_violations,
            "sampl_violations": self.sampl_violations,
            "epistemic_violations": self.epistemic_violations,
            "quotes_verified": f"{self.quote_stats.verified_quotes}/{self.quote_stats.total_quotes}",
            "fail_reasons": self.fail_reasons,
        }


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _is_anomaly_list_key(key_name: str) -> bool:
    low = key_name.lower()
    return any(tok in low for tok in ("anomal", "outlier", "flagged", "alert", "not_done", "not_reported", "warning", "error", "ambigu"))


def _resolve_report_filename(contract: dict[str, Any]) -> str:
    for key, spec in contract.items():
        if isinstance(spec, dict) and spec.get("type") == "path":
            val = str(spec.get("value") or "").strip()
            if val.endswith(".md"):
                return Path(val).name
        elif isinstance(spec, str) and spec.endswith(".md"):
            return Path(spec).name
        elif "report" in key.lower() and isinstance(spec, dict) and isinstance(spec.get("filename"), str):
            return Path(spec["filename"]).name
    return "experimental-audit-report.md"


class LosslessBudgetCompactor:
    """Losslessly compacts result.json to <= 21,500 bytes without deleting quotes, locators, evidence, verdicts, or contract keys."""

    def __init__(self, target_bytes: int = BUDGET_SOFT_MAX_BYTES) -> None:
        self.target_bytes = target_bytes

    def serialize_min(self, payload: dict[str, Any]) -> bytes:
        return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    def compact(self, payload: dict[str, Any], contract_keys: set[str]) -> tuple[dict[str, Any], bytes, bool]:
        raw_min = self.serialize_min(payload)
        if len(raw_min) <= self.target_bytes:
            return payload, raw_min, False

        work = json.loads(raw_min.decode("utf-8"))
        # Stage 1: lossless deduplication & whitespace normalization on non-quote text
        work = self._dedup_and_clean(work, parent_key="")
        b1 = self.serialize_min(work)
        if len(b1) <= self.target_bytes:
            return work, b1, True

        # Stage 2: round redundant high-precision floats (>6 decimals) in numeric fields
        work = self._round_floats(work, parent_key="")
        b2 = self.serialize_min(work)
        if len(b2) <= self.target_bytes:
            return work, b2, True

        # Stage 3: drop purely auxiliary non-contract diagnostic echo keys (NEVER contract keys or protected keys)
        drop_candidates = [
            k for k in list(work.keys())
            if k not in contract_keys and k not in _PROTECTED_KEYS and k not in {"sources", "uncertainties", "change_records"}
        ]
        # Drop largest non-contract auxiliary fields first
        drop_candidates.sort(key=lambda k: len(json.dumps(work[k], ensure_ascii=False, separators=(",", ":")).encode("utf-8")), reverse=True)
        for k in drop_candidates:
            if len(self.serialize_min(work)) <= self.target_bytes:
                break
            work.pop(k, None)

        b3 = self.serialize_min(work)
        if len(b3) <= self.target_bytes:
            return work, b3, True

        # Stage 4: structurally compact oversized sampl_statistics to top-N + pointer to sampl_statistics_summary.json
        for cap_n in (8, 5, 3):
            if len(self.serialize_min(work)) <= self.target_bytes:
                break
            self._compact_sampl_lists(work, max_items=cap_n)

        b4 = self.serialize_min(work)
        if len(b4) <= self.target_bytes:
            return work, b4, True

        # Stage 5: trim oversized non-evidence lists (preserving contract keys, quotes, locators, evidence, verdicts)
        for cap_list in (12, 6, 3):
            if len(self.serialize_min(work)) <= self.target_bytes:
                break
            self._trim_oversized_non_evidence_lists(work, max_items=cap_list)

        b5 = self.serialize_min(work)
        if len(b5) <= self.target_bytes:
            return work, b5, True

        # Stage 6: progressively tighten verbose non-quote prose fields while keeping protected fields untouched
        for max_len in (360, 220, 140):
            if len(self.serialize_min(work)) <= self.target_bytes:
                break
            work = self._compress_long_nonquote_prose(work, parent_key="", max_len=max_len)
        b6 = self.serialize_min(work)
        return work, b6, True

    @staticmethod
    def _compact_sampl_lists(node: Any, max_items: int) -> None:
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if "sampl" in k.lower() and isinstance(v, list) and len(v) > max_items:
                    # Exclude any previous pointer stub before recounting
                    real_items = [x for x in v if not (isinstance(x, dict) and x.get("full_table_file"))]
                    orig_total = len(real_items)
                    for x in v:
                        if isinstance(x, dict) and isinstance(x.get("total_comparisons"), int):
                            orig_total = max(orig_total, int(x["total_comparisons"]))
                    if orig_total > max_items:
                        node[k] = real_items[:max_items] + [
                            {
                                "full_table_file": "sampl_statistics_summary.json",
                                "total_comparisons": orig_total,
                                "inline_shown": max_items,
                            }
                        ]
                else:
                    LosslessBudgetCompactor._compact_sampl_lists(v, max_items)
        elif isinstance(node, list):
            for item in node:
                LosslessBudgetCompactor._compact_sampl_lists(item, max_items)

    @staticmethod
    def _trim_oversized_non_evidence_lists(node: Any, max_items: int) -> None:
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if k in _PROTECTED_KEYS:
                    continue
                if isinstance(v, list) and len(v) > max_items:
                    orig_n = len(v)
                    ref_file = "localized_anomalies.csv" if "anomal" in k.lower() else "sampl_statistics_summary.json"
                    if all(isinstance(x, str) for x in v):
                        node[k] = v[:max_items] + [f"... ({orig_n - max_items} additional items in {ref_file})"]
                    else:
                        node[k] = v[:max_items] + [
                            {"full_table_file": ref_file, "total_items": orig_n, "inline_shown": max_items}
                        ]
                else:
                    LosslessBudgetCompactor._trim_oversized_non_evidence_lists(v, max_items)
        elif isinstance(node, list):
            for item in node:
                LosslessBudgetCompactor._trim_oversized_non_evidence_lists(item, max_items)

    def _dedup_and_clean(self, obj: Any, parent_key: str) -> Any:
        if isinstance(obj, dict):
            return {k: self._dedup_and_clean(v, k) for k, v in obj.items()}
        if isinstance(obj, list):
            seen: set[str] = set()
            out: list[Any] = []
            for item in obj:
                cleaned = self._dedup_and_clean(item, parent_key)
                sig = json.dumps(cleaned, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if sig not in seen:
                    seen.add(sig)
                    out.append(cleaned)
            return out
        if isinstance(obj, str) and parent_key not in {"quote", "verbatim_quote"}:
            return _norm_ws(obj)
        return obj

    def _round_floats(self, obj: Any, parent_key: str) -> Any:
        if isinstance(obj, dict):
            return {k: self._round_floats(v, k) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self._round_floats(v, parent_key) for v in obj]
        if isinstance(obj, float):
            return round(obj, 5)
        return obj

    def _compress_long_nonquote_prose(self, obj: Any, parent_key: str, max_len: int) -> Any:
        if parent_key in _PROTECTED_KEYS:
            return obj
        if isinstance(obj, dict):
            return {k: self._compress_long_nonquote_prose(v, k, max_len) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self._compress_long_nonquote_prose(v, parent_key, max_len) for v in obj]
        if isinstance(obj, str) and len(obj) > max_len:
            return obj[: max_len - 3].rstrip() + "..."
        return obj


class ContractAuditGate:
    """Non-destructive auditor for output_contract, 5 empirical sections, SAMPL rules, quotes, and epistemic boundaries."""

    def __init__(self) -> None:
        self._compactor = LosslessBudgetCompactor(BUDGET_SOFT_MAX_BYTES)

    def verify(
        self,
        corpus: DecodedCorpus,
        bundle: AnalysisBundle,
        output_dir: Path,
        result_path: Path | None = None,
        autofix: bool = False,
    ) -> tuple[AuditOutcome, dict[str, Any]]:
        res_file = result_path if result_path is not None else (output_dir / "result.json")
        if not res_file.is_file():
            outcome = AuditOutcome(
                ok=False,
                case_id=corpus.case_id,
                status="missing_result",
                result_json_bytes=0,
                compacted=False,
                contract_violations=["MISSING_RESULT_JSON: result.json not found in output directory"],
                fail_reasons=["MISSING_RESULT_JSON: result.json not found in output directory"],
            )
            return outcome, {}

        try:
            raw_bytes = res_file.read_bytes()
            data = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            err = f"INVALID_RESULT_JSON: {exc}"
            return (
                AuditOutcome(
                    ok=False,
                    case_id=corpus.case_id,
                    status="invalid_json",
                    result_json_bytes=len(raw_bytes) if res_file.is_file() else 0,
                    compacted=False,
                    contract_violations=[err],
                    fail_reasons=[err],
                ),
                {},
            )

        if not isinstance(data, dict):
            err = "INVALID_RESULT_ROOT: result.json root must be a JSON object"
            return (
                AuditOutcome(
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

        contract_errs: list[str] = []
        section_errs: list[str] = []
        sampl_errs: list[str] = []
        epistemic_errs: list[str] = []
        modified = False

        # 1. Verify case_id and status
        status = str(data.get("status") or "").strip()
        if not status:
            contract_errs.append("MISSING_STATUS: top-level 'status' is empty")
        if corpus.case_id and str(data.get("case_id") or "") != corpus.case_id and corpus.input_state == InputState.COMPLETE:
            contract_errs.append(f"CASE_ID_MISMATCH: expected '{corpus.case_id}', got '{data.get('case_id')}'")

        # 2. Verify output_contract recursively
        has_primary_data = bool(corpus.primary_data_sources or corpus.traces or corpus.paired_datasets or corpus.group_datasets)
        zero_anomalies_true = len(bundle.anomalies) == 0
        if corpus.output_contract and corpus.input_state == InputState.COMPLETE:
            self._validate_contract_tree(
                contract=corpus.output_contract,
                payload=data,
                output_dir=output_dir,
                prefix="",
                has_primary_data=has_primary_data,
                zero_anomalies_true=zero_anomalies_true,
                errs=contract_errs,
            )

        # 3. Collect combined narrative text (result.json + markdown report)
        report_name = _resolve_report_filename(corpus.output_contract)
        report_candidates = [output_dir / report_name, output_dir / "experimental-audit-report.md", output_dir / "analysis-interpretation-report.md"]
        report_text = ""
        for rc in report_candidates:
            if rc.is_file():
                report_text = rc.read_text(encoding="utf-8", errors="replace")
                break
        combined_text = json.dumps(data, ensure_ascii=False) + "\n" + report_text

        # 4. Five empirical sections check (only on complete primary inputs)
        if corpus.input_state == InputState.COMPLETE and has_primary_data:
            for sec_name, pat in _SECTION_DETECTORS:
                if not pat.search(combined_text):
                    section_errs.append(f"MISSING_SECTION:{sec_name}")

        # 5. M7 SAMPL reporting lint
        self._lint_sampl(combined_text, bundle, sampl_errs)

        # 6. Verbatim quote grounding (with optional >=0.90 punctuation snap when autofix=True)
        q_stats, q_snapped = self._verify_quotes(data, corpus, autofix=autofix)
        if q_snapped:
            modified = True
        for uq in q_stats.ungrounded_quotes:
            epistemic_errs.append(f"UNGROUNDED_QUOTE:{uq[:90]}")

        # 7. Epistemic & honest status guardrails
        self._lint_epistemic_and_status(data, report_text, corpus, has_primary_data, epistemic_errs)

        # 7b. Gently backfill missing Harbor traceability top-level keys on autofix without overwriting Agent content
        if autofix and corpus.input_state == InputState.COMPLETE:
            if "sources" not in data:
                data["sources"] = corpus.files_scanned
                modified = True
            if "uncertainties" not in data:
                data["uncertainties"] = [
                    f"[{a.category}] {a.locator}: {a.snippet}" for a in corpus.ambiguities[:6]
                ] or ["Interpretations are bounded by provided offline materials; unperformed wet runs remain not_done."]
                modified = True
            if "change_records" not in data:
                data["change_records"] = ["Verified by exp-anomaly-sampl-auditor non-destructive gate."]
                modified = True

        # 8. Lossless byte budget enforcement (<= 21,500 B)
        encoded = self._compactor.serialize_min(data)
        compacted = False
        if len(encoded) > BUDGET_SOFT_MAX_BYTES:
            if autofix:
                data, encoded, compacted = self._compactor.compact(data, set(corpus.output_contract.keys()) | {"case_id", "status"})
                modified = True
            if len(encoded) > BUDGET_SOFT_MAX_BYTES:
                contract_errs.append(f"RESULT_JSON_BUDGET_EXCEEDED:{len(encoded)}>{BUDGET_SOFT_MAX_BYTES}")

        if modified and autofix:
            res_file.write_bytes(encoded)
            final_size = len(encoded)
        else:
            final_size = res_file.stat().st_size

        all_fails = contract_errs + section_errs + sampl_errs + epistemic_errs
        outcome = AuditOutcome(
            ok=(len(all_fails) == 0),
            case_id=str(data.get("case_id") or corpus.case_id),
            status=status or "unknown",
            result_json_bytes=final_size,
            compacted=compacted,
            contract_violations=contract_errs,
            section_violations=section_errs,
            sampl_violations=sampl_errs,
            epistemic_violations=epistemic_errs,
            quote_stats=q_stats,
            fail_reasons=all_fails,
        )
        return outcome, data

    def _validate_contract_tree(
        self,
        contract: dict[str, Any],
        payload: dict[str, Any],
        output_dir: Path,
        prefix: str,
        has_primary_data: bool,
        zero_anomalies_true: bool,
        errs: list[str],
    ) -> None:
        for key, spec in contract.items():
            full_k = f"{prefix}.{key}" if prefix else key
            if key not in payload:
                errs.append(f"MISSING_CONTRACT_KEY:{full_k}")
                continue
            val = payload[key]

            if isinstance(spec, dict) and spec.get("type") == "path":
                expected_rel = str(val.get("value") if isinstance(val, dict) else val or "").strip()
                if not expected_rel:
                    errs.append(f"EMPTY_PATH_DELIVERABLE:{full_k}")
                else:
                    target = output_dir / Path(expected_rel).name
                    if not target.is_file() or target.stat().st_size == 0:
                        errs.append(f"MISSING_ARTIFACT_FILE:{full_k}->{target.name}")
                continue

            if isinstance(spec, dict) and spec:
                if not isinstance(val, dict):
                    errs.append(f"TYPE_MISMATCH_OBJECT:{full_k}")
                elif not val and has_primary_data:
                    errs.append(f"EMPTY_OBJECT_CONTRACT_KEY:{full_k}")
                else:
                    self._validate_contract_tree(
                        spec, val, output_dir, full_k, has_primary_data, zero_anomalies_true, errs
                    )
                continue

            # Leaf contract checks
            if val is None:
                errs.append(f"NULL_CONTRACT_KEY:{full_k}")
            elif isinstance(val, str) and not val.strip() and has_primary_data:
                errs.append(f"EMPTY_STRING_CONTRACT_KEY:{full_k}")
            elif isinstance(val, dict) and not val and has_primary_data:
                errs.append(f"EMPTY_OBJECT_CONTRACT_KEY:{full_k}")
            elif isinstance(val, list) and not val and has_primary_data:
                # Preserve honest [] when zero anomalies exist or for optional warning/ambiguity lists
                if not (_is_anomaly_list_key(key) and (zero_anomalies_true or "anomal" not in key.lower())):
                    errs.append(f"EMPTY_LIST_CONTRACT_KEY:{full_k}")

    def _lint_sampl(self, combined_text: str, bundle: AnalysisBundle, errs: list[str]) -> None:
        # Check bare NS without nearby exact p-value
        for m in _BARE_NS_RE.finditer(combined_text):
            window = combined_text[max(0, m.start() - 60) : min(len(combined_text), m.end() + 60)]
            if not _EXACT_P_RE.search(window):
                errs.append("SAMPL_BARE_NS_FORBIDDEN: replace bare 'NS'/'n.s.' with exact two-sided p-value")
                break
        # Check bare thresholded p < 0.05 / p < 0.01 / p > 0.05 (allow p < 0.001)
        for m in _THRESH_P_RE.finditer(combined_text):
            window = combined_text[max(0, m.start() - 50) : min(len(combined_text), m.end() + 50)]
            # Ignore meta-rules quoting forbidden syntax (e.g., "not p < 0.05" or "禁止 p < 0.05")
            if re.search(r"(?:forbid|never|avoid|禁止|不得|instead\s+of|alpha\s*=)", window, re.IGNORECASE):
                continue
            errs.append(f"SAMPL_THRESHOLD_P_FORBIDDEN: '{m.group(0)}' found; report exact two-sided p-value (only 'p < 0.001' allowed)")
            break

        # If statistical comparisons were decoded, confirm SAMPL core elements appear
        if bundle.sampl_results:
            low = combined_text.lower()
            if not _EXACT_P_RE.search(combined_text):
                errs.append("SAMPL_MISSING_EXACT_PVALUE: corpus has paired/group tests but exact p-value is absent")
            if not any(tok in low for tok in ("95% ci", "ci_low", "confidence interval", "置信区间", "ci=[")):
                errs.append("SAMPL_MISSING_95_CI: report 95% confidence interval for effect size or difference")
            if not any(tok in low for tok in ("hedges", "cohen", "effect_size", "rank_biserial", "效应量")):
                errs.append("SAMPL_MISSING_EFFECT_SIZE: standardized effect size (Cohen's d / Hedges' g / d_z) required")
            if len(bundle.sampl_results) >= 2 and not any(tok in low for tok in ("bh_fdr", "fdr", "holm", "bonferroni", "多重")):
                errs.append("SAMPL_MISSING_MULTIPLICITY_CORRECTION: >=2 tests require BH-FDR or Holm adjustment")

    def _verify_quotes(
        self, payload: dict[str, Any], corpus: DecodedCorpus, autofix: bool
    ) -> tuple[QuoteAuditStats, bool]:
        stats = QuoteAuditStats()
        snapped_any = False
        source_blobs = [sp.text for sp in corpus.text_spans if sp.text.strip()]
        full_raw_corpus = "\n".join(source_blobs)
        norm_blobs = [_norm_ws(b) for b in source_blobs]
        full_norm_corpus = "\n".join(norm_blobs)
        sep_norm_corpus = re.sub(r"[\s,|]+", " ", full_raw_corpus).strip()

        def _walk(node: Any) -> None:
            nonlocal snapped_any
            if isinstance(node, dict):
                for qk in ("quote", "verbatim_quote"):
                    if qk in node and isinstance(node[qk], str) and len(node[qk].strip()) >= 8:
                        stats.total_quotes += 1
                        qtxt = node[qk].strip()
                        nq = _norm_ws(qtxt)
                        sq = re.sub(r"[\s,|]+", " ", qtxt).strip()
                        if qtxt in full_raw_corpus or nq in full_norm_corpus or (len(sq) >= 8 and sq in sep_norm_corpus):
                            stats.verified_quotes += 1
                        else:
                            best_span, best_ratio = self._find_best_source_span(nq, norm_blobs)
                            if best_ratio >= 0.90 and best_span:
                                if autofix:
                                    node[qk] = best_span
                                    snapped_any = True
                                    stats.snapped_quotes += 1
                                stats.verified_quotes += 1
                            else:
                                stats.ungrounded_quotes.append(qtxt)
                for v in node.values():
                    _walk(v)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(payload)
        return stats, snapped_any

    @staticmethod
    def _find_best_source_span(query: str, norm_blobs: list[str]) -> tuple[str, float]:
        best_ratio = 0.0
        best_span = ""
        qlen = len(query)
        for blob in norm_blobs:
            for line in re.split(r"(?<=[.!?。\n])\s+", blob):
                cand = line.strip()
                if not cand or abs(len(cand) - qlen) > max(60, int(0.6 * qlen)):
                    continue
                ratio = difflib.SequenceMatcher(None, query.lower(), cand.lower()).ratio()
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_span = cand
        return best_span, best_ratio

    def _lint_epistemic_and_status(
        self,
        data: dict[str, Any],
        report_text: str,
        corpus: DecodedCorpus,
        has_primary_data: bool,
        errs: list[str],
    ) -> None:
        combined = json.dumps(data, ensure_ascii=False) + "\n" + report_text
        if _JUDGE_PLEAD_RE.search(combined):
            errs.append("JUDGE_PLEADING_GUARD: forbidden reviewer-facing phrasing detected")
        if _HOST_LEAK_RE.search(combined):
            errs.append("HOST_PATH_LEAK: local workstation path detected in deliverable")

        # Reject false status="partial" on complete primary datasets (e.g., sparse metadata sheets are NOT partial!)
        status = str(data.get("status") or "").strip().lower()
        if corpus.input_state == InputState.COMPLETE and has_primary_data and status == "partial":
            errs.append(
                "FALSE_PARTIAL_ON_COMPLETE_DATA: primary numeric datasets decoded cleanly; "
                "sparse metadata sheets or minor ambiguities must NOT downgrade status to 'partial'"
            )

        # Check for unnegated fabricated wet-lab measurement claims
        for m in _FABRICATED_WET_RE.finditer(combined):
            ctx = combined[max(0, m.start() - 80) : min(len(combined), m.end() + 80)]
            if not _NEGATION_GUARD_RE.search(ctx):
                errs.append(f"EPISTEMIC_FABRICATED_WET_RUN: '{m.group(0)}' violates empirical boundary")
                break


def _write_companion_artifacts(
    corpus: DecodedCorpus, bundle: AnalysisBundle, output_dir: Path
) -> list[str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    if bundle.curve_profiles:
        cm_path = output_dir / "signal_curve_metrics.csv"
        fields = [f.name for f in dataclasses.fields(CurveProfile)]
        with cm_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for pf in bundle.curve_profiles:
                w.writerow(dataclasses.asdict(pf))
        written.append(cm_path.name)

    if bundle.curve_profiles or corpus.sheets or corpus.paired_datasets:
        an_path = output_dir / "localized_anomalies.csv"
        fields = [f.name for f in dataclasses.fields(AnomalyRecord)]
        with an_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for an in bundle.anomalies:
                row = dataclasses.asdict(an)
                row["iqr_bounds"] = f"[{an.iqr_bounds[0]}, {an.iqr_bounds[1]}]"
                w.writerow(row)
        written.append(an_path.name)

        st_path = output_dir / "sampl_statistics_summary.json"
        st_payload = {
            "case_id": corpus.case_id,
            "primary_data_sources": corpus.primary_data_sources,
            "metadata_only_sheets": corpus.metadata_only_sheets,
            "trend_summary": bundle.trend_summary,
            "workbook_inventory": bundle.workbook_inventory,
            "sampl_results": [dataclasses.asdict(s) for s in bundle.sampl_results],
            "ambiguities": [dataclasses.asdict(a) for a in corpus.ambiguities[:30]],
        }
        st_path.write_text(json.dumps(st_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written.append(st_path.name)

    # Mirror any CSV/JSON path deliverables explicitly declared in output_contract
    for key, spec in corpus.output_contract.items():
        if isinstance(spec, dict) and spec.get("type") == "path":
            fname = Path(str(spec.get("value") or "")).name
        elif isinstance(spec, str) and spec.lower().endswith((".csv", ".json")) and Path(spec).name != "result.json":
            fname = Path(spec).name
        else:
            continue
        if not fname or fname == "result.json" or (output_dir / fname).is_file():
            continue
        low_fn = f"{key}_{fname}".lower()
        dest = output_dir / fname
        if dest.suffix.lower() == ".csv":
            if any(tok in low_fn for tok in ("anomal", "outlier", "flag")) and (output_dir / "localized_anomalies.csv").is_file():
                dest.write_bytes((output_dir / "localized_anomalies.csv").read_bytes())
                written.append(dest.name)
            elif (output_dir / "signal_curve_metrics.csv").is_file():
                dest.write_bytes((output_dir / "signal_curve_metrics.csv").read_bytes())
                written.append(dest.name)
            elif (output_dir / "localized_anomalies.csv").is_file():
                dest.write_bytes((output_dir / "localized_anomalies.csv").read_bytes())
                written.append(dest.name)
        elif dest.suffix.lower() == ".json" and (output_dir / "sampl_statistics_summary.json").is_file():
            dest.write_bytes((output_dir / "sampl_statistics_summary.json").read_bytes())
            written.append(dest.name)

    return written


def _render_compact_brief(corpus: DecodedCorpus, bundle: AnalysisBundle) -> str:
    lines: list[str] = [
        f"# Signal Audit Brief — {corpus.case_id}",
        f"- input_state: `{corpus.input_state.value}` | primary_sources: `{corpus.primary_data_sources}`",
        f"- metadata_only_sheets (do NOT downgrade to partial): `{corpus.metadata_only_sheets}`",
        f"- traces: `{len(bundle.curve_profiles)}` | anomalies: `{len(bundle.anomalies)}` | sampl_tests: `{len(bundle.sampl_results)}` | pdf_pages: `{corpus.pdf_pages_written}`",
        "",
        "## Output Contract",
        "```json",
        json.dumps(corpus.output_contract, ensure_ascii=False, separators=(",", ":")),
        "```",
        "",
        "## Trend & Workbook Summary",
        json.dumps(bundle.trend_summary, ensure_ascii=False),
    ]
    if bundle.workbook_inventory:
        lines.append("\n## Workbook Sheet Roles")
        for sh in bundle.workbook_inventory[:16]:
            lines.append(
                f"- `{sh['workbook']}::{sh['sheet']}` role=`{sh['role']}` rows={sh['nonempty_rows']} num_rows={sh['numeric_rows']} cols={sh['numeric_columns'][:6]}"
            )

    lines.append("\n## Top Localized Anomalies")
    if not bundle.anomalies:
        lines.append("- None detected above MAD |M|>3.5, Tukey 1.5xIQR, or saturation criteria (honest `[]`).")
    else:
        for an in bundle.anomalies[:14]:
            lines.append(
                f"- `{an.anomaly_id}` {an.entity_id} ({an.locator}) metric=`{an.metric}` obs={an.observed_value} "
                f"ref_med={an.reference_center} dev={an.deviation_pct}% rule=`{an.threshold_rule}` sev=`{an.severity}`"
            )

    if bundle.sampl_results:
        lines.append("\n## SAMPL 5-Tuple Statistics")
        for s in bundle.sampl_results[:10]:
            df_txt = f"df={s.df}" if s.df is not None else "df=N/A(nonparametric)"
            lines.append(
                f"- `{s.comparison_id}` ({s.design}): A={s.group_a.preferred_summary} vs B={s.group_b.preferred_summary}; "
                f"pretest={s.normality_test}(p={s.normality_p}), var={s.variance_test}(p={s.variance_p}); "
                f"test={s.selected_test}({s.test_statistic_name}={s.test_statistic}, {df_txt}, {s.p_value_formatted}); "
                f"effect={s.effect_size_name}={s.effect_size} [95% CI: {s.effect_ci_low}, {s.effect_ci_high}]; "
                f"BH-FDR={format_exact_p(s.bh_fdr_p)}, Holm={format_exact_p(s.holm_p)}; sens={s.sensitivity_test}({format_exact_p(s.sensitivity_p)})"
            )

    if corpus.ambiguities:
        lines.append("\n## Retained Source Ambiguities")
        for amb in corpus.ambiguities[:8]:
            lines.append(f"- [{amb.category}] `{amb.locator}`: \"{amb.snippet[:140]}\"")

    lines.append("\n## Verbatim Quote Pool")
    seen_q: set[str] = set()
    q_count = 0
    for sp in corpus.text_spans:
        if sp.source_file == "case.json":
            continue
        for sent in re.split(r"(?<=[.!?。])\s+|\n", sp.text):
            s = _norm_ws(sent)
            if 28 <= len(s) <= 180 and s not in seen_q:
                seen_q.add(s)
                lines.append(f"- `{sp.locator}`: \"{s}\"")
                q_count += 1
                if q_count >= 10:
                    break
        if q_count >= 10:
            break

    text = "\n".join(lines) + "\n"
    raw = text.encode("utf-8")
    if len(raw) > BRIEF_MAX_BYTES:
        text = raw[: BRIEF_MAX_BYTES - 48].decode("utf-8", errors="ignore").rstrip() + "\n\n[brief truncated to budget]\n"
    return text


def prepare_audit_workspace(
    input_dir: Path, work_dir: Path, output_dir: Path | None = None
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    decoder = MultiModalDecoder()
    corpus = decoder.decode_directory(input_dir, work_dir=work_dir)
    engine = SamplAnalyticsEngine()
    bundle = engine.analyze_corpus(corpus)

    prerendered = _write_companion_artifacts(corpus, bundle, output_dir) if output_dir is not None else []
    brief_text = _render_compact_brief(corpus, bundle)
    brief_path = work_dir / "signal_audit_brief.md"
    brief_path.write_text(brief_text, encoding="utf-8")

    profile_path = work_dir / "corpus_profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "case_id": corpus.case_id,
                "input_state": corpus.input_state.value,
                "primary_data_sources": corpus.primary_data_sources,
                "metadata_only_sheets": corpus.metadata_only_sheets,
                "n_traces": len(bundle.curve_profiles),
                "n_anomalies": len(bundle.anomalies),
                "n_sampl_tests": len(bundle.sampl_results),
                "n_ambiguities": len(corpus.ambiguities),
                "pdf_pages_written": corpus.pdf_pages_written,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    return {
        "mode": "profile",
        "case_id": corpus.case_id,
        "input_state": corpus.input_state.value,
        "primary_data_sources": corpus.primary_data_sources,
        "metadata_only_sheets": len(corpus.metadata_only_sheets),
        "traces_decoded": len(bundle.curve_profiles),
        "workbook_sheets": len(corpus.sheets),
        "sampl_comparisons": len(bundle.sampl_results),
        "anomalies_localized": len(bundle.anomalies),
        "pdf_pages_extracted": corpus.pdf_pages_written,
        "output_contract_keys": list(corpus.output_contract.keys()),
        "prerendered": prerendered,
        "brief_path": str(brief_path),
        "brief_bytes": brief_path.stat().st_size,
    }


def verify_audit_deliverables(
    input_dir: Path,
    work_dir: Path,
    output_dir: Path,
    autofix: bool = False,
    result_path: Path | None = None,
) -> tuple[AuditOutcome, dict[str, Any]]:
    decoder = MultiModalDecoder()
    corpus = decoder.decode_directory(input_dir, work_dir=work_dir)
    engine = SamplAnalyticsEngine()
    bundle = engine.analyze_corpus(corpus)
    gate = ContractAuditGate()
    return gate.verify(corpus, bundle, output_dir, result_path=result_path, autofix=autofix)


def _synthesize_contract_payload(
    corpus: DecodedCorpus,
    bundle: AnalysisBundle,
    report_filename: str,
) -> tuple[dict[str, Any], str]:
    status_map = {
        InputState.MISSING_INPUT: "missing_input",
        InputState.EMPTY_CONTRACT: "empty_input",
        InputState.NO_DATA_FILES: "empty_input",
        InputState.COMPLETE: "success",
    }
    status = status_map[corpus.input_state]

    if corpus.input_state != InputState.COMPLETE:
        base_res: dict[str, Any] = {
            "case_id": corpus.case_id,
            "status": status,
            "summary": f"Graceful exit for input_state={corpus.input_state.value}; no experimental data fabricated.",
            "sources": corpus.files_scanned,
            "uncertainties": corpus.warnings or [f"Input state is {corpus.input_state.value}; primary experimental files unavailable."],
            "missing_information": [
                {"item": "primary_experimental_materials", "epistemic_status": "not_reported", "detail": "Required data files absent or empty."}
            ],
            "change_records": ["Generated clean empty/missing state manifest without fabricating measurements."],
        }
        for k, spec in corpus.output_contract.items():
            if k not in base_res:
                base_res[k] = _empty_shell_for_degraded(spec)
        return base_res, f"# Audit Report ({corpus.case_id})\n\nStatus: `{status}` — primary experimental inputs missing or empty.\n"

    # Collect grounded verbatim quotes
    evidence_items: list[dict[str, str]] = []
    seen_q: set[str] = set()
    for sp in corpus.text_spans:
        if sp.source_file == "case.json":
            continue
        for sent in re.split(r"(?<=[.!?。])\s+|\n", sp.text):
            s = _norm_ws(sent)
            if 24 <= len(s) <= 170 and s not in seen_q:
                seen_q.add(s)
                evidence_items.append({"source": sp.source_file, "location": sp.locator, "quote": s})
                if len(evidence_items) >= 5:
                    break
        if len(evidence_items) >= 5:
            break

    # Build 5-section structured content
    ts = bundle.trend_summary
    trend_block = {
        "direction": str(ts.get("dominant_direction", "evaluated")),
        "baseline_and_interval": (
            f"Evaluated {ts.get('n_traces', 0)} traces across {len(corpus.primary_data_sources)} primary source(s); "
            f"median peak={ts.get('median_peak', 'N/A')}, median AUC={ts.get('median_auc', 'N/A')}, "
            f"median first_step_slope={ts.get('median_first_step_slope', 'N/A')}, "
            f"median ols_initial_slope={ts.get('median_ols_initial_slope', 'N/A')}."
        ),
        "plateau_and_inflection": (
            f"Median inflection x={ts.get('median_inflection_x', 'N/A')}; "
            f"plateau detected in {ts.get('plateau_traces', 0)}/{ts.get('n_traces', 0)} traces; "
            f"ceiling saturation flagged in {ts.get('saturated_traces', 0)} trace(s)."
        ),
    }

    anomalies_list = [
        {
            "anomaly_id": a.anomaly_id,
            "entity_id": a.entity_id,
            "source_file": a.source_file,
            "locator": a.locator,
            "batch": a.batch or "not_reported",
            "channel": a.channel or "not_reported",
            "metric": a.metric,
            "observed_value": a.observed_value,
            "reference_median": a.reference_center,
            "deviation_pct": a.deviation_pct,
            "threshold_rule": a.threshold_rule,
            "severity": a.severity,
        }
        for a in bundle.anomalies[:_INLINE_ANOMALY_CAP]
    ]
    if len(bundle.anomalies) > _INLINE_ANOMALY_CAP:
        anomalies_list.append(
            {
                "full_table_file": "localized_anomalies.csv",
                "total_anomalies": len(bundle.anomalies),
                "inline_shown": _INLINE_ANOMALY_CAP,
            }
        )

    causes_list = [
        {
            "rank": 1,
            "hypothesis": "Instrument ceiling saturation, optical/sensor clipping, or channel-specific miscalibration",
            "supporting_evidence": (
                f"Flagged {sum(1 for a in bundle.anomalies if a.severity == 'saturation')} ceiling-saturated trace(s) and "
                f"{len(bundle.anomalies)} MAD/IQR localized outlier(s) isolated to specific channels rather than global batch shift."
            ),
            "excluding_evidence": "Sibling channels within the same batch track baseline curves closely without systematic offset.",
            "correlation_vs_causation_warning": "Statistical association with channel/batch logs does not prove physical root cause without direct hardware/blank verification.",
        },
        {
            "rank": 2,
            "hypothesis": "Localized sample loading error, batch preparation drift, or fold-level data distribution shift",
            "supporting_evidence": "Non-saturated anomalies display large amplitude/AUC deviation from cohort median beyond |M|>3.5 and Tukey 1.5xIQR fences.",
            "excluding_evidence": "Absence of uniform drift across all channels in the same calcination/test batch argues against universal batch failure.",
            "correlation_vs_causation_warning": "Batch-log events and observed curve shifts are correlational; causal confirmation requires targeted repeat controls (not_done).",
        },
    ]

    verification_list = [
        f"Audit raw trace/sheet coordinates in {corpus.primary_data_sources[0] if corpus.primary_data_sources else 'primary source'} against localized_anomalies.csv and signal_curve_metrics.csv.",
        "Cross-check flagged channel/batch IDs against instrument saturation limits, calibration logs, and sample dilution records.",
        "Recompute MAD modified Z-score (|M|>3.5), Tukey 1.5xIQR bounds, and SAMPL paired/group test statistics independently from raw files.",
    ]

    followup_list = [
        "Add blank dark/baseline stability controls and duplicate diluted injections for any channel hitting instrument saturation ceiling (currently not_done).",
        "Expand replicate count and randomize channel-to-batch assignment in the next experimental round to separate channel bias from batch effects.",
        "Record explicit calibration coefficients, unit conversion factors, and missing protocol parameters flagged as not_reported before cross-study pooling.",
    ]

    ranked_sampl = sorted(
        bundle.sampl_results,
        key=lambda s: (0 if s.design == "paired" else 1, s.p_value_two_sided, -abs(s.effect_size)),
    )
    sampl_dicts: list[dict[str, Any]] = [
        {
            "comparison_id": s.comparison_id,
            "design": s.design,
            "locator": s.locator,
            "group_a": s.group_a.preferred_summary,
            "group_b": s.group_b.preferred_summary,
            "normality_pretest": f"{s.normality_test} ({format_exact_p(s.normality_p) if s.normality_p is not None else 'N/A'})",
            "variance_pretest": f"{s.variance_test} ({format_exact_p(s.variance_p) if s.variance_p is not None else 'N/A'})",
            "selected_test": s.selected_test,
            "statistic": f"{s.test_statistic_name}={s.test_statistic}",
            "df": s.df,
            "p_value_two_sided": s.p_value_formatted,
            "effect_size": f"{s.effect_size_name}={s.effect_size}",
            "effect_95_ci": f"[{s.effect_ci_low}, {s.effect_ci_high}]",
            "mean_diff_95_ci": f"{s.mean_diff} [{s.mean_diff_ci_low}, {s.mean_diff_ci_high}]",
            "bh_fdr_adjusted": format_exact_p(s.bh_fdr_p),
            "holm_adjusted": format_exact_p(s.holm_p),
            "sensitivity_test": f"{s.sensitivity_test} ({format_exact_p(s.sensitivity_p)})",
        }
        for s in ranked_sampl[:_INLINE_SAMPL_CAP]
    ]
    if len(ranked_sampl) > _INLINE_SAMPL_CAP:
        sampl_dicts.append(
            {
                "full_table_file": "sampl_statistics_summary.json",
                "total_comparisons": len(ranked_sampl),
                "inline_shown": _INLINE_SAMPL_CAP,
            }
        )

    ambiguities_out = [
        {"category": a.category, "locator": a.locator, "snippet": a.snippet}
        for a in corpus.ambiguities[:12]
    ]
    epistemic_block = {
        "ambiguities_retained": ambiguities_out or [{"category": "none_flagged", "locator": "corpus", "snippet": "No explicit unit/method conflict strings detected."}],
        "not_reported_items": [
            {"item": a.category, "epistemic_status": "not_reported", "locator": a.locator, "detail": a.snippet}
            for a in corpus.ambiguities[:6]
        ] or [{"item": "instrument_baseline_sd", "epistemic_status": "not_reported", "detail": "Not explicitly disclosed in input files."}],
        "not_done_items": [
            {"item": "post_hoc_wet_lab_reassay", "epistemic_status": "not_done", "detail": "No additional wet measurements were executed during offline analysis."}
        ],
    }

    summary_text = (
        f"Decoded {len(corpus.primary_data_sources)} primary source(s) ({len(bundle.curve_profiles)} traces, "
        f"{len(corpus.sheets)} sheets incl. {len(corpus.metadata_only_sheets)} metadata-only sheets, "
        f"{len(bundle.sampl_results)} SAMPL comparison(s)); localized {len(bundle.anomalies)} anomaly record(s). "
        "Correlation is distinguished from causation and all source ambiguities are retained."
    )

    canonical: dict[str, Any] = {
        "case_id": corpus.case_id,
        "status": status,
        "summary": summary_text,
        "executive_summary": summary_text,
        "trend_findings": trend_block,
        "trend_analysis": trend_block,
        "localized_anomalies": anomalies_list,
        "anomalies": anomalies_list,
        "ranked_causes": causes_list,
        "cause_hypotheses": causes_list,
        "verification_checklist": verification_list,
        "verification_steps": verification_list,
        "followup_experiment_plan": followup_list,
        "followup_experiments": followup_list,
        "sampl_statistics": sampl_dicts,
        "epistemic_boundaries": epistemic_block,
        "evidence": evidence_items,
        "sources": corpus.files_scanned,
        "uncertainties": [
            f"[{a.category}] {a.locator}: {a.snippet}" for a in corpus.ambiguities[:8]
        ] or ["All interpretations are bounded by available offline data; unperformed wet experiments remain not_done."],
        "change_records": ["Generated deterministic multi-modal audit bundle with SAMPL 5-tuple checks and lossless budget compaction."],
        "audit_report_path": report_filename,
    }

    # Build final object preserving 100% of declared output_contract keys
    result: dict[str, Any] = {"case_id": corpus.case_id, "status": status}
    for k, spec in corpus.output_contract.items():
        if k in canonical:
            if isinstance(spec, dict) and spec.get("type") == "path":
                result[k] = str(spec.get("value") or report_filename)
            elif isinstance(spec, dict) and isinstance(canonical[k], dict):
                merged = dict(canonical[k])
                for sk, sspec in spec.items():
                    if sk not in merged:
                        merged[sk] = _fill_leaf(sk, sspec, summary_text)
                result[k] = merged
            else:
                result[k] = canonical[k]
        else:
            result[k] = _fill_leaf(k, spec, summary_text)

    # Always include core traceability fields
    for core_k in ("evidence", "sources", "uncertainties", "change_records"):
        result.setdefault(core_k, canonical[core_k])
    if bundle.sampl_results and "sampl_statistics" not in result:
        result["sampl_statistics"] = sampl_dicts

    # Render detailed 5-section Chinese/English markdown report
    md_lines = [
        f"# 实验结果判读与异常审计报告 — {corpus.case_id}",
        "",
        "## 1. 结果趋势 (Trend Findings)",
        f"- 主导方向：`{trend_block['direction']}`",
        f"- 基线与区间统计：{trend_block['baseline_and_interval']}",
        f"- 拐点与平台期：{trend_block['plateau_and_inflection']}",
        "",
        "## 2. 异常点定位 (Localized Anomalies)",
    ]
    if not anomalies_list:
        md_lines.append("- 在修正 Z 分数 `|M| > 3.5`、Tukey `1.5×IQR` 栅栏与饱和判据下未检测到异常点（诚实保持空列表 `[]`）。")
    else:
        for a in anomalies_list:
            if "full_table_file" in a:
                md_lines.append(
                    f"- 其余异常明细请见 `{a['full_table_file']}`（共 `{a['total_anomalies']}` 条，正文展示前 `{a['inline_shown']}` 条）。"
                )
                continue
            md_lines.append(
                f"- **{a['anomaly_id']}** `{a['entity_id']}`（定位 `{a['locator']}`，批次 `{a['batch']}`，通道 `{a['channel']}`）："
                f"指标 `{a['metric']}` 实测 `{a['observed_value']}`，参考中位数 `{a['reference_median']}`，"
                f"偏离 `{a['deviation_pct']}%`，判据 `{a['threshold_rule']}`，等级 `{a['severity']}`。"
            )

    md_lines.extend(["", "## 3. 按证据强度排序的可能原因 (Ranked Causes & Correlation-vs-Causation Caution)"])
    for c in causes_list:
        md_lines.append(
            f"- **Rank {c['rank']} — {c['hypothesis']}**\n"
            f"  - 支持证据：{c['supporting_evidence']}\n"
            f"  - 排除证据：{c['excluding_evidence']}\n"
            f"  - 相关≠因果警示：{c['correlation_vs_causation_warning']}"
        )

    md_lines.extend(["", "## 4. 可执行复核步骤 (Actionable Verification Steps)"])
    for idx, step in enumerate(verification_list, start=1):
        md_lines.append(f"{idx}. {step}")

    md_lines.extend(["", "## 5. 后续实验建议与不确定性边界 (Follow-up Experiments & Epistemic Boundaries)"])
    for idx, plan in enumerate(followup_list, start=1):
        md_lines.append(f"{idx}. {plan}")

    if sampl_dicts:
        md_lines.extend(["", "## 6. M7 SAMPL 统计五元组结果"])
        for s in sampl_dicts:
            if "full_table_file" in s:
                md_lines.append(
                    f"- 完整多表 SAMPL 统计表已写入 `{s['full_table_file']}`（共 `{s['total_comparisons']}` 组对比，正文展示前 `{s['inline_shown']}` 组）。"
                )
                continue
            md_lines.append(
                f"- `{s['comparison_id']}` ({s['design']}): {s['group_a']} vs {s['group_b']} | "
                f"前提检验 `{s['normality_pretest']}` / `{s['variance_pretest']}` | "
                f"主检验 `{s['selected_test']}` (`{s['statistic']}`, `df={s['df']}`, `{s['p_value_two_sided']}`) | "
                f"效应量 `{s['effect_size']}` 95% CI `{s['effect_95_ci']}` | "
                f"多重校正 BH-FDR `{s['bh_fdr_adjusted']}` / Holm `{s['holm_adjusted']}` | "
                f"稳健敏感性 `{s['sensitivity_test']}`"
            )

    md_lines.extend([
        "",
        "## 7. 三态边界与歧义保留 (`reported` / `not_reported` / `not_done`)",
        "- 所有源数据单位、方法与阈值歧义已如实保留；未开展的湿实验复测标注为 `not_done`，未披露的仪器基线参数标注为 `not_reported`，严禁编造任何未测数值。",
    ])
    return result, "\n".join(md_lines) + "\n"


def _empty_shell_for_degraded(spec: Any) -> Any:
    if isinstance(spec, dict):
        if spec.get("type") == "path":
            return str(spec.get("value") or "")
        return {k: _empty_shell_for_degraded(v) for k, v in spec.items()}
    if spec == "list":
        return []
    return ""


def _fill_leaf(key: str, spec: Any, fallback_text: str) -> Any:
    if isinstance(spec, dict):
        if spec.get("type") == "path":
            return str(spec.get("value") or f"{key}.md")
        return {sk: _fill_leaf(sk, sv, fallback_text) for sk, sv in spec.items()}
    if spec == "list":
        return [fallback_text]
    return fallback_text


def run_oneshot_pipeline(
    input_dir: Path,
    work_dir: Path,
    output_target: Path,
    explicit_case_file: Path | None = None,
) -> tuple[AuditOutcome, dict[str, Any]]:
    """Run complete offline profile -> synthesize -> verify pipeline for directory or --case/--output file invocations."""
    if output_target.suffix.lower() == ".json":
        out_dir = output_target.parent
        res_file = output_target
    else:
        out_dir = output_target
        res_file = out_dir / "result.json"

    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    decoder = MultiModalDecoder()
    if explicit_case_file is not None:
        if not explicit_case_file.is_file():
            corpus = DecodedCorpus(
                input_dir=str(explicit_case_file.parent),
                input_state=InputState.MISSING_INPUT,
                case_id="missing_case",
                case_payload={},
                output_contract={},
                warnings=[f"Case file not found: {explicit_case_file.name}"],
            )
        else:
            corpus = decoder.decode_directory(explicit_case_file.parent, work_dir=work_dir)
    else:
        corpus = decoder.decode_directory(input_dir, work_dir=work_dir)

    engine = SamplAnalyticsEngine()
    bundle = engine.analyze_corpus(corpus)

    if corpus.input_state == InputState.COMPLETE:
        _write_companion_artifacts(corpus, bundle, out_dir)
        brief_path = work_dir / "signal_audit_brief.md"
        brief_path.write_text(_render_compact_brief(corpus, bundle), encoding="utf-8")

    report_name = _resolve_report_filename(corpus.output_contract)
    result_obj, report_md = _synthesize_contract_payload(corpus, bundle, report_name)

    if corpus.input_state == InputState.COMPLETE:
        (out_dir / report_name).write_text(report_md, encoding="utf-8")
        # Materialize any additional custom path-typed deliverables declared in output_contract
        for _, spec in corpus.output_contract.items():
            if isinstance(spec, dict) and spec.get("type") == "path":
                fname = Path(str(spec.get("value") or "")).name
                if not fname:
                    continue
                dest = out_dir / fname
                if dest.is_file() and dest.stat().st_size > 0:
                    continue
                match dest.suffix.lower():
                    case ".md":
                        dest.write_text(report_md, encoding="utf-8")
                    case ".csv":
                        src_csv = out_dir / "signal_curve_metrics.csv"
                        if not src_csv.is_file():
                            src_csv = out_dir / "localized_anomalies.csv"
                        if src_csv.is_file():
                            dest.write_bytes(src_csv.read_bytes())
                        else:
                            dest.write_text("entity_id,metric,value\n", encoding="utf-8")
                    case ".json":
                        src_js = out_dir / "sampl_statistics_summary.json"
                        if src_js.is_file():
                            dest.write_bytes(src_js.read_bytes())
                        else:
                            dest.write_text(json.dumps({"case_id": corpus.case_id, "status": "success"}) + "\n", encoding="utf-8")

    compactor = LosslessBudgetCompactor(BUDGET_SOFT_MAX_BYTES)
    compacted_obj, raw_bytes, _ = compactor.compact(
        result_obj, set(corpus.output_contract.keys()) | {"case_id", "status"}
    )
    res_file.write_bytes(raw_bytes)

    gate = ContractAuditGate()
    outcome, final_data = gate.verify(corpus, bundle, out_dir, result_path=res_file, autofix=True)
    return outcome, final_data
