"""Quantitative trajectory profiling, robust MAD/IQR anomaly fingerprinting, paired split stats, and hypothesis ranking."""
from __future__ import annotations

import math
import statistics
import sys
import warnings
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .multiformat_loader import (
    DatasetBundle,
    FOLD_COLUMN_RX,
    SERIES_KEY_RX,
    SourceSeries,
    TabularDataset,
    parse_finite_number,
)

sys.dont_write_bytecode = True

# Exact two-tailed 95% Student-t critical values t_{0.975, df} for df = 1..30
STUDENT_T_95: Dict[int, float] = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571,
    6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228,
    11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145, 15: 2.131,
    16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086,
    25: 2.060, 30: 2.042,
}


def student_t_crit_95(df: int) -> float:
    if df <= 0:
        return 1.96
    if df in STUDENT_T_95:
        return STUDENT_T_95[df]
    if df > 30:
        return 1.96
    nearest = min(STUDENT_T_95.keys(), key=lambda k: abs(k - df))
    return STUDENT_T_95[nearest]


def robust_dispersion(values: Sequence[float]) -> Tuple[float, float, float, float, float]:
    """Return (q1, median, q3, iqr, mad) using stdlib statistics only."""
    ordered = sorted(v for v in values if math.isfinite(v))
    count = len(ordered)
    if count == 0:
        return 0.0, 0.0, 0.0, 0.0, 0.0
    if count == 1:
        v = ordered[0]
        return v, v, v, 0.0, 0.0
    med = statistics.median(ordered)
    half = count // 2
    lower = ordered[:half]
    upper = ordered[half + (count % 2) :]
    q1 = statistics.median(lower) if lower else med
    q3 = statistics.median(upper) if upper else med
    mad = statistics.median(abs(v - med) for v in ordered)
    return q1, med, q3, (q3 - q1), mad


def ols_line_fit(xs: Sequence[float], ys: Sequence[float]) -> Tuple[float, float, float]:
    """Compute ordinary least squares (slope, intercept, r2) with pure Python."""
    n = min(len(xs), len(ys))
    if n < 2:
        return 0.0, (ys[0] if ys else 0.0), 0.0
    mx = sum(xs[:n]) / n
    my = sum(ys[:n]) / n
    sxx = sum((x - mx) ** 2 for x in xs[:n])
    syy = sum((y - my) ** 2 for y in ys[:n])
    if sxx <= 1e-15:
        return 0.0, my, 0.0
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs[:n], ys[:n]))
    slope = sxy / sxx
    intercept = my - slope * mx
    if syy <= 1e-15:
        return slope, intercept, 1.0
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs[:n], ys[:n]))
    r2 = max(0.0, min(1.0, 1.0 - ss_res / syy))
    return slope, intercept, r2


@dataclass
class WaveformProfile:
    series_id: str
    origin: str
    n_points: int
    x_min: float
    x_max: float
    y_start: float
    y_end: float
    y_min: float
    y_peak: float
    x_at_peak: float
    initial_slope: float
    ols_slope: float
    ols_r2: float
    auc: float
    end_to_peak_ratio: float
    terminal_plateau: bool
    ceiling_saturated: bool
    max_flat_run: int
    point_spike_x: Optional[float] = None
    point_spike_y: Optional[float] = None
    point_spike_score: float = 0.0
    archetype: str = "normal"
    group_tags: Dict[str, str] = field(default_factory=dict)


@dataclass
class PopulationSensitivity:
    n_total: int
    n_flagged: int
    metric_name: str
    mean_all: float
    sd_all: float
    cv_pct_all: float
    mean_clean: float
    sd_clean: float
    cv_pct_clean: float
    mean_shift_pct: float
    cv_collapse_ratio: float
    median_peak: float
    q1_peak: float
    q3_peak: float
    mad_peak: float
    median_auc: float
    saturated_count: int
    archetype_counts: Dict[str, int] = field(default_factory=dict)


@dataclass
class AnomalyFinding:
    source: str
    coordinate: str
    entity: str
    metric: str
    observed_value: float
    baseline_median: float
    deviation_score: float
    threshold_rule: str
    archetype: str
    group_context: str = ""


@dataclass
class TableLinearityCheck:
    source: str
    x_column: str
    y_column: str
    n_points: int
    slope: float
    intercept: float
    r2_all: float
    r2_leave_one_out: float
    worst_row_index: Optional[int] = None
    worst_residual: float = 0.0


@dataclass
class PairedComparisonSummary:
    source: str
    n_splits: int
    estimator_a: str
    estimator_b: str
    mean_a: float
    mean_b: float
    mean_diff: float
    sd_diff: float
    median_diff: float
    ci95_low: float
    ci95_high: float
    cohens_dz: float
    paired_t: Optional[float]
    paired_t_p: Optional[float]
    wilcoxon_stat: Optional[float]
    wilcoxon_p: Optional[float]
    non_independence_note: str
    per_split_rows: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class HypothesisCandidate:
    rank: int
    archetype_scope: str
    hypothesis: str
    evidence_tier: str
    supporting_evidence: str
    excluding_evidence: str
    correlation_vs_causation_guard: str
    discriminating_check: str


@dataclass
class AnalysisSnapshot:
    case_id: str
    input_state: str
    z_cutoff: float
    primary_numeric_sources: int
    waveforms: List[WaveformProfile] = field(default_factory=list)
    sensitivity: Optional[PopulationSensitivity] = None
    anomalies: List[AnomalyFinding] = field(default_factory=list)
    linearity_checks: List[TableLinearityCheck] = field(default_factory=list)
    paired_comparisons: List[PairedComparisonSummary] = field(default_factory=list)
    ranked_hypotheses: List[HypothesisCandidate] = field(default_factory=list)
    batch_enrichment: Dict[str, Any] = field(default_factory=dict)


class SignalAnalysisEngine:
    """Runs quantitative trend, sensitivity, outlier fingerprinting, and hypothesis ranking on a DatasetBundle."""

    def __init__(self, default_z_cutoff: float = 3.5) -> None:
        self.default_z_cutoff = default_z_cutoff

    def analyze(self, bundle: DatasetBundle) -> AnalysisSnapshot:
        z_cutoff = float(
            bundle.declared_thresholds.get("outlier_z")
            or bundle.declared_thresholds.get("mod_z")
            or bundle.declared_thresholds.get("z_threshold")
            or self.default_z_cutoff
        )
        snap = AnalysisSnapshot(
            case_id=bundle.case_id,
            input_state=bundle.input_state,
            z_cutoff=z_cutoff,
            primary_numeric_sources=bundle.primary_numeric_sources,
        )
        if bundle.input_state in {"missing_input", "empty_input"}:
            return snap

        ceilings = [float(h["value"]) for h in bundle.ceiling_hints if parse_finite_number(h.get("value")) is not None]

        # 1. Profile every decoded trajectory
        for series in bundle.series_list:
            wf = self._profile_waveform(series, ceilings, z_cutoff)
            if wf is not None:
                snap.waveforms.append(wf)

        # 2. Cross-trajectory outlier fingerprinting & with/without sensitivity
        if snap.waveforms:
            snap.sensitivity = self._evaluate_waveform_population(snap.waveforms, z_cutoff, snap.anomalies)

        # 3. Evaluate tabular datasets (paired multi-split tests, linearity checks, cell-level outliers)
        for tbl in bundle.tables:
            if tbl.role != "primary_numeric_table":
                continue
            self._analyze_paired_splits(tbl, z_cutoff, snap)
            self._analyze_table_linearity_and_cells(tbl, z_cutoff, snap, bundle)

        # 4. Compute batch / group concentration across anomalies
        snap.batch_enrichment = self._summarize_group_enrichment(snap.anomalies)

        # 5. Synthesize evidence-ranked alternative hypotheses
        snap.ranked_hypotheses = self._rank_cause_hypotheses(snap, bundle)
        return snap

    def _profile_waveform(
        self,
        series: SourceSeries,
        ceilings: Sequence[float],
        z_cutoff: float,
    ) -> Optional[WaveformProfile]:
        pts = [(x, y) for x, y in zip(series.xs, series.ys) if math.isfinite(x) and math.isfinite(y)]
        if len(pts) < 2:
            return None
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        n = len(ys)

        y_min = min(ys)
        y_peak = max(ys)
        pk_idx = ys.index(y_peak)
        x_at_peak = xs[pk_idx]
        y_range = y_peak - y_min

        k_init = max(1, min(5, n // 4))
        dx_init = xs[k_init] - xs[0]
        init_slope = ((ys[k_init] - ys[0]) / dx_init) if abs(dx_init) > 1e-12 else 0.0
        ols_slope, _, ols_r2 = ols_line_fit(xs, ys)
        auc = sum(0.5 * (ys[i] + ys[i + 1]) * (xs[i + 1] - xs[i]) for i in range(n - 1))
        end_ratio = (ys[-1] / y_peak) if abs(y_peak) > 1e-12 else 0.0

        # Terminal plateau check: last 3 points span <= 2% of tail magnitude
        tail_span = (max(ys[-3:]) - min(ys[-3:])) if n >= 3 else y_range
        terminal_plateau = n >= 4 and tail_span <= max(1e-6, abs(ys[-1]) * 0.02)

        # Ceiling / ADC flat-top saturation check: >= 3 consecutive points pinned at y_peak (or declared ceiling)
        tol = max(1e-7, abs(y_peak) * 1e-5)
        max_run, cur_run = 0, 0
        for v in ys:
            if abs(v - y_peak) <= tol:
                cur_run += 1
                max_run = max(max_run, cur_run)
            else:
                cur_run = 0
        hits_declared_ceiling = any(abs(y_peak - c) <= max(1e-5, abs(c) * 1e-4) for c in ceilings)
        ceiling_saturated = (max_run >= 3 and y_range > 1e-7) or (max_run >= 2 and hits_declared_ceiling)

        # Within-curve single-point transient spike detector via local neighbor residual
        spike_x: Optional[float] = None
        spike_y: Optional[float] = None
        spike_score = 0.0
        if n >= 5:
            residuals: List[Tuple[int, float]] = []
            for idx in range(1, n - 1):
                local_interp = 0.5 * (ys[idx - 1] + ys[idx + 1])
                residuals.append((idx, ys[idx] - local_interp))
            abs_res = [abs(r) for _, r in residuals]
            _, med_r, _, _, mad_r = robust_dispersion(abs_res)
            scale = mad_r if mad_r > 1e-9 else (statistics.fmean(abs_res) if abs_res else 0.0)
            best_idx, best_z = -1, 0.0
            for idx, rval in residuals:
                z_loc = (0.6745 * abs(rval - med_r) / scale) if scale > 1e-9 else 0.0
                rel_jump = abs(rval) / max(1e-9, abs(0.5 * (ys[idx - 1] + ys[idx + 1])))
                if z_loc > best_z and rel_jump >= 0.18:
                    best_z = z_loc
                    best_idx = idx
            if best_idx >= 0 and best_z >= max(4.0, z_cutoff):
                spike_x = xs[best_idx]
                spike_y = ys[best_idx]
                spike_score = round(best_z, 3)

        return WaveformProfile(
            series_id=series.series_id,
            origin=series.origin,
            n_points=n,
            x_min=round(xs[0], 5),
            x_max=round(xs[-1], 5),
            y_start=round(ys[0], 5),
            y_end=round(ys[-1], 5),
            y_min=round(y_min, 5),
            y_peak=round(y_peak, 5),
            x_at_peak=round(x_at_peak, 5),
            initial_slope=round(init_slope, 5),
            ols_slope=round(ols_slope, 5),
            ols_r2=round(ols_r2, 5),
            auc=round(auc, 5),
            end_to_peak_ratio=round(end_ratio, 5),
            terminal_plateau=terminal_plateau,
            ceiling_saturated=ceiling_saturated,
            max_flat_run=max_run,
            point_spike_x=round(spike_x, 5) if spike_x is not None else None,
            point_spike_y=round(spike_y, 5) if spike_y is not None else None,
            point_spike_score=spike_score,
            group_tags=dict(series.group_tags),
        )

    def _evaluate_waveform_population(
        self,
        waveforms: List[WaveformProfile],
        z_cutoff: float,
        anomalies: List[AnomalyFinding],
    ) -> PopulationSensitivity:
        peaks = [w.y_peak for w in waveforms]
        aucs = [w.auc for w in waveforms]
        q1_p, med_p, q3_p, iqr_p, mad_p = robust_dispersion(peaks)
        q1_a, med_a, q3_a, iqr_a, mad_a = robust_dispersion(aucs)

        flagged_ids: set[str] = set()
        arch_counter: Counter[str] = Counter()

        for wf in waveforms:
            mz_p = (0.6745 * (wf.y_peak - med_p) / mad_p) if mad_p > 1e-12 else 0.0
            mz_a = (0.6745 * (wf.auc - med_a) / mad_a) if mad_a > 1e-12 else 0.0
            peak_hit = (iqr_p > 1e-12 and (wf.y_peak < q1_p - 1.5 * iqr_p or wf.y_peak > q3_p + 1.5 * iqr_p)) or abs(mz_p) > z_cutoff
            auc_hit = (iqr_a > 1e-12 and (wf.auc < q1_a - 1.5 * iqr_a or wf.auc > q3_a + 1.5 * iqr_a)) or abs(mz_a) > z_cutoff
            spike_hit = wf.point_spike_x is not None

            if not (peak_hit or auc_hit or wf.ceiling_saturated or spike_hit):
                continue

            peak_ratio = (wf.y_peak / med_p) if abs(med_p) > 1e-12 else 1.0
            auc_ratio = (wf.auc / med_a) if abs(med_a) > 1e-12 else 1.0

            if wf.ceiling_saturated:
                arch = "ceiling_saturation_clipping"
                metric_tag = "y_peak_flatline"
                obs_v, base_v, score_v = wf.y_peak, med_p, mz_p
                thr_desc = f"flat_run={wf.max_flat_run}>=3 at y_peak={wf.y_peak}"
            elif spike_hit and abs(auc_ratio - 1.0) <= 0.12:
                arch = "narrow_localized_spike"
                metric_tag = f"point_at_x={wf.point_spike_x}"
                obs_v = wf.point_spike_y if wf.point_spike_y is not None else wf.y_peak
                base_v, score_v = med_p, max(wf.point_spike_score, abs(mz_p))
                thr_desc = f"local_neighbor_z={wf.point_spike_score}>={z_cutoff} & AUC_ratio={auc_ratio:.3f}"
            elif peak_hit and auc_hit and peak_ratio >= 1.25 and auc_ratio >= 1.25 and abs(peak_ratio - auc_ratio) / max(peak_ratio, 1e-6) <= 0.25:
                arch = "global_scaling_shift"
                metric_tag = "y_peak_and_auc"
                obs_v, base_v, score_v = wf.y_peak, med_p, mz_p
                thr_desc = f"peak_x{peak_ratio:.2f} & auc_x{auc_ratio:.2f}; |mod_z|>{z_cutoff}"
            elif peak_hit and peak_ratio < 0.75:
                arch = "low_amplitude_dropout"
                metric_tag = "y_peak"
                obs_v, base_v, score_v = wf.y_peak, med_p, mz_p
                thr_desc = f"IQR=[{q1_p - 1.5*iqr_p:.3f}, {q3_p + 1.5*iqr_p:.3f}] or |mod_z|>{z_cutoff}"
            elif peak_hit:
                arch = "narrow_localized_spike" if abs(auc_ratio - 1.0) < 0.12 else "peak_magnitude_outlier"
                metric_tag = "y_peak"
                obs_v, base_v, score_v = wf.y_peak, med_p, mz_p
                thr_desc = f"IQR=[{q1_p - 1.5*iqr_p:.3f}, {q3_p + 1.5*iqr_p:.3f}] or |mod_z|>{z_cutoff}"
            else:
                arch = "integrated_auc_drift"
                metric_tag = "auc"
                obs_v, base_v, score_v = wf.auc, med_a, mz_a
                thr_desc = f"IQR_auc=[{q1_a - 1.5*iqr_a:.3f}, {q3_a + 1.5*iqr_a:.3f}] or |mod_z|>{z_cutoff}"

            wf.archetype = arch
            flagged_ids.add(wf.series_id)
            arch_counter[arch] += 1
            coord = f"series={wf.series_id}" + (f",x={wf.point_spike_x}" if (arch == "narrow_localized_spike" and wf.point_spike_x is not None) else "")
            grp = ", ".join(f"{k}={v}" for k, v in wf.group_tags.items())
            anomalies.append(
                AnomalyFinding(
                    source=wf.origin,
                    coordinate=coord,
                    entity=wf.series_id,
                    metric=metric_tag,
                    observed_value=round(obs_v, 5),
                    baseline_median=round(base_v, 5),
                    deviation_score=round(score_v, 3),
                    threshold_rule=thr_desc,
                    archetype=arch,
                    group_context=grp,
                )
            )

        clean_peaks = [w.y_peak for w in waveforms if w.series_id not in flagged_ids] or peaks
        mean_all = statistics.fmean(peaks)
        sd_all = statistics.stdev(peaks) if len(peaks) >= 2 else 0.0
        cv_all = (100.0 * sd_all / abs(mean_all)) if abs(mean_all) > 1e-12 else 0.0

        mean_clean = statistics.fmean(clean_peaks)
        sd_clean = statistics.stdev(clean_peaks) if len(clean_peaks) >= 2 else 0.0
        cv_clean = (100.0 * sd_clean / abs(mean_clean)) if abs(mean_clean) > 1e-12 else 0.0

        mean_shift = (100.0 * abs(mean_all - mean_clean) / abs(mean_clean)) if abs(mean_clean) > 1e-12 else 0.0
        cv_collapse = (cv_all / cv_clean) if cv_clean > 1e-9 else (1.0 if cv_all <= 1e-9 else round(cv_all, 2))

        return PopulationSensitivity(
            n_total=len(waveforms),
            n_flagged=len(flagged_ids),
            metric_name="y_peak",
            mean_all=round(mean_all, 5),
            sd_all=round(sd_all, 5),
            cv_pct_all=round(cv_all, 3),
            mean_clean=round(mean_clean, 5),
            sd_clean=round(sd_clean, 5),
            cv_pct_clean=round(cv_clean, 3),
            mean_shift_pct=round(mean_shift, 3),
            cv_collapse_ratio=round(cv_collapse, 3),
            median_peak=round(med_p, 5),
            q1_peak=round(q1_p, 5),
            q3_peak=round(q3_p, 5),
            mad_peak=round(mad_p, 5),
            median_auc=round(med_a, 5),
            saturated_count=sum(1 for w in waveforms if w.ceiling_saturated),
            archetype_counts=dict(arch_counter),
        )

    def _analyze_paired_splits(
        self,
        tbl: TabularDataset,
        z_cutoff: float,
        snap: AnalysisSnapshot,
    ) -> None:
        fold_ci = next((i for i, h in enumerate(tbl.headers) if FOLD_COLUMN_RX.match(h.strip())), None)
        if fold_ci is None:
            return
        num_cols = [
            i
            for i, h in enumerate(tbl.headers)
            if i != fold_ci and h in tbl.numeric_columns
        ]
        if len(num_cols) < 2:
            return
        col_a, col_b = num_cols[0], num_cols[1]
        split_ids, va, vb = [], [], []
        for r_i, row in enumerate(tbl.rows, start=2):
            if max(fold_ci, col_a, col_b) >= len(row):
                continue
            fa, fb = parse_finite_number(row[col_a]), parse_finite_number(row[col_b])
            if fa is not None and fb is not None:
                split_ids.append(str(row[fold_ci]).strip() or f"row_{r_i}")
                va.append(fa)
                vb.append(fb)
        if len(split_ids) < 3:
            return

        diffs = [b - a for a, b in zip(va, vb)]
        n = len(diffs)
        mean_d = statistics.fmean(diffs)
        sd_d = statistics.stdev(diffs) if n >= 2 else 0.0
        med_d = statistics.median(diffs)
        se_d = (sd_d / math.sqrt(n)) if n >= 2 else 0.0
        t_crit = student_t_crit_95(n - 1)
        ci_lo = mean_d - t_crit * se_d
        ci_hi = mean_d + t_crit * se_d
        dz = (mean_d / sd_d) if sd_d > 1e-12 else 0.0

        t_stat: Optional[float] = round(mean_d / se_d, 5) if se_d > 1e-12 else None
        t_p: Optional[float] = None
        w_stat: Optional[float] = None
        w_p: Optional[float] = None

        sp_stats: Any = None
        try:
            from scipy import stats as _sp_stats  # type: ignore

            sp_stats = _sp_stats
        except ImportError:
            sp_stats = None

        if sp_stats is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    tr = sp_stats.ttest_rel(vb, va)
                    if math.isfinite(float(tr.statistic)):
                        t_stat = round(float(tr.statistic), 5)
                    if math.isfinite(float(tr.pvalue)):
                        t_p = round(float(tr.pvalue), 6)
                except Exception:
                    pass
                try:
                    if any(abs(d) > 1e-12 for d in diffs):
                        wr = sp_stats.wilcoxon(vb, va)
                        if math.isfinite(float(wr.statistic)):
                            w_stat = round(float(wr.statistic), 5)
                        if math.isfinite(float(wr.pvalue)):
                            w_p = round(float(wr.pvalue), 6)
                except Exception:
                    pass

        loc = f"{tbl.origin}::{tbl.sheet_name}" if tbl.sheet_name != "main" else tbl.origin
        q1, med, q3, iqr, mad = robust_dispersion(diffs)
        split_rows: List[Dict[str, Any]] = []
        for sid, a, b, d in zip(split_ids, va, vb, diffs):
            mz = (0.6745 * (d - med) / mad) if mad > 1e-12 else 0.0
            out_flag = (iqr > 1e-12 and (d < q1 - 1.5 * iqr or d > q3 + 1.5 * iqr)) or abs(mz) > min(3.0, z_cutoff)
            split_rows.append(
                {
                    "split_id": sid,
                    tbl.headers[col_a]: round(a, 5),
                    tbl.headers[col_b]: round(b, 5),
                    "delta_b_minus_a": round(d, 5),
                    "mod_z": round(mz, 3),
                    "outlier": out_flag,
                }
            )
            if out_flag:
                snap.anomalies.append(
                    AnomalyFinding(
                        source=loc,
                        coordinate=f"split={sid}",
                        entity=f"{tbl.headers[col_b]}-{tbl.headers[col_a]}",
                        metric="paired_split_delta",
                        observed_value=round(d, 5),
                        baseline_median=round(med, 5),
                        deviation_score=round(mz, 3),
                        threshold_rule=f"IQR=[{q1 - 1.5*iqr:.4f}, {q3 + 1.5*iqr:.4f}] or |mod_z|>3.0",
                        archetype="paired_split_divergence",
                    )
                )

        snap.paired_comparisons.append(
            PairedComparisonSummary(
                source=loc,
                n_splits=n,
                estimator_a=tbl.headers[col_a],
                estimator_b=tbl.headers[col_b],
                mean_a=round(statistics.fmean(va), 5),
                mean_b=round(statistics.fmean(vb), 5),
                mean_diff=round(mean_d, 5),
                sd_diff=round(sd_d, 5),
                median_diff=round(med_d, 5),
                ci95_low=round(ci_lo, 5),
                ci95_high=round(ci_hi, 5),
                cohens_dz=round(dz, 4),
                paired_t=t_stat,
                paired_t_p=t_p,
                wilcoxon_stat=w_stat,
                wilcoxon_p=w_p,
                non_independence_note=(
                    f"{n} CV/resampling splits share overlapping training partitions; treat paired intervals as descriptive "
                    "resampling variability rather than independent biological replicates (avoid pseudo-replication)."
                ),
                per_split_rows=split_rows,
            )
        )

    def _analyze_table_linearity_and_cells(
        self,
        tbl: TabularDataset,
        z_cutoff: float,
        snap: AnalysisSnapshot,
        bundle: DatasetBundle,
    ) -> None:
        if any(FOLD_COLUMN_RX.match(h.strip()) for h in tbl.headers):
            return
        # Skip cell-level outlier scan if this table already spawned multi-curve waveforms
        loc = f"{tbl.origin}::{tbl.sheet_name}" if tbl.sheet_name != "main" else tbl.origin
        matching_profile = next(
            (p for p in bundle.sheet_profiles if p.origin == tbl.origin and p.sheet_name == tbl.sheet_name),
            None,
        )
        if matching_profile and matching_profile.traces_spawned > 0:
            return

        num_indices = [i for i, h in enumerate(tbl.headers) if h in tbl.numeric_columns]
        grp_indices = [i for i, h in enumerate(tbl.headers) if SERIES_KEY_RX.match(h.strip()) and i not in num_indices]

        # Optional 2-column linearity & leave-one-out check (e.g., calibration curve or dissolution profile)
        if len(num_indices) >= 2:
            xi, yi = num_indices[0], num_indices[1]
            pts: List[Tuple[int, float, float]] = []
            for r_i, row in enumerate(tbl.rows, start=2):
                if max(xi, yi) < len(row):
                    fx, fy = parse_finite_number(row[xi]), parse_finite_number(row[yi])
                    if fx is not None and fy is not None:
                        pts.append((r_i, fx, fy))
            if 4 <= len(pts) <= 100:
                xs = [p[1] for p in pts]
                ys = [p[2] for p in pts]
                slope, intercept, r2_all = ols_line_fit(xs, ys)
                resids = [(p[0], abs(p[2] - (slope * p[1] + intercept))) for p in pts]
                worst_row, worst_res = max(resids, key=lambda t: t[1])
                loo_pts = [p for p in pts if p[0] != worst_row]
                _, _, r2_loo = ols_line_fit([p[1] for p in loo_pts], [p[2] for p in loo_pts])
                if r2_loo >= 0.90 or r2_all >= 0.85:
                    snap.linearity_checks.append(
                        TableLinearityCheck(
                            source=loc,
                            x_column=tbl.headers[xi],
                            y_column=tbl.headers[yi],
                            n_points=len(pts),
                            slope=round(slope, 6),
                            intercept=round(intercept, 6),
                            r2_all=round(r2_all, 6),
                            r2_leave_one_out=round(r2_loo, 6),
                            worst_row_index=worst_row,
                            worst_residual=round(worst_res, 5),
                        )
                    )

        # Robust column-level outlier scan
        cell_hits = 0
        for ci in num_indices[:20]:
            col_pts: List[Tuple[int, float, str]] = []
            for r_i, row in enumerate(tbl.rows, start=2):
                if ci < len(row):
                    fv = parse_finite_number(row[ci])
                    if fv is not None:
                        gctx = ", ".join(
                            f"{tbl.headers[gi]}={str(row[gi]).strip()}"
                            for gi in grp_indices
                            if gi < len(row) and row[gi] is not None and str(row[gi]).strip()
                        )
                        col_pts.append((r_i, fv, gctx))
            if len(col_pts) < 5:
                continue
            vals = [v for _, v, _ in col_pts]
            q1, med, q3, iqr, mad = robust_dispersion(vals)
            for r_i, v, gctx in col_pts:
                mz = (0.6745 * (v - med) / mad) if mad > 1e-12 else 0.0
                hit = (iqr > 1e-12 and (v < q1 - 1.5 * iqr or v > q3 + 1.5 * iqr) and abs(mz) >= 2.5) or abs(mz) > z_cutoff
                if hit:
                    cell_hits += 1
                    snap.anomalies.append(
                        AnomalyFinding(
                            source=loc,
                            coordinate=f"row={r_i},col={tbl.headers[ci]}",
                            entity=f"{tbl.sheet_name}:r{r_i}",
                            metric=tbl.headers[ci],
                            observed_value=round(v, 5),
                            baseline_median=round(med, 5),
                            deviation_score=round(mz, 3),
                            threshold_rule=f"IQR=[{q1 - 1.5*iqr:.4f}, {q3 + 1.5*iqr:.4f}] & |mod_z|>{z_cutoff}",
                            archetype="tabular_cell_outlier",
                            group_context=gctx,
                        )
                    )
        if matching_profile is not None:
            matching_profile.flagged_cells = cell_hits

    @staticmethod
    def _summarize_group_enrichment(anomalies: Sequence[AnomalyFinding]) -> Dict[str, Any]:
        counts: Counter[str] = Counter()
        for anom in anomalies:
            if anom.group_context:
                for token in anom.group_context.split(","):
                    tok = token.strip()
                    if tok:
                        counts[tok] += 1
        top = counts.most_common(5)
        return {
            "total_localized_anomalies": len(anomalies),
            "grouped_anomalies": sum(1 for a in anomalies if a.group_context),
            "top_group_clusters": [{"group": k, "count": v} for k, v in top],
        }

    @staticmethod
    def _rank_cause_hypotheses(snap: AnalysisSnapshot, bundle: DatasetBundle) -> List[HypothesisCandidate]:
        arch_groups: Counter[str] = Counter(a.archetype for a in snap.anomalies)
        hyps: List[HypothesisCandidate] = []
        rank = 1

        if arch_groups.get("ceiling_saturation_clipping", 0) > 0:
            ents = [a.entity for a in snap.anomalies if a.archetype == "ceiling_saturation_clipping"][:4]
            hyps.append(
                HypothesisCandidate(
                    rank=rank,
                    archetype_scope="ceiling_saturation_clipping",
                    hypothesis="Instrument ADC/load-cell/voltage ceiling clipping rather than genuine physical plateau.",
                    evidence_tier="strong_instrumental_signature",
                    supporting_evidence=f"Consecutive flat-top readings pinned at peak on {', '.join(ents)} matching saturation signature.",
                    excluding_evidence="Non-flagged peer runs show smooth variation without flat-top clamping.",
                    correlation_vs_causation_guard="Flat-top signature strongly implicates hardware/range clamping but requires raw range-setting log confirmation before excluding true material yield.",
                    discriminating_check="Verify instrument full-scale limit / voltage cutoff log and re-run at higher range or diluted concentration if physically feasible.",
                )
            )
            rank += 1

        if arch_groups.get("global_scaling_shift", 0) > 0:
            ents = [a.entity for a in snap.anomalies if a.archetype == "global_scaling_shift"][:4]
            hyps.append(
                HypothesisCandidate(
                    rank=rank,
                    archetype_scope="global_scaling_shift",
                    hypothesis="Multiplicative calibration factor, active-mass/cross-section mis-entry, or unit-scale mismatch.",
                    evidence_tier="strong_proportional_signature",
                    supporting_evidence=f"Both peak and integrated AUC scale proportionally on {', '.join(ents)} while preserving trajectory shape.",
                    excluding_evidence="Localized single-point sensor noise would not elevate AUC proportionally across the entire sweep.",
                    correlation_vs_causation_guard="Proportional scaling is consistent with metadata/gain error but does not rule out a genuinely oversized specimen without weighing/dimensional log verification.",
                    discriminating_check="Audit sample mass/geometry entry, gain multiplier, and unit conversion factor in raw instrument export.",
                )
            )
            rank += 1

        if arch_groups.get("narrow_localized_spike", 0) > 0:
            ents = [a.entity for a in snap.anomalies if a.archetype == "narrow_localized_spike"][:4]
            hyps.append(
                HypothesisCandidate(
                    rank=rank,
                    archetype_scope="narrow_localized_spike",
                    hypothesis="Transient contact glitch, electromagnetic interference, bubble/debris artifact, or single-row transcription typo.",
                    evidence_tier="moderate_localized_signature",
                    supporting_evidence=f"Sharp isolated jump on {', '.join(ents)} with minimal impact on integrated AUC or neighboring points.",
                    excluding_evidence="Sustained batch drift or systematic gain shift would elevate adjacent points and AUC.",
                    correlation_vs_causation_guard="Temporal isolation favors transient artifact over permanent degradation, yet physical micro-slip/event must still be audited in raw time-stamped logs.",
                    discriminating_check="Inspect raw high-frequency trace/timestamp around flagged x/row coordinate and check adjacent channel logs for simultaneous EMI spikes.",
                )
            )
            rank += 1

        if arch_groups.get("paired_split_divergence", 0) > 0 or snap.paired_comparisons:
            hyps.append(
                HypothesisCandidate(
                    rank=rank,
                    archetype_scope="paired_split_divergence",
                    hypothesis="Resampling partition composition / class-stratum shift across overlapping cross-validation splits.",
                    evidence_tier="moderate_computational_signature",
                    supporting_evidence=f"Paired estimator difference exhibits split-level spread across {len(snap.paired_comparisons)} paired table(s).",
                    excluding_evidence="Identical random seed and preprocessing across folds would rule out pipeline drift.",
                    correlation_vs_causation_guard="Paired split differences over overlapping training folds are correlated and cannot be treated as independent statistical proof of universal estimator superiority.",
                    discriminating_check="Audit per-fold class balance, seed logs, and run repeated nested/stratified resampling with disjoint test sets.",
                )
            )
            rank += 1

        if not hyps or arch_groups.get("tabular_cell_outlier", 0) > 0 or arch_groups.get("low_amplitude_dropout", 0) > 0:
            hyps.append(
                HypothesisCandidate(
                    rank=rank,
                    archetype_scope="general_batch_or_sample_variance",
                    hypothesis="Batch/lot heterogeneity, sample preparation variance, or unrecorded unit/protocol drift.",
                    evidence_tier="provisional_requires_log_audit",
                    supporting_evidence=(
                        f"Detected {len(snap.anomalies)} localized deviation(s) and {len(bundle.ambiguities)} retained metadata/unit ambiguity item(s)."
                    ),
                    excluding_evidence="Insufficient replicate or control-group metadata to isolate biological/material vs instrumental origin.",
                    correlation_vs_causation_guard="Observed association with a batch or sheet index is observational only; correlation does not establish single-cause proof.",
                    discriminating_check="Cross-check batch preparation sheets, calibration standards, and independent replicate runs before assigning root cause.",
                )
            )
        return hyps


def snapshot_to_dict(snap: AnalysisSnapshot) -> Dict[str, Any]:
    return asdict(snap)
