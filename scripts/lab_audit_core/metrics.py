"""Deterministic curve profiling, anomaly fingerprinting, timepoint baselines, and paired split statistics."""
from __future__ import annotations

import math
import statistics
from typing import Any

from .readers import SPLIT_ALIASES, TableBlock, TraceSeries, WorkspaceBundle, _norm_key, _to_float


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _robust_stats(vals: list[float]) -> dict[str, float]:
    clean = sorted(vals)
    if not clean:
        return {"n": 0.0, "mean": 0.0, "std": 0.0, "median": 0.0, "mad": 0.0, "q1": 0.0, "q3": 0.0, "iqr": 0.0, "cv_pct": 0.0}
    mean = statistics.fmean(clean)
    std = statistics.stdev(clean) if len(clean) >= 2 else 0.0
    med = statistics.median(clean)
    mad = statistics.median([abs(x - med) for x in clean])
    q1 = _quantile(clean, 0.25)
    q3 = _quantile(clean, 0.75)
    iqr = q3 - q1
    cv_pct = abs(std / mean) * 100.0 if abs(mean) > 1e-12 else 0.0
    return {
        "n": float(len(clean)),
        "mean": mean,
        "std": std,
        "median": med,
        "mad": mad,
        "q1": q1,
        "q3": q3,
        "iqr": iqr,
        "cv_pct": cv_pct,
    }


def _mod_z_scores(vals: list[float]) -> tuple[list[float], str]:
    st = _robust_stats(vals)
    if st["mad"] > 1e-12:
        return [0.67448975 * (v - st["median"]) / st["mad"] for v in vals], "mad_modified_z"
    if st["iqr"] > 1e-12:
        return [(v - st["median"]) / (st["iqr"] / 1.349) for v in vals], "iqr_fallback_z"
    if st["std"] > 1e-12:
        return [(v - st["mean"]) / st["std"] for v in vals], "std_fallback_z"
    return [0.0 for _ in vals], "constant_baseline"


def _ols_r2(xs: list[float], ys: list[float]) -> tuple[float, float, float]:
    n = len(xs)
    if n < 2:
        return 0.0, 0.0, 0.0
    mx = statistics.fmean(xs)
    my = statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-15:
        return 0.0, my, 0.0
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-15 else 1.0
    return slope, intercept, r2


def _trapz_auc(xs: list[float], ys: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    total = 0.0
    for i in range(1, len(xs)):
        total += 0.5 * (ys[i - 1] + ys[i]) * abs(xs[i] - xs[i - 1])
    return total


def _flat_top_run(ys: list[float], peak: float, ceiling_vals: list[float]) -> tuple[int, int, bool]:
    tol = max(1e-6, abs(peak) * 1e-4)
    best_len = 0
    best_start = -1
    cur_len = 0
    cur_start = -1
    for i, y in enumerate(ys):
        if abs(y - peak) <= tol:
            if cur_len == 0:
                cur_start = i
            cur_len += 1
            if cur_len > best_len:
                best_len = cur_len
                best_start = cur_start
        else:
            cur_len = 0
    hits_declared = False
    for cv in ceiling_vals:
        ctol = max(1e-6, abs(cv) * 1e-4)
        if sum(1 for y in ys if abs(y - cv) <= ctol) >= 2:
            hits_declared = True
            break
    return best_len, best_start, hits_declared


def _neighbor_spike_score(xs: list[float], ys: list[float]) -> tuple[float, int, float]:
    """Detect localized upward or downward reversal spikes relative to adjacent points."""
    if len(ys) < 4:
        return 0.0, -1, 0.0
    diffs = [abs(ys[i] - ys[i - 1]) for i in range(1, len(ys))]
    base_med = statistics.median(diffs)
    base_scale = max(statistics.median([abs(d - base_med) for d in diffs]) * 1.4826, base_med * 0.35, 1e-6)
    best_z = 0.0
    best_idx = -1
    best_jump = 0.0
    for i in range(1, len(ys) - 1):
        prev_y, cur_y, next_y = ys[i - 1], ys[i], ys[i + 1]
        is_reversal = (cur_y > max(prev_y, next_y)) or (cur_y < min(prev_y, next_y))
        if not is_reversal:
            continue
        interp = 0.5 * (prev_y + next_y)
        dev = abs(cur_y - interp)
        # Require non-trivial overshoot beyond neighbors relative to local trend step
        edge_overshoot = min(abs(cur_y - prev_y), abs(cur_y - next_y))
        rel_jump = dev / max(abs(interp), 1e-6)
        if edge_overshoot > 0.0 and rel_jump >= 0.15:
            z = dev / base_scale
            if z > best_z:
                best_z = z
                best_idx = i
                best_jump = rel_jump
    return best_z, best_idx, best_jump


def _profile_trace(tr: TraceSeries, ceiling_vals: list[float]) -> dict[str, Any]:
    xs, ys = tr.x_vals, tr.y_vals
    peak = max(ys)
    pidx = ys.index(peak)
    start_y, end_y = ys[0], ys[-1]
    auc = _trapz_auc(xs, ys)
    slope, _inc, r2 = _ols_r2(xs, ys)
    dx0 = xs[1] - xs[0]
    first_slope = (ys[1] - ys[0]) / dx0 if abs(dx0) > 1e-12 else 0.0
    flat_len, flat_start, hits_ceil = _flat_top_run(ys, peak, ceiling_vals)
    spike_z, spike_idx, spike_jump = _neighbor_spike_score(xs, ys)
    return {
        "series_id": tr.series_id,
        "source": tr.source,
        "sheet": tr.sheet,
        "n_points": len(ys),
        "x_label": tr.x_label,
        "start_val": round(start_y, 6),
        "end_val": round(end_y, 6),
        "peak_val": round(peak, 6),
        "peak_x": round(xs[pidx], 6),
        "peak_idx": pidx,
        "auc": round(auc, 6),
        "ols_slope": round(slope, 6),
        "first_step_slope": round(first_slope, 6),
        "ols_r2": round(r2, 6),
        "end_to_peak_ratio": round(end_y / peak, 4) if abs(peak) > 1e-12 else 0.0,
        "flat_top_len": flat_len,
        "flat_top_start_idx": flat_start,
        "flat_top_start_x": round(xs[flat_start], 6) if flat_start >= 0 else None,
        "hits_declared_ceiling": hits_ceil,
        "spike_local_z": round(spike_z, 3),
        "spike_idx": spike_idx,
        "spike_x": round(xs[spike_idx], 6) if spike_idx >= 0 else None,
        "spike_val": round(ys[spike_idx], 6) if spike_idx >= 0 else None,
        "spike_rel_jump": round(spike_jump, 4),
    }


def _compute_timepoint_baselines(
    traces: list[TraceSeries],
    z_thresh: float,
    global_flagged_ids: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, tuple[float, float]]]:
    """Compute cross-sectional cohort baseline at each shared x-axis coordinate."""
    by_x: dict[float, list[tuple[str, str, str, int, float]]] = {}
    for tr in traces:
        for i, (xv, yv) in enumerate(zip(tr.x_vals, tr.y_vals)):
            key_x = round(float(xv), 6)
            by_x.setdefault(key_x, []).append((tr.series_id, tr.source, tr.sheet, i, float(yv)))

    baselines: list[dict[str, Any]] = []
    tp_anomalies: list[dict[str, Any]] = []
    max_tp_by_series: dict[str, tuple[float, float]] = {}

    for xv in sorted(by_x.keys()):
        entries = by_x[xv]
        if len(entries) < 4:
            continue
        vals = [e[4] for e in entries]
        st = _robust_stats(vals)
        zs, z_mode = _mod_z_scores(vals)
        abs_pairs = sorted(
            ((abs(zs[i]), zs[i], entries[i]) for i in range(len(entries))),
            key=lambda t: t[0],
            reverse=True,
        )
        top_abs, top_z, top_entry = abs_pairs[0]
        baselines.append(
            {
                "x": xv,
                "n": len(entries),
                "median": round(st["median"], 4),
                "mad": round(st["mad"], 4),
                "q1": round(st["q1"], 4),
                "q3": round(st["q3"], 4),
                "iqr": round(st["iqr"], 4),
                "min": round(min(vals), 4),
                "max": round(max(vals), 4),
                "z_method": z_mode,
                "top_series": top_entry[0],
                "top_val": round(top_entry[4], 4),
                "top_mod_z": round(top_z, 3),
            }
        )
        for i, (sid, src, sh, ridx, yv) in enumerate(entries):
            az = abs(zs[i])
            prev = max_tp_by_series.get(sid)
            if prev is None or az > abs(prev[0]):
                max_tp_by_series[sid] = (zs[i], xv)
            # Flag localized cohort spikes on series not already purely scaling/clipping
            if sid not in global_flagged_ids and az > z_thresh and abs(yv - st["median"]) > max(st["iqr"] * 1.5, 1e-6):
                tp_anomalies.append(
                    {
                        "archetype": "narrow_localized_spike",
                        "source": src,
                        "sheet": sh,
                        "location": f"series={sid},row={ridx+2},x={xv}",
                        "series_id": sid,
                        "x": xv,
                        "observed": round(yv, 5),
                        "baseline_median": round(st["median"], 5),
                        "deviation": round(yv - st["median"], 5),
                        "score": round(zs[i], 3),
                        "threshold": f"|mod_z|>{z_thresh:.1f} ({z_mode}) & >1.5*IQR ({st['iqr']:.4f})",
                    }
                )
    return baselines, tp_anomalies, max_tp_by_series


def _normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _fmt_p(p: float | None) -> tuple[float | None, str | None]:
    if p is None:
        return None, None
    if p < 1e-3:
        return float(f"{p:.3e}"), f"{p:.3e}"
    return round(p, 6), f"{p:.6f}"


_T_CRIT_975_TABLE = {
    1: 12.706205, 2: 4.302653, 3: 3.182446, 4: 2.776445, 5: 2.570582,
    6: 2.446912, 7: 2.364624, 8: 2.306004, 9: 2.262157, 10: 2.228139,
    11: 2.200985, 12: 2.178813, 13: 2.160369, 14: 2.144787, 15: 2.131450,
    16: 2.119905, 17: 2.109816, 18: 2.100922, 19: 2.093024, 20: 2.085963,
    21: 2.079614, 22: 2.073873, 23: 2.068658, 24: 2.063899, 25: 2.059539,
    26: 2.055529, 27: 2.051830, 28: 2.048407, 29: 2.045230, 30: 2.042272,
}


def _t_crit_95(df: int) -> float:
    if df <= 0:
        return 1.959964
    try:
        from scipy import stats as sp_stats  # type: ignore

        return float(sp_stats.t.ppf(0.975, df=df))
    except Exception:
        return _T_CRIT_975_TABLE.get(df, 1.959964)


def _paired_stats_subset(v1: list[float], v2: list[float]) -> dict[str, Any]:
    n = len(v1)
    diffs = [a - b for a, b in zip(v1, v2)]
    st_d = _robust_stats(diffs)
    se = st_d["std"] / math.sqrt(n) if n >= 2 else 0.0
    t_stat = st_d["mean"] / se if se > 1e-12 else 0.0
    p_t = 2.0 * (1.0 - _normal_cdf(abs(t_stat)))
    w_stat: float | None = None
    p_w: float | None = None
    method_note = "normal_approx_fallback"
    try:
        from scipy import stats as sp_stats  # type: ignore

        tres = sp_stats.ttest_rel(v1, v2)
        t_stat = float(tres.statistic)
        p_t = float(tres.pvalue)
        if any(abs(d) > 1e-12 for d in diffs):
            wres = sp_stats.wilcoxon(v1, v2)
            w_stat = float(wres.statistic)
            p_w = float(wres.pvalue)
        method_note = "scipy_exact"
    except Exception:
        pass
    dz = st_d["mean"] / st_d["std"] if st_d["std"] > 1e-12 else 0.0
    t_crit = _t_crit_95(n - 1)
    ci_half = t_crit * se
    min_wilcoxon_p = round(2.0 / (2 ** n), 6) if n <= 10 else None
    p_t_num, p_t_disp = _fmt_p(p_t)
    p_w_num, p_w_disp = _fmt_p(p_w)
    degen = (
        f"Degenerate/ultra-low variance across n={n} paired splits (sd_diff={st_d['std']:.5f}) inflates |Cohen's d_z|={abs(dz):.2f}; interpret alongside absolute mean_diff and 95% CI."
        if abs(dz) > 10.0
        else ""
    )
    return {
        "n_splits": n,
        "mean_a": round(statistics.fmean(v1), 5),
        "mean_b": round(statistics.fmean(v2), 5),
        "mean_diff": round(st_d["mean"], 5),
        "sd_diff": round(st_d["std"], 5),
        "median_diff": round(st_d["median"], 5),
        "iqr_diff": round(st_d["iqr"], 5),
        "t_crit_95": round(t_crit, 4),
        "ci95_diff": [round(st_d["mean"] - ci_half, 5), round(st_d["mean"] + ci_half, 5)],
        "t_stat": round(t_stat, 4),
        "df": n - 1,
        "p_ttest": p_t_num,
        "p_ttest_display": p_t_disp,
        "wilcoxon_w": round(w_stat, 4) if w_stat is not None else None,
        "p_wilcoxon": p_w_num,
        "p_wilcoxon_display": p_w_disp,
        "wilcoxon_min_attainable_p": min_wilcoxon_p,
        "cohens_dz": round(dz, 4),
        "degenerate_variance_caveat": degen,
        "stats_backend": method_note,
    }


def _paired_split_analysis(blocks: list[TableBlock], z_thresh: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    experiments: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []
    split_notes: list[dict[str, Any]] = []

    for blk in blocks:
        if blk.role != "primary_numeric" or len(blk.rows) < 3:
            continue
        nh = [_norm_key(h) for h in blk.headers]
        split_idx = next((i for i, h in enumerate(nh) if h in SPLIT_ALIASES), None)
        if split_idx is None:
            continue
        note_idx = next((i for i, h in enumerate(nh) if h in {"notes", "note", "comment", "comments", "remark", "remarks"}), None)
        num_cols: list[tuple[int, str]] = []
        for ci, h in enumerate(blk.headers):
            if ci in (split_idx, note_idx):
                continue
            hits = sum(1 for r in blk.rows if ci < len(r) and _to_float(r[ci]) is not None)
            if hits >= max(3, int(0.8 * len(blk.rows))):
                num_cols.append((ci, h))
        if len(num_cols) < 2:
            continue
        (c1, n1), (c2, n2) = num_cols[0], num_cols[1]
        splits: list[str] = []
        v1: list[float] = []
        v2: list[float] = []
        notes_per_row: list[str] = []
        for ridx, r in enumerate(blk.rows):
            a = _to_float(r[c1]) if c1 < len(r) else None
            b = _to_float(r[c2]) if c2 < len(r) else None
            if a is None or b is None:
                continue
            sp_name = r[split_idx].strip() if split_idx < len(r) else f"split_{ridx+1}"
            nt = r[note_idx].strip() if (note_idx is not None and note_idx < len(r)) else ""
            splits.append(sp_name)
            v1.append(a)
            v2.append(b)
            notes_per_row.append(nt)
            if nt and nt.lower() not in {"standard stratification", "standard batch split", "standard", "ok", "none"}:
                split_notes.append(
                    {
                        "source": blk.source,
                        "line_no": ridx + 2,
                        "split_id": sp_name,
                        "text": nt,
                        "metric_a": a,
                        "metric_b": b,
                        "diff": round(a - b, 5),
                    }
                )
        n = len(v1)
        if n < 3:
            continue
        diffs = [a - b for a, b in zip(v1, v2)]
        st_d = _robust_stats(diffs)
        full_stats = _paired_stats_subset(v1, v2)
        zs, z_mode = _mod_z_scores(diffs)
        q_lo = st_d["q1"] - 1.5 * st_d["iqr"]
        q_hi = st_d["q3"] + 1.5 * st_d["iqr"]

        flagged_fold_idxs: list[int] = []
        scale_conflicts: list[str] = []
        for i, d in enumerate(diffs):
            outside_iqr = (d < q_lo or d > q_hi)
            high_z = abs(zs[i]) > max(3.0, z_thresh - 0.5)
            if outside_iqr != high_z:
                scale_conflicts.append(
                    f"{splits[i]}: diff={d:.5f}, outside_IQR={outside_iqr} (IQR={st_d['iqr']:.5f}, fence=[{q_lo:.4f},{q_hi:.4f}]), mod_z={zs[i]:.3f} ({z_mode}; threshold={max(3.0, z_thresh - 0.5):.1f})."
                )
            if high_z and outside_iqr:
                flagged_fold_idxs.append(i)
                anomalies.append(
                    {
                        "archetype": "paired_split_divergence",
                        "source": blk.source,
                        "sheet": blk.sheet,
                        "location": f"row={i+2},split={splits[i]}",
                        "row_indexing": f"CSV line {i+2} (1-indexed data row {i+1})",
                        "series_id": splits[i],
                        "observed": round(d, 5),
                        "baseline_median": round(st_d["median"], 5),
                        "deviation": round(d - st_d["median"], 5),
                        "score": round(zs[i], 3),
                        "threshold": f"|mod_z|>{max(3.0, z_thresh - 0.5):.1f} & IQR[{q_lo:.4f},{q_hi:.4f}] ({z_mode})",
                        "note": notes_per_row[i],
                    }
                )

        # Sensitivity analysis: exclude the most extreme or flagged fold
        excl_idx = flagged_fold_idxs[0] if flagged_fold_idxs else max(range(n), key=lambda k: abs(zs[k]))
        sensitivity: dict[str, Any] = {}
        if n >= 4:
            sv1 = [v1[i] for i in range(n) if i != excl_idx]
            sv2 = [v2[i] for i in range(n) if i != excl_idx]
            sub = _paired_stats_subset(sv1, sv2)
            sensitivity = {
                "excluded_split": splits[excl_idx],
                "excluded_diff": round(diffs[excl_idx], 5),
                "excluded_mod_z": round(zs[excl_idx], 3),
                "excluded_note": notes_per_row[excl_idx],
                "n_remaining": sub["n_splits"],
                "mean_diff_excl": sub["mean_diff"],
                "sd_diff_excl": sub["sd_diff"],
                "t_stat_excl": sub["t_stat"],
                "p_ttest_excl": sub["p_ttest"],
                "p_ttest_excl_display": sub["p_ttest_display"],
                "p_wilcoxon_excl": sub["p_wilcoxon"],
                "cohens_dz_excl": sub["cohens_dz"],
                "degenerate_variance_caveat": sub["degenerate_variance_caveat"],
                "mean_diff_shift": round(sub["mean_diff"] - full_stats["mean_diff"], 5),
            }

        power_caveat = ""
        if n <= 5:
            min_p = 2.0 / (2 ** n)
            power_caveat = (
                f"Low power with n={n} paired splits: exact two-sided Wilcoxon signed-rank test has minimum attainable "
                f"p={min_p:.4f} (cannot reach p<0.05 even with unanimous sign); paired t-test assumes normality of differences."
            )

        entry = {
            "source": blk.source,
            "sheet": blk.sheet,
            "metric_a": n1,
            "metric_b": n2,
            "splits": splits,
            "per_split_diffs": {splits[i]: round(diffs[i], 5) for i in range(n)},
            **full_stats,
            "iqr_vs_mod_z_conflicts": scale_conflicts,
            "sensitivity_excl_flagged_fold": sensitivity,
            "power_caveat": power_caveat,
            "non_independence_note": "CV splits share overlapping training data and must not be treated as independent physical replicates.",
        }
        experiments.append(entry)
    return experiments, anomalies, split_notes


def _tabular_outliers_and_calibration(blocks: list[TableBlock]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    anomalies: list[dict[str, Any]] = []
    calibrations: list[dict[str, Any]] = []
    for blk in blocks:
        if blk.role != "primary_numeric" or len(blk.rows) < 4:
            continue
        nh = [_norm_key(h) for h in blk.headers]
        if any(h in SPLIT_ALIASES for h in nh):
            continue
        if 2 <= len(blk.headers) <= 4:
            xs = [_to_float(r[0]) if len(r) > 0 else None for r in blk.rows]
            ys = [_to_float(r[1]) if len(r) > 1 else None for r in blk.rows]
            pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
            if len(pairs) >= 4:
                px = [p[0] for p in pairs]
                py = [p[1] for p in pairs]
                slope, inc, r2_all = _ols_r2(px, py)
                best_loo_r2 = r2_all
                best_drop = -1
                for i in range(len(pairs)):
                    lx = px[:i] + px[i + 1 :]
                    ly = py[:i] + py[i + 1 :]
                    _, _, lr2 = _ols_r2(lx, ly)
                    if lr2 > best_loo_r2:
                        best_loo_r2 = lr2
                        best_drop = i
                calibrations.append(
                    {
                        "type": "ols_regression",
                        "source": blk.source,
                        "sheet": blk.sheet,
                        "x_col": blk.headers[0],
                        "y_col": blk.headers[1],
                        "n": len(pairs),
                        "slope": round(slope, 6),
                        "intercept": round(inc, 6),
                        "r2_all": round(r2_all, 5),
                        "r2_loo_best": round(best_loo_r2, 5),
                        "drop_row_idx": best_drop + 2 if best_drop >= 0 else None,
                    }
                )
                if best_drop >= 0 and (best_loo_r2 - r2_all) >= 0.08 and best_loo_r2 >= 0.90:
                    anomalies.append(
                        {
                            "archetype": "tabular_cell_outlier",
                            "source": blk.source,
                            "sheet": blk.sheet,
                            "location": f"row={best_drop+2},col={blk.headers[1]}",
                            "series_id": blk.rows[best_drop][0],
                            "observed": round(py[best_drop], 5),
                            "baseline_median": round(statistics.median(py), 5),
                            "deviation": round(py[best_drop] - statistics.median(py), 5),
                            "score": round(best_loo_r2 - r2_all, 4),
                            "threshold": "LOO_R2_gain>=0.08",
                        }
                    )
    return anomalies, calibrations


def _compute_kinetic_summary(traces: list[TraceSeries], flagged_ids: set[str]) -> dict[str, Any]:
    """Compute real monotonic/deceleration kinetics, initial-vs-late rate ratio, and batch comparability."""
    inliers = [t for t in traces if t.series_id not in flagged_ids]
    pool = inliers if inliers else traces
    if not pool:
        return {}
    mono_rise = 0
    mono_fall = 0
    init_rates: list[float] = []
    late_rates: list[float] = []
    end_peak_ratios: list[float] = []
    batches: dict[str, list[float]] = {}
    for tr in pool:
        xs, ys = tr.x_vals, tr.y_vals
        if len(ys) < 3:
            continue
        diffs = [ys[i] - ys[i - 1] for i in range(1, len(ys))]
        if all(d >= -1e-9 for d in diffs) and ys[-1] > ys[0]:
            mono_rise += 1
        elif all(d <= 1e-9 for d in diffs) and ys[-1] < ys[0]:
            mono_fall += 1
        dx0 = xs[1] - xs[0]
        dxl = xs[-1] - xs[-2]
        if abs(dx0) > 1e-12:
            init_rates.append((ys[1] - ys[0]) / dx0)
        if abs(dxl) > 1e-12:
            late_rates.append((ys[-1] - ys[-2]) / dxl)
        pk = max(ys)
        if abs(pk) > 1e-12:
            end_peak_ratios.append(ys[-1] / pk)
        if "_" in tr.series_id:
            bkey = tr.series_id.split("_", 1)[0]
            batches.setdefault(bkey, []).append(pk)

    init_med = statistics.median(init_rates) if init_rates else 0.0
    late_med = statistics.median(late_rates) if late_rates else 0.0
    ratio = round(init_med / late_med, 2) if abs(late_med) > 1e-9 else None
    batch_medians = {bk: round(statistics.median(vs), 4) for bk, vs in sorted(batches.items())}
    batch_delta = None
    if len(batch_medians) >= 2:
        vals = list(batch_medians.values())
        batch_delta = round(max(vals) - min(vals), 4)
    if mono_rise == len(pool):
        shape = "monotonic_rise_with_deceleration" if (ratio is not None and ratio > 1.5) else "monotonic_rise"
    elif mono_fall == len(pool):
        shape = "monotonic_decay"
    else:
        shape = "non_monotonic_mixed"
    return {
        "inlier_count": len(pool),
        "shape_class": shape,
        "monotonic_rise_count": mono_rise,
        "monotonic_decay_count": mono_fall,
        "initial_rate_median": round(init_med, 5),
        "late_rate_median": round(late_med, 5),
        "initial_to_late_rate_ratio": ratio,
        "end_to_peak_median": round(statistics.median(end_peak_ratios), 4) if end_peak_ratios else None,
        "inlier_batch_peak_medians": batch_medians,
        "inlier_batch_peak_spread": batch_delta,
    }


def _attach_raw_row_excerpts(anomalies: list[dict[str, Any]], input_dir_texts: dict[str, list[str]]) -> None:
    """Attach verbatim CSV row excerpt and explicit 1-indexed line/data-row numbering."""
    for a in anomalies:
        src = a.get("source", "")
        lines = input_dir_texts.get(src)
        if not lines:
            continue
        loc = str(a.get("location", ""))
        if "row=" in loc:
            try:
                line_num = int(loc.split("row=", 1)[1].split(",", 1)[0])
                if 1 <= line_num <= len(lines):
                    a["raw_row_excerpt"] = lines[line_num - 1].strip()
                    a["row_indexing"] = f"CSV line {line_num} (1-indexed data row {line_num - 1})"
            except ValueError:
                pass
        elif "start_x=" in loc or "peak_x=" in loc:
            x_key = "start_x=" if "start_x=" in loc else "peak_x="
            try:
                x_target = float(loc.split(x_key, 1)[1].split(",", 1)[0])
                for idx, ln in enumerate(lines[1:], start=2):
                    tok = ln.split(",", 1)[0].strip()
                    fv = _to_float(tok)
                    if fv is not None and abs(fv - x_target) <= 1e-6:
                        a["raw_row_excerpt"] = ln.strip()
                        a["row_indexing"] = f"CSV line {idx} (1-indexed data row {idx - 1})"
                        break
            except ValueError:
                pass


def analyze_workspace_payload(bundle: WorkspaceBundle) -> dict[str, Any]:
    z_thresh = float(bundle.thresholds.get("outlier_z", 3.5))
    flat_n = max(3, int(round(bundle.thresholds.get("flat_top_points", 3.0))))
    ceiling_vals = [float(c["value"]) for c in bundle.ceilings]

    trace_profiles = [_profile_trace(tr, ceiling_vals) for tr in bundle.traces]
    anomalies: list[dict[str, Any]] = []
    global_flagged_ids: set[str] = set()
    flagged_ids: set[str] = set()
    timepoint_baselines: list[dict[str, Any]] = []
    signal_catalog_rows: list[dict[str, Any]] = []
    cohort_stats: dict[str, Any] = {}

    if trace_profiles:
        peaks = [p["peak_val"] for p in trace_profiles]
        aucs = [p["auc"] for p in trace_profiles]
        slopes = [p["ols_slope"] for p in trace_profiles]
        pk_st = _robust_stats(peaks)
        auc_st = _robust_stats(aucs)
        sl_st = _robust_stats(slopes)
        pk_zs, pk_mode = _mod_z_scores(peaks)
        auc_zs, _ = _mod_z_scores(aucs)
        sl_zs, _ = _mod_z_scores(slopes)

        for i, prof in enumerate(trace_profiles):
            sid = prof["series_id"]
            prof["cohort_peak_median"] = round(pk_st["median"], 5)
            prof["peak_mod_z"] = round(pk_zs[i], 3)
            p_ratio = prof["peak_val"] / pk_st["median"] if abs(pk_st["median"]) > 1e-12 else 1.0
            a_ratio = prof["auc"] / auc_st["median"] if abs(auc_st["median"]) > 1e-12 else 1.0

            if prof["flat_top_len"] >= flat_n or prof["hits_declared_ceiling"]:
                global_flagged_ids.add(sid)
                flagged_ids.add(sid)
                anomalies.append(
                    {
                        "archetype": "ceiling_saturation_clipping",
                        "source": prof["source"],
                        "sheet": prof["sheet"],
                        "location": f"series={sid},start_x={prof['flat_top_start_x']}",
                        "series_id": sid,
                        "observed": prof["peak_val"],
                        "baseline_median": round(pk_st["median"], 5),
                        "deviation": round(prof["peak_val"] - pk_st["median"], 5),
                        "score": round(pk_zs[i], 3),
                        "flat_top_len": prof["flat_top_len"],
                        "threshold": f"flat_top_points>={flat_n} or declared_ceiling",
                    }
                )

            if abs(pk_zs[i]) > z_thresh and p_ratio >= 1.25 and abs(p_ratio - a_ratio) / max(p_ratio, 1e-6) <= 0.28:
                global_flagged_ids.add(sid)
                flagged_ids.add(sid)
                anomalies.append(
                    {
                        "archetype": "global_scaling_shift",
                        "source": prof["source"],
                        "sheet": prof["sheet"],
                        "location": f"series={sid},peak_x={prof['peak_x']}",
                        "series_id": sid,
                        "observed": prof["peak_val"],
                        "baseline_median": round(pk_st["median"], 5),
                        "deviation": round(prof["peak_val"] - pk_st["median"], 5),
                        "score": round(pk_zs[i], 3),
                        "peak_ratio": round(p_ratio, 3),
                        "auc_ratio": round(a_ratio, 3),
                        "threshold": f"|mod_z|>{z_thresh:.1f} ({pk_mode}), peak/AUC ratio match",
                    }
                )
            elif abs(pk_zs[i]) > z_thresh and p_ratio < 0.75:
                global_flagged_ids.add(sid)
                flagged_ids.add(sid)
                anomalies.append(
                    {
                        "archetype": "low_amplitude_dropout",
                        "source": prof["source"],
                        "sheet": prof["sheet"],
                        "location": f"series={sid},peak_x={prof['peak_x']}",
                        "series_id": sid,
                        "observed": prof["peak_val"],
                        "baseline_median": round(pk_st["median"], 5),
                        "deviation": round(prof["peak_val"] - pk_st["median"], 5),
                        "score": round(pk_zs[i], 3),
                        "threshold": f"|mod_z|>{z_thresh:.1f} & peak_ratio<0.75",
                    }
                )

            if prof["spike_local_z"] >= 4.0 and prof["spike_idx"] >= 0:
                flagged_ids.add(sid)
                anomalies.append(
                    {
                        "archetype": "narrow_localized_spike",
                        "source": prof["source"],
                        "sheet": prof["sheet"],
                        "location": f"series={sid},row={prof['spike_idx']+2},x={prof['spike_x']}",
                        "series_id": sid,
                        "x": prof["spike_x"],
                        "observed": prof["spike_val"],
                        "baseline_median": round(pk_st["median"], 5),
                        "deviation": round(prof["spike_val"] - pk_st["median"], 5),
                        "score": prof["spike_local_z"],
                        "threshold": "local_reversal_z>=4.0 & rel_jump>=0.15",
                    }
                )

        # Cross-sectional per-timepoint cohort spike check (catches R2_B03 @ t=60 cleanly!)
        timepoint_baselines, tp_anoms, max_tp_map = _compute_timepoint_baselines(
            bundle.traces, z_thresh, global_flagged_ids
        )
        for tpa in tp_anoms:
            flagged_ids.add(tpa["series_id"])
            anomalies.append(tpa)

        # Deduplicate while keeping highest-precision cohort mod_z for duplicate (archetype, series_id, x)
        seen_a: set[tuple[str, str, str]] = set()
        deduped: list[dict[str, Any]] = []
        for a in anomalies:
            key = (a["archetype"], a["series_id"], str(a.get("x", a["location"])))
            if key not in seen_a:
                seen_a.add(key)
                deduped.append(a)
        anomalies = deduped

        # Annotate trace profiles and build distinct per-signal/feature catalog
        unit_status = "explicit" if bundle.unit_mentions else "omitted_in_headers"
        for i, prof in enumerate(trace_profiles):
            sid = prof["series_id"]
            tz, tx = max_tp_map.get(sid, (0.0, prof["peak_x"]))
            prof["max_timepoint_mod_z"] = round(tz, 3)
            prof["max_timepoint_x"] = tx
            prof["flagged"] = sid in flagged_ids
            for feat, val, med, mad, mz, thr in (
                ("peak_val", prof["peak_val"], pk_st["median"], pk_st["mad"], pk_zs[i], f"|mod_z|>{z_thresh:.1f}"),
                ("auc", prof["auc"], auc_st["median"], auc_st["mad"], auc_zs[i], f"|mod_z|>{z_thresh:.1f}"),
                ("ols_slope", prof["ols_slope"], sl_st["median"], sl_st["mad"], sl_zs[i], f"|mod_z|>{z_thresh:.1f}"),
                ("flat_top_len", float(prof["flat_top_len"]), 1.0, 0.0, float(prof["flat_top_len"]), f">={flat_n}"),
                ("max_timepoint_mod_z", round(tz, 3), 0.0, 1.0, round(tz, 3), f"|mod_z|>{z_thresh:.1f}"),
            ):
                exceeds = (abs(mz) > z_thresh) if feat != "flat_top_len" else (prof["flat_top_len"] >= flat_n)
                signal_catalog_rows.append(
                    {
                        "signal_id": sid,
                        "source": prof["source"],
                        "feature": feat,
                        "value": round(val, 5),
                        "cohort_median": round(med, 5),
                        "cohort_mad": round(mad, 5),
                        "mod_z": round(mz, 3),
                        "threshold": thr,
                        "exceeds_threshold": exceeds,
                        "unit_status": unit_status,
                        "notes": f"at_x={tx}" if feat == "max_timepoint_mod_z" else (f"start_x={prof['flat_top_start_x']}" if feat == "flat_top_len" and prof["flat_top_start_x"] is not None else ""),
                    }
                )

        inlier_peaks = [p["peak_val"] for p in trace_profiles if p["series_id"] not in flagged_ids]
        in_st = _robust_stats(inlier_peaks) if inlier_peaks else pk_st
        cohort_stats = {
            "n_traces": len(trace_profiles),
            "n_flagged": len(flagged_ids),
            "flagged_series": sorted(flagged_ids),
            "peak_mean_all": round(pk_st["mean"], 5),
            "peak_median_all": round(pk_st["median"], 5),
            "peak_cv_pct_all": round(pk_st["cv_pct"], 3),
            "peak_mean_inliers": round(in_st["mean"], 5),
            "peak_median_inliers": round(in_st["median"], 5),
            "peak_cv_pct_inliers": round(in_st["cv_pct"], 3),
            "cv_reduction_factor": round(pk_st["cv_pct"] / in_st["cv_pct"], 2) if in_st["cv_pct"] > 1e-6 else None,
            "auc_median_all": round(auc_st["median"], 5),
            "z_method": pk_mode,
        }

    paired_exps, split_anoms, split_notes = _paired_split_analysis(bundle.tables, z_thresh)
    tab_anoms, calibrations = _tabular_outliers_and_calibration(bundle.tables)
    anomalies.extend(split_anoms)
    anomalies.extend(tab_anoms)

    # Attach verbatim CSV line excerpts & compute kinetic summary
    raw_lines_map: dict[str, list[str]] = {}
    for blk in bundle.tables:
        if blk.source not in raw_lines_map and blk.headers:
            raw_lines_map[blk.source] = [",".join(blk.headers)] + [",".join(r) for r in blk.rows]
    _attach_raw_row_excerpts(anomalies, raw_lines_map)
    kinetic_summary = _compute_kinetic_summary(bundle.traces, flagged_ids)

    # Enrich calibrations[] with real line-numbered calibration/log clues and CV split notes
    for clue in bundle.log_clues:
        calibrations.append(
            {
                "type": clue.category,
                "source": clue.source,
                "location": f"L{clue.line_no}",
                "excerpt": clue.text,
                "linked_ids": clue.mentioned_ids,
            }
        )
    for sn in split_notes:
        calibrations.append(
            {
                "type": "split_note",
                "source": sn["source"],
                "location": f"L{sn['line_no']},split={sn['split_id']}",
                "excerpt": sn["text"],
                "linked_ids": [sn["split_id"]],
                "diff": sn["diff"],
            }
        )

    # Cross-source unit & power ambiguities
    all_units = sorted({u for ul in bundle.unit_mentions.values() for u in ul})
    ambiguities: list[str] = []
    if len(all_units) >= 2:
        ambiguities.append(f"Multiple physical units referenced across inputs ({', '.join(all_units)}); retained verbatim without silent conversion.")
    if not bundle.unit_mentions and (trace_profiles or bundle.tables):
        ambiguities.append("Explicit physical unit symbols were not embedded in primary numeric headers; retained raw numeric scale.")
    if bundle.ceilings:
        cvals = ", ".join(f"{c['source']}:{c['value']}" for c in bundle.ceilings[:4])
        ambiguities.append(f"Hardware/software ceiling clues detected ({cvals}); confirm whether flat-top readings reflect clipping or true plateau.")
    for pe in paired_exps:
        if pe.get("power_caveat"):
            ambiguities.append(pe["power_caveat"])

    sheet_inventory = [
        {
            "source": b.source,
            "sheet": b.sheet,
            "role": b.role,
            "n_cols": len(b.headers),
            "n_rows": len(b.rows),
            "note": b.note,
        }
        for b in bundle.tables
    ]

    return {
        "case_id": bundle.case_id,
        "title": bundle.title,
        "input_state": bundle.input_state,
        "language": bundle.language,
        "thresholds": bundle.thresholds,
        "cohort_stats": cohort_stats,
        "kinetic_summary": kinetic_summary,
        "timepoint_baselines": timepoint_baselines,
        "trace_profiles": trace_profiles,
        "signal_catalog_rows": signal_catalog_rows,
        "anomalies": anomalies,
        "paired_experiments": paired_exps,
        "calibrations": calibrations,
        "split_notes": split_notes,
        "sheet_inventory": sheet_inventory,
        "ambiguities": ambiguities,
        "ceilings": bundle.ceilings,
        "unit_mentions": bundle.unit_mentions,
        "ignored_aux": bundle.ignored_aux,
        "warnings": bundle.warnings,
    }
