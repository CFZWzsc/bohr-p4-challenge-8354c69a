"""Deterministic numerical & statistical analysis engine for heterogeneous experimental data.

Supports three specialized statistical modes plus cross-source reconciliation:
  1. Batch trajectory cohort morphology & normalized median-curve envelope (e.g. 197+ bending traces)
  2. Paired resampling / CV split-by-split comparator (e.g. 5-split / 2-estimator computational experiments)
  3. Multi-series / multi-sheet assay trend, changepoint, saturation, offset & Hampel spike detection
"""

from __future__ import annotations

import csv
import itertools
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .modal_readers import IngestionBundle, TableArtifact, TraceBundle, safe_float

try:
    from scipy import stats as _SCIPY_STATS
except ImportError:
    _SCIPY_STATS = None

SPLIT_COL_RE = re.compile(r"^(?:split|fold|cv_?fold|cv_?split|seed|partition|repeat|iter)(?:_?id|_?idx|_?num)?$", re.I)
ESTIMATOR_COL_RE = re.compile(r"^(?:estimator|model|classifier|regressor|method|algorithm|learner|pipeline)(?:_?name|_?id)?$", re.I)
AXIS_COL_RE = re.compile(r"^(?:time|t|sec|second|seconds|min|minute|minutes|hour|hours|hr|day|cycle|step|dose|conc|concentration|temp|temperature|wavelength|disp|displacement|strain|pos|position|index|x)(?:[\s_\(\[].*)?$", re.I)
GROUP_COL_RE = re.compile(r"^(?:batch|lot|group|channel|ch|well|plate|lane|sample|specimen|condition|arm|treatment|material|operator|run|instrument|series|cohort)(?:_?id|_?name)?$", re.I)
REP_COL_RE = re.compile(r"^(?:rep|replicate|repeat|technical_replicate|bio_replicate|n_rep)(?:_?id|_?num)?$", re.I)
CONTROL_LABEL_RE = re.compile(r"(?:ctrl|control|blank|vehicle|mock|neg|negative|pos|positive|baseline|ref|reference|standard|std|对照|空白|阴性|阳性|标准)", re.I)
JUDGE_COL_RE = re.compile(r"(?:llm_?judge|judge|rater|rubric_?score|eval_?score)", re.I)
HEADER_UNIT_RE = re.compile(r"[\(\[]\s*([^\)\]]{1,16})\s*[\)\]]\s*$")
SUFFIX_UNIT_RE = re.compile(r"_(mv|ma|nm|um|mm|cm|ml|ul|mg|kg|g|l|s|ms|min|h|k|pa|mpa|gpa|c|pct|percent|au|od)$", re.I)

# Exact two-sided Student-t 95% critical values for small df (1..30)
T_CRIT_95 = {
    1: 12.7062, 2: 4.3027, 3: 3.1824, 4: 2.7764, 5: 2.5706,
    6: 2.4469, 7: 2.3646, 8: 2.3060, 9: 2.2622, 10: 2.2281,
    11: 2.2010, 12: 2.1788, 13: 2.1604, 14: 2.1448, 15: 2.1314,
    16: 2.1199, 17: 2.1098, 18: 2.1009, 19: 2.0930, 20: 2.0860,
    25: 2.0595, 30: 2.0423,
}


def _round_opt(val: Optional[float], digits: int = 6) -> Optional[float]:
    return None if val is None else round(float(val), digits)


def quantile_linear(values: Sequence[float], q: float) -> Optional[float]:
    if not values:
        return None
    xs = sorted(values)
    pos = (len(xs) - 1) * max(0.0, min(1.0, q))
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    return xs[lo] if lo == hi else xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def robust_location_scale(values: Sequence[float]) -> Tuple[Optional[float], float, str]:
    if not values:
        return None, 0.0, "empty"
    med = float(statistics.median(values))
    mad = float(statistics.median([abs(v - med) for v in values]))
    if mad > 0.0:
        return med, 1.4826 * mad, "median_mad"
    q1 = quantile_linear(values, 0.25)
    q3 = quantile_linear(values, 0.75)
    if q1 is not None and q3 is not None and (q3 - q1) > 0.0:
        return med, (q3 - q1) / 1.349, "iqr_fallback"
    return med, 0.0, "zero_spread"


def _reg_inc_beta(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta I_x(a, b) via Lentz continued fraction for pure-Python Student-t p-values."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    if x > (a + 1.0) / (a + b + 2.0):
        return 1.0 - _reg_inc_beta(b, a, 1.0 - x)
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)) / a
    c = 1.0
    d = 1.0 - (a + b) * x / (a + 1.0)
    d = 1e-30 if abs(d) < 1e-30 else 1.0 / d
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        num_even = m * (b - m) * x / ((a + m2 - 1.0) * (a + m2))
        d = 1.0 + num_even * d
        c = 1.0 + num_even / (1e-30 if abs(c) < 1e-30 else c)
        d = 1.0 / (1e-30 if abs(d) < 1e-30 else d)
        h *= d * c
        num_odd = -(a + m) * (a + b + m) * x / ((a + m2) * (a + m2 + 1.0))
        d = 1.0 + num_odd * d
        c = 1.0 + num_odd / (1e-30 if abs(c) < 1e-30 else c)
        d = 1.0 / (1e-30 if abs(d) < 1e-30 else d)
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    return max(0.0, min(1.0, front * h))


def student_t_two_sided_p(t_stat: float, df: int) -> float:
    if df <= 0:
        return 1.0
    if _SCIPY_STATS is not None:
        try:
            return float(2.0 * _SCIPY_STATS.t.sf(abs(t_stat), df))
        except Exception:
            pass
    x = df / (df + t_stat * t_stat)
    return max(0.0, min(1.0, _reg_inc_beta(0.5 * df, 0.5, x)))


def t_critical_95(df: int) -> float:
    if df <= 0:
        return float("nan")
    if _SCIPY_STATS is not None:
        try:
            return float(_SCIPY_STATS.t.ppf(0.975, df))
        except Exception:
            pass
    if df in T_CRIT_95:
        return T_CRIT_95[df]
    if df < 30:
        keys = sorted(T_CRIT_95)
        for lo, hi in zip(keys, keys[1:]):
            if lo < df < hi:
                frac = (df - lo) / (hi - lo)
                return T_CRIT_95[lo] + frac * (T_CRIT_95[hi] - T_CRIT_95[lo])
    return 1.96 + 2.4 / max(df, 1)


def exact_wilcoxon_signed_rank(diffs: Sequence[float]) -> Tuple[Optional[float], Optional[float]]:
    nz = [d for d in diffs if abs(d) > 1e-12]
    n = len(nz)
    if n == 0:
        return 0.0, 1.0
    # Average ranks for ties in |d|
    indexed = sorted(enumerate(nz), key=lambda pair: abs(pair[1]))
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and abs(abs(indexed[j + 1][1]) - abs(indexed[i][1])) <= 1e-12:
            j += 1
        avg_r = 0.5 * (i + 1 + j + 1)
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_r
        i = j + 1
    w_pos = sum(r for r, d in zip(ranks, nz) if d > 0)
    w_neg = sum(r for r, d in zip(ranks, nz) if d < 0)
    w_obs = min(w_pos, w_neg)
    if n <= 16:
        total = 1 << n
        extreme = 0
        for signs in itertools.product((-1, 1), repeat=n):
            wp = sum(r for r, s in zip(ranks, signs) if s > 0)
            wn = sum(r for r, s in zip(ranks, signs) if s < 0)
            if min(wp, wn) <= w_obs + 1e-9:
                extreme += 1
        return w_obs, min(1.0, extreme / total)
    mean_w = n * (n + 1) / 4.0
    sd_w = math.sqrt(n * (n + 1) * (2 * n + 1) / 24.0)
    z = abs(w_obs - mean_w) / max(sd_w, 1e-9)
    return w_obs, math.erfc(z / math.sqrt(2.0))


def ols_and_theil_sen(xs: Sequence[float], ys: Sequence[float]) -> Dict[str, Optional[float]]:
    n = len(xs)
    if n < 2:
        return {"ols_slope": None, "intercept": None, "r2": None, "theil_sen_slope": None}
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 1e-18:
        return {"ols_slope": None, "intercept": None, "r2": None, "theil_sen_slope": None}
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys))
    r2 = (1.0 - ss_res / syy) if syy > 1e-18 else None

    stride = max(1, n // 60)
    idx_sample = list(range(0, n, stride))
    pair_slopes = [
        (ys[j] - ys[i]) / (xs[j] - xs[i])
        for a, i in enumerate(idx_sample)
        for j in idx_sample[a + 1 :]
        if abs(xs[j] - xs[i]) > 1e-12
    ]
    ts_slope = float(statistics.median(pair_slopes)) if pair_slopes else slope
    return {"ols_slope": slope, "intercept": intercept, "r2": r2, "theil_sen_slope": ts_slope}


def extract_unit_from_header(col_name: str) -> Optional[str]:
    m = HEADER_UNIT_RE.search(col_name)
    if m:
        return m.group(1).strip()
    m2 = SUFFIX_UNIT_RE.search(col_name)
    return m2.group(1).strip() if m2 else None


def _resample_curve(xs: Sequence[float], ys: Sequence[float], grid_len: int = 41) -> List[float]:
    if len(ys) < 2:
        return [ys[0] if ys else 0.0] * grid_len
    x0, x1 = xs[0], xs[-1]
    span = x1 - x0
    if abs(span) <= 1e-12:
        xs = [float(i) for i in range(len(ys))]
        x0, span = 0.0, float(len(ys) - 1)
    out: List[float] = []
    j = 0
    for k in range(grid_len):
        target = x0 + (span * k) / (grid_len - 1)
        while j + 2 < len(xs) and xs[j + 1] < target:
            j += 1
        dx = xs[j + 1] - xs[j]
        if abs(dx) <= 1e-12:
            out.append(ys[j])
        else:
            frac = max(0.0, min(1.0, (target - xs[j]) / dx))
            out.append(ys[j] + frac * (ys[j + 1] - ys[j]))
    return out


def analyze_trace_cohort(
    trace_bundle: TraceBundle,
    z_cutoff: float = 4.0,
    env_z_cutoff: float = 3.8,
    clip_frac_alert: float = 0.08,
    work_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Compute per-trace morphological features & normalized cohort median-curve envelope outliers."""
    records: List[Dict[str, Any]] = []
    resampled_curves: List[List[float]] = []

    for idx, (tid, raw_y) in enumerate(zip(trace_bundle.trace_ids, trace_bundle.traces)):
        pts = [
            (
                trace_bundle.axis_values[p_i]
                if (trace_bundle.axis_values is not None and p_i < len(trace_bundle.axis_values))
                else float(p_i),
                y,
            )
            for p_i, y in enumerate(raw_y)
            if y is not None
        ]
        missing = len(raw_y) - len(pts)
        if len(pts) < 3:
            records.append(
                {
                    "trace_index": idx + 1,
                    "trace_id": tid,
                    "n_pts": len(pts),
                    "missing_pts": missing,
                    "status": "truncated_short",
                }
            )
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        y_min, y_max = min(ys), max(ys)
        peak_pos = max(range(len(ys)), key=lambda i: ys[i])
        x_at_max = xs[peak_pos]
        y_span = y_max - y_min

        # Initial ascending / first-quarter linear stiffness slope
        init_end = max(3, min(peak_pos + 1 if peak_pos >= 2 else len(ys) // 3, max(4, len(ys) // 2)))
        init_fit = ols_and_theil_sen(xs[:init_end], ys[:init_end])
        post_fit = (
            ols_and_theil_sen(xs[peak_pos:], ys[peak_pos:])
            if (len(ys) - peak_pos) >= 3
            else {"ols_slope": None, "theil_sen_slope": None}
        )
        auc = sum(0.5 * (ys[i] + ys[i + 1]) * (xs[i + 1] - xs[i]) for i in range(len(ys) - 1))
        curvatures = [abs(ys[i + 2] - 2.0 * ys[i + 1] + ys[i]) for i in range(len(ys) - 2)]
        max_curv = max(curvatures) if curvatures else 0.0
        tol = max(1e-6, 1e-4 * max(abs(y_max), y_span, 1.0))
        hi_clip = sum(1 for v in ys if abs(v - y_max) <= tol)
        lo_clip = sum(1 for v in ys if abs(v - y_min) <= tol)
        clip_frac = max(hi_clip, lo_clip) / len(ys) if y_span > 1e-9 else 1.0

        records.append(
            {
                "trace_index": idx + 1,
                "trace_id": tid,
                "n_pts": len(pts),
                "missing_pts": missing,
                "y_min": round(y_min, 6),
                "y_max": round(y_max, 6),
                "x_at_max": round(x_at_max, 6),
                "y_start": round(ys[0], 6),
                "y_end": round(ys[-1], 6),
                "y_span": round(y_span, 6),
                "y_mean": round(sum(ys) / len(ys), 6),
                "initial_slope": _round_opt(init_fit["theil_sen_slope"], 6),
                "post_peak_slope": _round_opt(post_fit["theil_sen_slope"], 6),
                "auc": round(auc, 6),
                "max_curvature": round(max_curv, 6),
                "clip_fraction": round(clip_frac, 4),
                "status": "ok",
            }
        )
        resampled_curves.append(_resample_curve(xs, ys, 41))

    # Build cohort normalized median envelope and score each curve
    ok_recs = [r for r in records if r.get("status") == "ok"]
    if len(resampled_curves) >= 6:
        env_med = [float(statistics.median(c[k] for c in resampled_curves)) for k in range(41)]
        env_sig = []
        for k in range(41):
            _, sc, _ = robust_location_scale([c[k] for c in resampled_curves])
            env_sig.append(sc)
        global_sig = float(statistics.median([s for s in env_sig if s > 0])) if any(s > 0 for s in env_sig) else 0.0
        for rec, curve in zip(ok_recs, resampled_curves):
            if global_sig > 0:
                zs = [abs(curve[k] - env_med[k]) / max(env_sig[k], 0.35 * global_sig) for k in range(41)]
                rec["envelope_rms_z"] = round(math.sqrt(sum(z * z for z in zs) / len(zs)), 4)
                rec["envelope_max_z"] = round(max(zs), 4)
            else:
                rec["envelope_rms_z"] = 0.0
                rec["envelope_max_z"] = 0.0

    # Cohort robust summary & anomaly localization
    feature_names = ("y_max", "auc", "initial_slope", "y_span", "x_at_max", "max_curvature", "envelope_rms_z")
    cohort_stats: Dict[str, Dict[str, Any]] = {}
    anomalies: List[Dict[str, Any]] = []
    saturated_traces: List[Dict[str, Any]] = []

    for rec in records:
        if rec.get("status") == "truncated_short":
            anomalies.append(
                {
                    "table": trace_bundle.bundle_id,
                    "row": rec["trace_index"],
                    "trace_id": rec["trace_id"],
                    "metric": "n_pts",
                    "value": rec["n_pts"],
                    "kind": "truncated_trace",
                    "robust_z": None,
                    "locator": f"{trace_bundle.source_file}:{trace_bundle.variable_name}#{rec['trace_id']}(row {rec['trace_index']})",
                }
            )
        elif (rec.get("clip_fraction") or 0.0) >= clip_frac_alert and rec.get("n_pts", 0) >= 8:
            saturated_traces.append(
                {
                    "table": trace_bundle.bundle_id,
                    "row": rec["trace_index"],
                    "trace_id": rec["trace_id"],
                    "clip_fraction": rec["clip_fraction"],
                    "y_max": rec["y_max"],
                    "kind": "trace_rail_clipping_or_flat_top",
                    "locator": f"{trace_bundle.source_file}:{trace_bundle.variable_name}#{rec['trace_id']}(row {rec['trace_index']})",
                }
            )

    per_trace_hits: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for fname in feature_names:
        vals = [float(r[fname]) for r in ok_recs if r.get(fname) is not None]
        if len(vals) < 6:
            continue
        med, sc, sc_method = robust_location_scale(vals)
        cohort_stats[fname] = {
            "n": len(vals),
            "median": _round_opt(med, 6),
            "robust_sigma": _round_opt(sc, 6),
            "scale_method": sc_method,
            "q25": _round_opt(quantile_linear(vals, 0.25), 6),
            "q75": _round_opt(quantile_linear(vals, 0.75), 6),
            "min": round(min(vals), 6),
            "max": round(max(vals), 6),
        }
        if sc <= 1e-12 or med is None:
            continue
        eff_sc = max(sc, 0.03 * abs(med), 1e-9)
        cutoff = env_z_cutoff if fname == "envelope_rms_z" else z_cutoff
        for rec in ok_recs:
            val = rec.get(fname)
            if val is None:
                continue
            z = (float(val) - med) / eff_sc
            rel_dev = abs(float(val) - med) / max(abs(med), 1e-9)
            if abs(z) >= cutoff and (fname == "envelope_rms_z" or rel_dev >= 0.12):
                per_trace_hits[str(rec["trace_id"])].append(
                    {
                        "table": trace_bundle.bundle_id,
                        "row": rec["trace_index"],
                        "trace_id": rec["trace_id"],
                        "metric": fname,
                        "value": round(float(val), 6),
                        "cohort_median": round(med, 6),
                        "robust_z": round(z, 4),
                        "relative_deviation": round(rel_dev, 4),
                        "scale_method": sc_method,
                        "kind": "trace_morphology_outlier",
                        "locator": f"{trace_bundle.source_file}:{trace_bundle.variable_name}#{rec['trace_id']}(row {rec['trace_index']})",
                    }
                )

    # Keep the strongest feature hits per anomalous trace so result stays high-SNR
    for tid, hits in sorted(
        per_trace_hits.items(),
        key=lambda kv: max(abs(h["robust_z"]) for h in kv[1]),
        reverse=True,
    )[:20]:
        hits.sort(key=lambda h: abs(h["robust_z"]), reverse=True)
        top = dict(hits[0])
        top["all_flagged_features"] = [h["metric"] for h in hits[:4]]
        anomalies.append(top)

    # Write full per-trace feature CSV into /app/work/ for complete auditability
    csv_rel: Optional[str] = None
    if work_dir is not None and records:
        work_dir.mkdir(parents=True, exist_ok=True)
        safe_stem = re.sub(r"[^A-Za-z0-9_]+", "_", trace_bundle.bundle_id).strip("_")[:48]
        csv_path = work_dir / f"trace_metrics_{safe_stem}.csv"
        cols = list(dict.fromkeys(k for r in records for k in r.keys()))
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            w.writerows(records)
        csv_rel = f"/app/work/{csv_path.name}"

    return {
        "bundle_id": trace_bundle.bundle_id,
        "source_file": trace_bundle.source_file,
        "variable": trace_bundle.variable_name,
        "reader": trace_bundle.reader,
        "orientation_note": trace_bundle.orientation_note,
        "axis_name": trace_bundle.axis_name,
        "trace_count": len(trace_bundle.traces),
        "valid_trace_count": len(ok_recs),
        "points_per_trace_range": [
            min((r["n_pts"] for r in records), default=0),
            max((r["n_pts"] for r in records), default=0),
        ],
        "cohort_feature_summary": cohort_stats,
        "anomalous_traces": anomalies,
        "saturated_traces": saturated_traces[:15],
        "full_metrics_csv": csv_rel,
    }


def _detect_wide_trace_table(table: TableArtifact) -> Optional[TraceBundle]:
    """Recognize wide trajectory CSV/XLSX tables (>=8 rows x >=8 numeric step columns + trace ID)."""
    if table.role != "primary_numeric_table" or len(table.rows) < 8 or len(table.headers) < 9:
        return None
    num_cols: List[str] = []
    id_cols: List[str] = []
    for col in table.headers:
        vals = [r.get(col) for r in table.rows if r.get(col) not in (None, "")]
        if not vals:
            continue
        parsed = sum(1 for v in vals if safe_float(v) is not None)
        if parsed / len(vals) >= 0.75:
            num_cols.append(col)
        elif len(set(str(v) for v in vals)) >= max(6, int(0.6 * len(table.rows))):
            id_cols.append(col)
    if len(num_cols) < 8 or not id_cols:
        return None
    # Verify numeric columns look like ordered steps / positions rather than heterogeneous metadata
    step_nums = [safe_float(re.sub(r"^[A-Za-z_]+", "", c)) for c in num_cols]
    has_step_pattern = sum(1 for x in step_nums if x is not None) >= max(6, int(0.6 * len(num_cols)))
    if not has_step_pattern and len(num_cols) < 12:
        return None
    id_col = id_cols[0]
    axis_vals = [x if x is not None else float(i) for i, x in enumerate(step_nums)]
    trace_ids = [str(r.get(id_col) or f"row_{i + 1}") for i, r in enumerate(table.rows)]
    curves = [[safe_float(r.get(c)) for c in num_cols] for r in table.rows]
    return TraceBundle(
        bundle_id=table.table_id,
        source_file=table.source_file,
        variable_name=table.sheet_or_var,
        trace_ids=trace_ids,
        axis_name=f"wide_columns({num_cols[0]}..{num_cols[-1]})",
        axis_values=axis_vals,
        traces=curves,
        orientation_note=f"wide_table_rows_as_traces ({len(curves)} traces x {len(num_cols)} points, id_col={id_col})",
        reader=table.reader,
    )


def analyze_paired_splits(table: TableArtifact, z_cutoff: float = 3.5) -> Optional[Dict[str, Any]]:
    """Detect and run exact paired split-by-split comparison for computational / CV experiments."""
    if table.role != "primary_numeric_table" or len(table.rows) < 4:
        return None
    split_col = next((c for c in table.headers if SPLIT_COL_RE.match(c.strip())), None)
    if not split_col:
        return None
    est_col = next((c for c in table.headers if ESTIMATOR_COL_RE.match(c.strip())), None)

    numeric_metrics: List[str] = []
    for col in table.headers:
        if col in (split_col, est_col):
            continue
        vals = [r.get(col) for r in table.rows if r.get(col) not in (None, "")]
        if vals and sum(1 for v in vals if safe_float(v) is not None) / len(vals) >= 0.75:
            numeric_metrics.append(col)
    if not numeric_metrics:
        return None

    comparisons: List[Dict[str, Any]] = []
    split_anomalies: List[Dict[str, Any]] = []

    if est_col is not None:
        estimators = list(dict.fromkeys(str(r.get(est_col)).strip() for r in table.rows if str(r.get(est_col) or "").strip()))
        if len(estimators) < 2:
            return None
        for metric in numeric_metrics[:8]:
            by_est_split: Dict[str, Dict[str, Tuple[int, float]]] = defaultdict(dict)
            for r_i, row in enumerate(table.rows, start=1):
                sp = str(row.get(split_col) or "").strip()
                est = str(row.get(est_col) or "").strip()
                val = safe_float(row.get(metric))
                if sp and est and val is not None:
                    by_est_split[est][sp] = (r_i, val)
            for est_a, est_b in itertools.combinations(estimators[:4], 2):
                common_splits = [sp for sp in by_est_split[est_a] if sp in by_est_split[est_b]]
                if len(common_splits) < 3:
                    continue
                comp, anom = _compute_paired_block(
                    table.table_id, metric, est_a, est_b,
                    [(sp, by_est_split[est_a][sp][0], by_est_split[est_a][sp][1], by_est_split[est_b][sp][0], by_est_split[est_b][sp][1]) for sp in common_splits],
                    z_cutoff,
                )
                comparisons.append(comp)
                split_anomalies.extend(anom)
    else:
        # Wide paired table (e.g. split, model_a_acc, model_b_acc)
        if len(numeric_metrics) < 2:
            return None
        for m_a, m_b in itertools.combinations(numeric_metrics[:4], 2):
            aligned: List[Tuple[str, int, float, int, float]] = []
            for r_i, row in enumerate(table.rows, start=1):
                sp = str(row.get(split_col) or r_i).strip()
                va, vb = safe_float(row.get(m_a)), safe_float(row.get(m_b))
                if va is not None and vb is not None:
                    aligned.append((sp, r_i, va, r_i, vb))
            if len(aligned) >= 3:
                comp, anom = _compute_paired_block(table.table_id, f"{m_a}_vs_{m_b}", m_a, m_b, aligned, z_cutoff)
                comparisons.append(comp)
                split_anomalies.extend(anom)

    if not comparisons:
        return None
    return {
        "table": table.table_id,
        "mode": "paired_resampling_splits",
        "split_column": split_col,
        "estimator_column": est_col,
        "comparisons": comparisons,
        "split_anomalies": split_anomalies,
        "zero_anomaly_verified": len(split_anomalies) == 0,
        "statistical_caution": "折次/split 为配对重采样单元而非时间序列，禁止拟合跨折趋势或当作独立样本重复计数。",
    }


def _compute_paired_block(
    table_id: str,
    metric: str,
    est_a: str,
    est_b: str,
    aligned: List[Tuple[str, int, float, int, float]],
    z_cutoff: float,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    n = len(aligned)
    vals_a = [x[2] for x in aligned]
    vals_b = [x[4] for x in aligned]
    diffs = [a - b for a, b in zip(vals_a, vals_b)]
    mean_a = sum(vals_a) / n
    mean_b = sum(vals_b) / n
    sd_a = statistics.stdev(vals_a) if n >= 2 else 0.0
    sd_b = statistics.stdev(vals_b) if n >= 2 else 0.0
    mean_d = sum(diffs) / n
    med_d = float(statistics.median(diffs))
    sd_d = statistics.stdev(diffs) if n >= 2 else 0.0
    se_d = sd_d / math.sqrt(n) if n >= 2 else 0.0
    df = n - 1
    t_crit = t_critical_95(df) if df >= 1 else 0.0
    ci_lo = mean_d - t_crit * se_d
    ci_hi = mean_d + t_crit * se_d
    t_stat = (mean_d / se_d) if se_d > 1e-15 else (0.0 if abs(mean_d) <= 1e-15 else math.copysign(999.0, mean_d))
    p_t = student_t_two_sided_p(t_stat, df) if se_d > 1e-15 else (1.0 if abs(mean_d) <= 1e-15 else 0.0)
    dz = (mean_d / sd_d) if sd_d > 1e-15 else None

    wins_a = sum(1 for d in diffs if d > 1e-12)
    wins_b = sum(1 for d in diffs if d < -1e-12)
    ties = n - wins_a - wins_b
    non_ties = wins_a + wins_b
    p_sign = (
        min(1.0, 2.0 * sum(math.comb(non_ties, k) for k in range(min(wins_a, wins_b) + 1)) / (2 ** non_ties))
        if non_ties > 0
        else 1.0
    )
    w_stat, p_wilcox = exact_wilcoxon_signed_rank(diffs)

    # Leave-one-split-out sensitivity
    loo_means = [
        sum(diffs[j] for j in range(n) if j != i) / max(n - 1, 1)
        for i in range(n)
    ]
    sign_stable = all(m > 0 for m in loo_means) or all(m < 0 for m in loo_means) if abs(mean_d) > 1e-12 else True

    # Honest split-level robust anomaly check on paired differences (guarded against small-n quantization)
    med_diff, sc_diff, sc_method = robust_location_scale(diffs)
    anomalies: List[Dict[str, Any]] = []
    if med_diff is not None:
        base_mag = max(abs(mean_a), abs(mean_b), 1.0)
        eff_sc = max(sc_diff, 0.25 * sd_d, 0.015 * base_mag) if n <= 10 else sc_diff
        min_abs_gap = max(0.05 * base_mag, 1.5 * sd_d) if n <= 8 else 0.0
        if eff_sc > 1e-12:
            for (sp, row_a, va, row_b, vb), d in zip(aligned, diffs):
                z = (d - med_diff) / eff_sc
                if abs(z) >= z_cutoff and abs(d - med_diff) >= min_abs_gap:
                    anomalies.append(
                        {
                            "table": table_id,
                            "row": row_a,
                            "paired_rows": [row_a, row_b],
                            "split": sp,
                            "metric": metric,
                            "series": f"{est_a}_minus_{est_b}",
                            "value": round(d, 6),
                            "val_a": round(va, 6),
                            "val_b": round(vb, 6),
                            "robust_z": round(z, 4),
                            "scale_method": sc_method,
                            "kind": "paired_split_gap_outlier",
                            "locator": f"{table_id}:split={sp}(rows {row_a},{row_b})",
                        }
                    )

    small_n_note = (
        f"n={n} 配对折次下精确双侧 Wilcoxon 理论最小 p 值为 {2.0 / (2 ** n):.4f}（>0.05），需结合配对效应量与置信区间综合判读。"
        if n <= 5
        else ""
    )
    return (
        {
            "metric": metric,
            "estimator_a": est_a,
            "estimator_b": est_b,
            "n_splits": n,
            "mean_a": round(mean_a, 6),
            "sd_a": round(sd_a, 6),
            "mean_b": round(mean_b, 6),
            "sd_b": round(sd_b, 6),
            "mean_diff_a_minus_b": round(mean_d, 6),
            "median_diff": round(med_d, 6),
            "sd_diff": round(sd_d, 6),
            "ci95_diff": [round(ci_lo, 6), round(ci_hi, 6)],
            "cohens_dz": _round_opt(dz, 4),
            "paired_t": round(t_stat, 4),
            "df": df,
            "p_paired_t_two_sided": round(p_t, 6),
            "wins_a": wins_a,
            "wins_b": wins_b,
            "ties": ties,
            "p_sign_two_sided": round(p_sign, 6),
            "wilcoxon_W": _round_opt(w_stat, 4),
            "p_wilcoxon_two_sided": _round_opt(p_wilcox, 6),
            "loo_mean_diff_range": [round(min(loo_means), 6), round(max(loo_means), 6)],
            "loo_sign_stable": sign_stable,
            "per_split": [
                {"split": sp, "a": round(va, 6), "b": round(vb, 6), "diff": round(va - vb, 6), "rows": [ra, rb]}
                for sp, ra, va, rb, vb in aligned
            ],
            "small_n_note": small_n_note,
        },
        anomalies,
    )


def _hampel_local_residuals(ys: Sequence[float], half_win: int = 4) -> List[float]:
    n = len(ys)
    res: List[float] = []
    for i in range(n):
        nbrs = [j for j in range(max(0, i - half_win), min(n, i + half_win + 1)) if j != i]
        if len(nbrs) < 2:
            res.append(0.0)
            continue
        adj_slopes = [
            (ys[nbrs[k + 1]] - ys[nbrs[k]]) / (nbrs[k + 1] - nbrs[k])
            for k in range(len(nbrs) - 1)
            if nbrs[k + 1] != nbrs[k]
        ]
        slp = float(statistics.median(adj_slopes)) if adj_slopes else 0.0
        icp = float(statistics.median([ys[j] - slp * j for j in nbrs]))
        res.append(ys[i] - (icp + slp * i))
    return res


def _detect_segment_changepoint(pts: List[Dict[str, Any]], fallback_scale: float) -> Optional[Dict[str, Any]]:
    if len(pts) < 6:
        return None
    xs = [p["x"] for p in pts]
    ys = [p["y"] for p in pts]
    fit = ols_and_theil_sen(xs, ys)
    ols_sse: Optional[float] = None
    if fit["ols_slope"] is not None and fit["intercept"] is not None:
        ols_sse = sum((y - (fit["intercept"] + fit["ols_slope"] * x)) ** 2 for x, y in zip(xs, ys))
    adj_diffs = [abs(ys[i + 1] - ys[i]) for i in range(len(ys) - 1)]
    med_adj = float(statistics.median(adj_diffs)) if adj_diffs else 0.0

    best: Optional[Dict[str, Any]] = None
    for cut in range(3, len(pts) - 2):
        l_vals = ys[:cut]
        r_vals = ys[cut:]
        lm, l_sc, _ = robust_location_scale(l_vals)
        rm, r_sc, _ = robust_location_scale(r_vals)
        if lm is None or rm is None:
            continue
        noises = [s for s in (l_sc, r_sc) if s > 1e-12]
        noise = float(statistics.median(noises)) if noises else fallback_scale
        if noise <= 1e-12:
            continue
        boundary_jump = abs(ys[cut] - ys[cut - 1])
        # Require a true sudden discontinuity at the cut boundary (not a smooth rising/falling ramp)
        if boundary_jump < max(2.5 * med_adj, 3.0 * noise):
            continue
        step_sse = sum((v - lm) ** 2 for v in l_vals) + sum((v - rm) ** 2 for v in r_vals)
        if ols_sse is not None and ols_sse > 1e-12 and step_sse >= 0.45 * ols_sse:
            continue
        score = abs(rm - lm) / noise
        if best is None or score > best["score"]:
            best = {
                "cut": cut,
                "median_before": round(lm, 6),
                "median_after": round(rm, 6),
                "step_size": round(rm - lm, 6),
                "score": round(score, 4),
                "noise_scale": round(noise, 6),
            }
    if best is None or best["score"] < 4.0:
        return None
    cut = int(best.pop("cut"))
    before, after = pts[:cut], pts[cut:]
    best["rows_before"] = [p["row"] for p in before]
    best["rows_after"] = [p["row"] for p in after]
    best["locator"] = f"rows {before[0]['row']}-{before[-1]['row']} -> rows {after[0]['row']}-{after[-1]['row']}"
    return best


def _summarize_series_trend(pts: List[Dict[str, Any]]) -> Dict[str, Any]:
    xs = [p["x"] for p in pts]
    ys = [p["y"] for p in pts]
    fit = ols_and_theil_sen(xs, ys)
    first_y, last_y = ys[0], ys[-1]
    delta = last_y - first_y
    rel = (delta / abs(first_y)) if abs(first_y) > 1e-12 else None
    _, sc, _ = robust_location_scale(ys)
    slp = fit["ols_slope"]
    direction = "flat" if (slp is None or abs(slp) <= 1e-12) else ("increasing" if slp > 0 else "decreasing")

    plateau = False
    plateau_start_row: Optional[int] = None
    if len(pts) >= 5:
        tail = pts[-5:]
        t_fit = ols_and_theil_sen([p["x"] for p in tail], [p["y"] for p in tail])
        t_span = max(p["y"] for p in tail) - min(p["y"] for p in tail)
        if slp is not None and abs(slp) > 1e-12 and t_fit["ols_slope"] is not None:
            plateau = abs(t_fit["ols_slope"]) <= 0.25 * abs(slp) and t_span <= 0.15 * max(abs(delta), 1e-9)
        elif sc > 0:
            plateau = t_span <= max(2.0 * sc, 0.02 * abs(last_y))
        if plateau:
            plateau_start_row = tail[0]["row"]

    return {
        "n": len(pts),
        "first_row": pts[0]["row"],
        "last_row": pts[-1]["row"],
        "first": round(first_y, 6),
        "last": round(last_y, 6),
        "change": round(delta, 6),
        "relative_change": _round_opt(rel, 6),
        "direction": direction,
        "ols_slope": _round_opt(fit["ols_slope"], 8),
        "theil_sen_slope": _round_opt(fit["theil_sen_slope"], 8),
        "r_squared": _round_opt(fit["r2"], 6),
        "plateau": plateau,
        "plateau_start_row": plateau_start_row,
        "min": round(min(ys), 6),
        "max": round(max(ys), 6),
    }


def analyze_assay_table(
    table: TableArtifact,
    z_cutoff: float = 3.5,
    sat_low: Optional[float] = None,
    sat_high: Optional[float] = None,
) -> Dict[str, Any]:
    """Analyze a standard experimental reading table across batches/channels/timepoints."""
    rows = table.rows
    headers = table.headers
    num_cols: Dict[str, List[float]] = {}
    cat_cols: Dict[str, List[str]] = {}
    units_by_col: Dict[str, str] = {}
    judge_cols: List[str] = []

    for col in headers:
        if JUDGE_COL_RE.search(col):
            judge_cols.append(col)
        u = extract_unit_from_header(col)
        if u:
            units_by_col[col] = u
        raw_vals = [r.get(col) for r in rows if r.get(col) not in (None, "")]
        if not raw_vals:
            continue
        parsed = [safe_float(v) for v in raw_vals]
        valid = [v for v in parsed if v is not None]
        if len(valid) >= 2 and (len(valid) / len(raw_vals)) >= 0.60:
            num_cols[col] = valid
        else:
            uniq = list(dict.fromkeys(str(v).strip()[:60] for v in raw_vals if str(v).strip()))
            if 1 < len(uniq) <= max(60, len(rows)):
                cat_cols[col] = uniq

    # Pick axis column, grouping columns, replicate column, and response metrics
    axis_col = next((c for c in num_cols if AXIS_COL_RE.match(c.strip())), None)
    if axis_col is None:
        for c, vals in num_cols.items():
            if len(vals) >= 4 and len(set(vals)) == len(vals):
                if all(vals[i] <= vals[i + 1] for i in range(len(vals) - 1)):
                    axis_col = c
                    break

    rep_col = next((c for c in headers if REP_COL_RE.match(c.strip())), None)
    group_cols = [
        c
        for c in cat_cols
        if c != rep_col and (GROUP_COL_RE.match(c.strip()) or 2 <= len(cat_cols[c]) <= 16)
    ][:2]
    metric_cols = [
        c
        for c in num_cols
        if c not in ({axis_col, rep_col} | set(group_cols))
        and len(set(num_cols[c])) >= 2
        and len(num_cols[c]) >= 3
        and not re.match(r"^(?:id|row|no|number|index)$", c.strip(), re.I)
    ][:8]

    # Check controls & replicates
    has_control = any(
        CONTROL_LABEL_RE.search(lbl) for col in group_cols for lbl in cat_cols.get(col, [])
    )
    min_replicates: Optional[int] = None
    if rep_col is not None:
        rep_counts = Counter(
            tuple(str(r.get(g) or "") for g in group_cols) + (str(r.get(axis_col) or ""),)
            for r in rows
        )
        min_replicates = min(rep_counts.values()) if rep_counts else None
    elif group_cols and axis_col:
        cell_counts = Counter(
            (tuple(str(r.get(g) or "") for g in group_cols), str(r.get(axis_col) or ""))
            for r in rows
        )
        min_replicates = min(cell_counts.values()) if cell_counts else None

    series_trends: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    level_shifts: List[Dict[str, Any]] = []
    saturated_rows: List[Dict[str, Any]] = []

    for metric in metric_cols:
        # 1. Range saturation check
        sat_set: set[int] = set()
        for r_i, row in enumerate(rows, start=1):
            yv = safe_float(row.get(metric))
            if yv is None:
                continue
            if sat_high is not None and yv >= sat_high:
                sat_set.add(r_i)
                saturated_rows.append(
                    {"table": table.table_id, "metric": metric, "row": r_i, "value": yv, "limit": sat_high, "kind": "upper_saturation"}
                )
            elif sat_low is not None and yv <= sat_low:
                sat_set.add(r_i)
                saturated_rows.append(
                    {"table": table.table_id, "metric": metric, "row": r_i, "value": yv, "limit": sat_low, "kind": "lower_saturation"}
                )

        # 2. Group into series
        grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for r_i, row in enumerate(rows, start=1):
            yv = safe_float(row.get(metric))
            if yv is None:
                continue
            xv = safe_float(row.get(axis_col)) if axis_col else float(r_i)
            if xv is None:
                xv = float(r_i)
            s_key = "|".join(f"{g}={row.get(g, '')}" for g in group_cols) if group_cols else "all"
            ctx = {g: row.get(g) for g in group_cols}
            if rep_col and rep_col in row:
                ctx[rep_col] = row.get(rep_col)
            grouped[s_key].append({"row": r_i, "x": xv, "y": yv, "series": s_key, "context": ctx})

        for pts in grouped.values():
            pts.sort(key=lambda p: (p["x"], p["row"]))

        all_usable = [p for pts in grouped.values() for p in pts if p["row"] not in sat_set]
        _, pool_sc, _ = robust_location_scale([p["y"] for p in all_usable])

        # 3. Series-to-series systematic offset detection
        offset_series: set[str] = set()
        if len(grouped) >= 2:
            s_stats = []
            for sk, pts in grouped.items():
                u_pts = [p for p in pts if p["row"] not in sat_set]
                if len(u_pts) < 2:
                    continue
                ym, ys_sc, _ = robust_location_scale([p["y"] for p in u_pts])
                if ym is not None:
                    # Also use first-difference noise for sloped ramps
                    diffs = [u_pts[k + 1]["y"] - u_pts[k]["y"] for k in range(len(u_pts) - 1)]
                    _, d_sc, _ = robust_location_scale(diffs) if diffs else (None, 0.0, "")
                    s_stats.append((sk, ym, ys_sc or d_sc, [p["row"] for p in u_pts]))
            if len(s_stats) >= 2:
                grand_med = float(statistics.median([s[1] for s in s_stats]))
                noises = [s[2] for s in s_stats if s[2] > 1e-12]
                ref_sc = float(statistics.median(noises)) if noises else pool_sc
                if ref_sc > 1e-12:
                    for sk, ym, _, r_list in s_stats:
                        score = abs(ym - grand_med) / ref_sc
                        if score >= 4.0:
                            offset_series.add(sk)
                            level_shifts.append(
                                {
                                    "table": table.table_id,
                                    "metric": metric,
                                    "kind": "series_offset",
                                    "series": sk,
                                    "rows": r_list[:20],
                                    "median": round(ym, 6),
                                    "consensus_median": round(grand_med, 6),
                                    "offset": round(ym - grand_med, 6),
                                    "score": round(score, 4),
                                    "locator": f"{table.table_id}:{sk}(rows {r_list[0]}-{r_list[-1]})",
                                }
                            )

        # 4. Per-series trend, segment changepoint & Hampel spike detection
        for sk, pts in grouped.items():
            usable = [p for p in pts if p["row"] not in sat_set]
            if len(usable) < 2:
                continue
            step_rows: set[int] = set()
            if sk not in offset_series and len(usable) >= 6:
                cp = _detect_segment_changepoint(usable, pool_sc)
                if cp is not None:
                    cp.update({"table": table.table_id, "metric": metric, "series": sk, "kind": "segment_level_shift"})
                    level_shifts.append(cp)
                    step_rows.update(cp["rows_before"])
                    step_rows.update(cp["rows_after"])

            # Detect point anomalies (excluding saturated & interior step-shift rows)
            det_pts = [p for p in usable if p["row"] not in step_rows]
            local_hits: List[Dict[str, Any]] = []
            if len(det_pts) >= 3:
                ys = [p["y"] for p in det_pts]
                med, sc, sc_method = robust_location_scale(ys)
                hampel_res = _hampel_local_residuals(ys) if len(det_pts) >= 5 else []
                _, r_sc, _ = robust_location_scale(hampel_res) if hampel_res else (None, 0.0, "")
                if hampel_res:
                    if r_sc > 0.0:
                        r_sc = max(r_sc, 0.25 * sc if sc > 0 else 0.0, 0.01 * abs(med or 0.0), 1e-9)
                    elif any(abs(v) > 1e-9 for v in hampel_res):
                        # Noiseless ramp/baseline with isolated spike: MAD/IQR of residuals is 0, use fraction of series spread
                        r_sc = max(0.15 * sc if sc > 0 else 0.0, 0.02 * abs(med or 0.0), 1e-6)
                for idx, p in enumerate(det_pts):
                    z_lvl = ((p["y"] - med) / sc) if (sc > 1e-12 and med is not None) else None
                    z_res = (hampel_res[idx] / r_sc) if (hampel_res and r_sc > 1e-12) else None
                    cands = [abs(z) for z in (z_lvl, z_res) if z is not None]
                    if not cands:
                        continue
                    best_z = max(cands)
                    if best_z < z_cutoff:
                        continue
                    kind = "local_spike" if (z_res is not None and abs(z_res) >= z_cutoff) else "level_outlier"
                    local_hits.append(
                        {
                            "table": table.table_id,
                            "metric": metric,
                            "series": sk,
                            "row": p["row"],
                            "x": p["x"],
                            "value": round(p["y"], 6),
                            "robust_z": round(best_z, 4),
                            "z_level": _round_opt(z_lvl, 4),
                            "z_local_residual": _round_opt(z_res, 4),
                            "scale_method": sc_method,
                            "kind": kind,
                            "prev_value": round(det_pts[idx - 1]["y"], 6) if idx > 0 else None,
                            "next_value": round(det_pts[idx + 1]["y"], 6) if idx + 1 < len(det_pts) else None,
                            "deviation_from_median": round(p["y"] - (med or 0.0), 6),
                            "context": p["context"],
                            "locator": f"{table.table_id}:row {p['row']}({sk})",
                        }
                    )
            anomalies.extend(local_hits)

            trend_blk = _summarize_series_trend(usable)
            trend_blk.update({"table": table.table_id, "metric": metric, "series": sk})
            if local_hits:
                hit_rows = {h["row"] for h in local_hits}
                clean = [p for p in usable if p["row"] not in hit_rows]
                if len(clean) >= 3:
                    clean_t = _summarize_series_trend(clean)
                    trend_blk["outlier_excluded_trend"] = {
                        "n": clean_t["n"],
                        "direction": clean_t["direction"],
                        "ols_slope": clean_t["ols_slope"],
                        "theil_sen_slope": clean_t["theil_sen_slope"],
                        "r_squared": clean_t["r_squared"],
                    }
            series_trends.append(trend_blk)

    missing_cells = sum(1 for r in rows for v in r.values() if v in (None, ""))
    dup_rows = len(rows) - len({json.dumps(r, ensure_ascii=False, sort_keys=True) for r in rows})
    return {
        "table": table.table_id,
        "source_file": table.source_file,
        "sheet_or_var": table.sheet_or_var,
        "role": table.role,
        "rows": len(rows),
        "columns": headers[:40],
        "axis_column": axis_col,
        "group_columns": group_cols,
        "replicate_column": rep_col,
        "metrics": metric_cols,
        "units_by_column": units_by_col,
        "has_control_group": has_control,
        "min_replicates_per_cell": min_replicates,
        "missing_cells": missing_cells,
        "duplicate_rows": dup_rows,
        "formula_cells": table.formula_cells,
        "formula_errors": table.formula_errors,
        "formula_empty_cache": table.formula_empty_cache,
        "judge_columns_detected": judge_cols,
        "preamble": table.preamble[:4],
        "series_trends": series_trends[:30],
        "anomalies": anomalies,
        "level_shifts": level_shifts,
        "saturated_rows": saturated_rows,
    }


def _find_case_threshold(case_obj: Dict[str, Any], names: Tuple[str, ...], default: Optional[float]) -> Tuple[Optional[float], str]:
    lowered = {n.lower() for n in names}
    stack: List[Tuple[str, Any]] = [("", case_obj)]
    while stack:
        prefix, node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                path = f"{prefix}.{k}" if prefix else str(k)
                if k.lower() in lowered:
                    val = safe_float(v)
                    if val is not None:
                        return val, f"case:{path}"
                elif isinstance(v, (dict, list)):
                    stack.append((path, v))
        elif isinstance(node, list):
            for i, it in enumerate(node[:10]):
                if isinstance(it, dict):
                    stack.append((f"{prefix}[{i}]", it))
    return default, "default_policy"


def run_multimodal_analysis(
    bundle: IngestionBundle,
    work_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Dispatch each decoded artifact to its optimal statistical analyzer and reconcile cross-source ambiguities."""
    z_cut, z_src = _find_case_threshold(bundle.case_obj, ("outlier_z", "z_threshold", "anomaly_z", "point_z_cutoff"), 3.5)
    sat_hi, sat_hi_src = _find_case_threshold(bundle.case_obj, ("saturation_max", "range_max", "detector_max", "upper_limit"), None)
    sat_lo, sat_lo_src = _find_case_threshold(bundle.case_obj, ("saturation_min", "range_min", "detector_min", "lower_limit"), None)
    z_val = float(z_cut if z_cut is not None else 3.5)

    trace_reports: List[Dict[str, Any]] = []
    paired_reports: List[Dict[str, Any]] = []
    table_reports: List[Dict[str, Any]] = []
    metadata_sheets: List[Dict[str, Any]] = []

    # 1. Analyze native MAT/cell trace bundles
    for tb in bundle.trace_bundles:
        trace_reports.append(analyze_trace_cohort(tb, z_cutoff=max(z_val + 0.5, 4.0), work_dir=work_dir))

    # 2. Dispatch tables by structural modality
    for tbl in bundle.tables:
        if tbl.role != "primary_numeric_table":
            metadata_sheets.append(
                {
                    "table": tbl.table_id,
                    "role": tbl.role,
                    "rows": len(tbl.rows),
                    "preamble": tbl.preamble[:3],
                    "headers": tbl.headers[:12],
                }
            )
            continue
        wide_tb = _detect_wide_trace_table(tbl)
        if wide_tb is not None:
            trace_reports.append(analyze_trace_cohort(wide_tb, z_cutoff=max(z_val + 0.5, 4.0), work_dir=work_dir))
            continue
        paired = analyze_paired_splits(tbl, z_cutoff=z_val)
        if paired is not None:
            paired_reports.append(paired)
            continue
        table_reports.append(analyze_assay_table(tbl, z_cutoff=z_val, sat_low=sat_lo, sat_high=sat_hi))

    # 3. Aggregate anomalies, shifts, saturation & cross-source ambiguities
    all_anomalies: List[Dict[str, Any]] = []
    all_shifts: List[Dict[str, Any]] = []
    all_saturated: List[Dict[str, Any]] = []

    for tr in trace_reports:
        all_anomalies.extend(tr.get("anomalous_traces") or [])
        all_saturated.extend(tr.get("saturated_traces") or [])
    for pr in paired_reports:
        all_anomalies.extend(pr.get("split_anomalies") or [])
    for tb_r in table_reports:
        all_anomalies.extend(tb_r.get("anomalies") or [])
        all_shifts.extend(tb_r.get("level_shifts") or [])
        all_saturated.extend(tb_r.get("saturated_rows") or [])

    # Deduplicate anomalies deterministically
    seen_a: set[Tuple[Any, ...]] = set()
    dedup_anomalies: List[Dict[str, Any]] = []
    for item in all_anomalies:
        key = (item.get("table"), item.get("metric"), item.get("row"), item.get("trace_id"), item.get("series"))
        if key not in seen_a:
            seen_a.add(key)
            dedup_anomalies.append(item)

    # Cross-source reconciliation & ambiguity detection
    ambiguities: List[Dict[str, Any]] = []
    declared_units: Dict[str, str] = {}
    for tb_r in table_reports:
        for col, u in (tb_r.get("units_by_column") or {}).items():
            declared_units[f"{tb_r['table']}:{col}"] = u
    doc_units = sorted({u for d in bundle.documents for u in d.units_found})

    if not declared_units and (table_reports or trace_reports):
        ambiguities.append(
            {
                "kind": "unit_ambiguity",
                "detail": "数值表头或轨迹变量未显式声明物理单位；未执行静默单位换算，所有统计仅在原始数值尺度内成立。",
                "pdf_units_mentioned": doc_units[:12],
            }
        )
    elif len(set(declared_units.values())) > 1:
        ambiguities.append(
            {
                "kind": "multi_unit_check",
                "detail": f"检测到多类单位声明（{sorted(set(declared_units.values()))}），跨表或跨列对比前须确认量纲一致，未做自动换算。",
                "units_by_column": declared_units,
            }
        )

    if z_src == "default_policy":
        ambiguities.append(
            {
                "kind": "threshold_ambiguity",
                "detail": f"输入未显式指定异常判定阈值，采用稳健默认阈值 |z|>={z_val}（轨迹形态默认 >=4.0），需领域专家按方法学SOP确认。",
            }
        )

    for tb_r in table_reports:
        if tb_r.get("formula_errors") or tb_r.get("formula_empty_cache"):
            ambiguities.append(
                {
                    "kind": "workbook_formula_integrity",
                    "table": tb_r["table"],
                    "formula_errors": tb_r["formula_errors"][:8],
                    "formula_empty_cache": tb_r["formula_empty_cache"][:8],
                    "detail": "工作簿存在公式报错或缓存值为空单元格，须回查原始 Excel 公式计算链路。",
                }
            )
        if tb_r.get("min_replicates_per_cell") is not None and int(tb_r["min_replicates_per_cell"]) < 2:
            ambiguities.append(
                {
                    "kind": "low_replicate_count",
                    "table": tb_r["table"],
                    "detail": f"表 {tb_r['table']} 存在单次测定单元（min_replicates={tb_r['min_replicates_per_cell']}），不可把单次读数当作重复均值。",
                }
            )
        if tb_r.get("group_columns") and not tb_r.get("has_control_group"):
            ambiguities.append(
                {
                    "kind": "control_group_not_identified",
                    "table": tb_r["table"],
                    "detail": f"表 {tb_r['table']} 分组列 {tb_r['group_columns']} 中未识别出显式空白/阴性/阳性对照标签，因果排除受限。",
                }
            )
        if tb_r.get("judge_columns_detected"):
            ambiguities.append(
                {
                    "kind": "llm_judge_signal_isolation",
                    "table": tb_r["table"],
                    "columns": tb_r["judge_columns_detected"],
                    "detail": "检测到评审/Judge类字段；此类记录仅作次级评分信号，严禁替代湿实验测量真值。",
                }
            )

    primary_count = len(trace_reports) + len(paired_reports) + len(table_reports)
    return {
        "case_id": bundle.case_id,
        "case_missing": bundle.case_missing,
        "case_empty": bundle.case_empty,
        "case_loaded": bundle.case_loaded,
        "primary_modalities_analyzed": primary_count,
        "thresholds": {
            "outlier_z": z_val,
            "outlier_z_source": z_src,
            "saturation_max": sat_hi,
            "saturation_max_source": sat_hi_src,
            "saturation_min": sat_lo,
            "saturation_min_source": sat_lo_src,
        },
        "manifest": bundle.manifest,
        "mat_variables": bundle.mat_variables[:32],
        "sheet_inventory": bundle.sheet_inventory,
        "metadata_or_index_sheets": metadata_sheets[:24],
        "documents": [
            {
                "source_file": d.source_file,
                "doc_kind": d.doc_kind,
                "reader": d.reader,
                "page_count": d.page_count,
                "char_count": d.char_count,
                "extracted_relpath": d.extracted_relpath,
                "headings": d.headings[:10],
                "units_found": d.units_found[:16],
                "spec_lines": d.spec_lines[:16],
                "note": d.note,
            }
            for d in bundle.documents
        ],
        "trace_cohorts": trace_reports,
        "paired_experiments": paired_reports,
        "assay_tables": table_reports,
        "anomalies": dedup_anomalies[:30],
        "zero_anomaly_verified": (primary_count > 0 and len(dedup_anomalies) == 0),
        "level_shifts": all_shifts[:20],
        "saturated_records": all_saturated[:20],
        "ambiguities": ambiguities,
        "unreadable_files": bundle.unreadable_files,
        "ingest_errors": bundle.ingest_errors,
    }
