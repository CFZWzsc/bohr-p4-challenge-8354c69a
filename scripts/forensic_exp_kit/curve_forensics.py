"""Trajectory profiling, 6-archetype anomaly fingerprinting, with/without-outlier CV sensitivity, OLS/LOO linearity, and ranked hypothesis engine."""
from __future__ import annotations

import math
import statistics
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Sequence

from .format_ingestor import (
    CorpusSnapshot,
    CorpusState,
    GridRecord,
    RE_ENTITY_COL,
    RE_FOLD_COL,
    RE_GROUP_COL,
    RE_ID_OR_AXIS_SKIP,
    SheetKind,
    SignalTrace,
    parse_float,
)

MAD_CONSISTENCY = 0.6744897501960817


def quantile_linear(sorted_vals: Sequence[float], p: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = p * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def dispersion_stats(vals: Sequence[float]) -> tuple[float, float, float, float, float]:
    """Return (q1, median, q3, iqr, mad) on finite numeric values."""
    clean = sorted(float(v) for v in vals if math.isfinite(float(v)))
    if not clean:
        return 0.0, 0.0, 0.0, 0.0, 0.0
    med = statistics.median(clean)
    q1 = quantile_linear(clean, 0.25)
    q3 = quantile_linear(clean, 0.75)
    mad = statistics.median([abs(v - med) for v in clean])
    return q1, med, q3, (q3 - q1), mad


def fit_ols_line(xs: Sequence[float], ys: Sequence[float]) -> tuple[float, float, float]:
    n = min(len(xs), len(ys))
    if n < 2:
        return 0.0, (float(ys[0]) if ys else 0.0), 0.0
    mx = statistics.fmean(xs[:n])
    my = statistics.fmean(ys[:n])
    sxx = sum((x - mx) ** 2 for x in xs[:n])
    syy = sum((y - my) ** 2 for y in ys[:n])
    if sxx <= 1.0e-15:
        return 0.0, my, 0.0
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs[:n], ys[:n]))
    slope = sxy / sxx
    intercept = my - slope * mx
    if syy <= 1.0e-15:
        return slope, intercept, 1.0
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs[:n], ys[:n]))
    r2 = max(0.0, min(1.0, 1.0 - ss_res / syy))
    return slope, intercept, r2


def pct_delta(obs: float, ref: float) -> float:
    if abs(ref) <= 1.0e-12:
        return 0.0
    return round(100.0 * (obs - ref) / abs(ref), 2)


@dataclass(slots=True)
class TrajectoryDescriptor:
    trace_id: str
    source_file: str
    locator: str
    batch: str
    channel: str
    n_points: int
    x_min: float
    x_max: float
    y_start: float
    y_end: float
    y_min: float
    y_peak: float
    peak_x: float
    first_step_slope: float
    ols_initial_slope: float
    ols_slope: float
    ols_r2: float
    inflection_x: float
    terminal_plateau: bool
    end_to_peak_ratio: float
    auc: float
    max_flat_run: int
    hits_declared_ceiling: bool
    ceiling_saturated: bool
    spike_x: float | None
    spike_y: float | None
    spike_z: float
    dominant_direction: str
    archetype: str = "normal"
    tags: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class CohortSensitivity:
    n_total: int
    n_clean: int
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
    median_first_step_slope: float
    median_ols_initial_slope: float
    median_inflection_x: float
    plateau_count: int
    saturated_count: int
    clean_baseline: dict[str, Any] = field(default_factory=dict)
    archetype_counts: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class ArchetypeFinding:
    anomaly_id: str
    source_file: str
    locator: str
    entity_id: str
    batch: str
    channel: str
    metric: str
    observed_value: float
    baseline_median: float
    reference_mad: float
    modified_z: float | None
    iqr_bounds: tuple[float, float]
    deviation_pct: float
    threshold_rule: str
    archetype: str
    severity: str


@dataclass(slots=True)
class LinearityDiagnostic:
    source: str
    x_column: str
    y_column: str
    n_points: int
    slope: float
    intercept: float
    r2_all: float
    r2_loo: float
    worst_row: int | None
    worst_residual: float


@dataclass(slots=True)
class HypothesisEntry:
    rank: int
    archetype_scope: str
    hypothesis: str
    evidence_tier: str
    supporting_evidence: str
    excluding_evidence: str
    correlation_vs_causation_guard: str
    discriminating_check: str


@dataclass(slots=True)
class ForensicsReport:
    case_id: str
    z_cutoff: float
    descriptors: list[TrajectoryDescriptor] = field(default_factory=list)
    sensitivity: CohortSensitivity | None = None
    anomalies: list[ArchetypeFinding] = field(default_factory=list)
    linearity_checks: list[LinearityDiagnostic] = field(default_factory=list)
    batch_enrichment: dict[str, Any] = field(default_factory=dict)
    ranked_hypotheses: list[HypothesisEntry] = field(default_factory=list)
    trend_overview: dict[str, Any] = field(default_factory=dict)


class ForensicsEngine:
    """Computes trajectory descriptors, 6-archetype anomalies, CV sensitivity, calibration LOO R^2, and ranked causes."""

    def __init__(self, default_z: float = 3.5, iqr_k: float = 1.5) -> None:
        self.default_z = default_z
        self.iqr_k = iqr_k

    def run(self, corpus: CorpusSnapshot) -> ForensicsReport:
        z_cut = float(
            corpus.declared_thresholds.get("outlier_z")
            or corpus.declared_thresholds.get("mod_z")
            or corpus.declared_thresholds.get("z_threshold")
            or self.default_z
        )
        rep = ForensicsReport(case_id=corpus.case_id, z_cutoff=z_cut)
        if corpus.state != CorpusState.READY:
            return rep

        ceilings = [c.value for c in corpus.ceiling_clues]
        for tr in corpus.traces:
            desc = self._describe_trace(tr, ceilings, z_cut)
            if desc is not None:
                rep.descriptors.append(desc)

        if rep.descriptors:
            rep.sensitivity = self._evaluate_population(rep.descriptors, ceilings, z_cut, rep.anomalies)

        for grid in corpus.grids:
            if grid.kind != SheetKind.PRIMARY_NUMERIC:
                continue
            self._evaluate_grid_linearity_and_outliers(grid, z_cut, rep)

        self._evaluate_paired_split_outliers(corpus, z_cut, rep)
        rep.anomalies = self._consolidate_and_rank_anomalies(rep.anomalies)
        rep.batch_enrichment = self._cluster_enrichment(rep.anomalies)
        rep.ranked_hypotheses = self._build_ranked_hypotheses(rep, corpus)
        rep.trend_overview = self._compose_trend_overview(rep, corpus)
        return rep

    def _describe_trace(
        self, tr: SignalTrace, ceilings: Sequence[float], z_cut: float
    ) -> TrajectoryDescriptor | None:
        pts = [(x, y) for x, y in zip(tr.xs, tr.ys) if math.isfinite(x) and math.isfinite(y)]
        if len(pts) < 2:
            return None
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        n = len(ys)

        y_start, y_end = ys[0], ys[-1]
        y_min, y_peak = min(ys), max(ys)
        pk_i = ys.index(y_peak)
        peak_x = xs[pk_i]
        y_span = y_peak - y_min

        # First-interval secant slope & initial-window OLS slope
        dx0 = xs[1] - xs[0]
        first_slope = (ys[1] - ys[0]) / dx0 if abs(dx0) > 1.0e-12 else 0.0
        k_init = max(3, min(n, max(3, (n // 5) + 1)))
        ols_init, _, _ = fit_ols_line(xs[:k_init], ys[:k_init])
        if k_init < 3 or abs(xs[k_init - 1] - xs[0]) <= 1.0e-12:
            ols_init = first_slope
        ols_slope, _, ols_r2 = fit_ols_line(xs, ys)

        # Inflection point (max discrete second difference)
        infl_x = xs[n // 2]
        if n >= 3:
            best_c = -1.0
            for i in range(1, n - 1):
                curv = abs(ys[i + 1] - 2.0 * ys[i] + ys[i - 1])
                if curv > best_c:
                    best_c = curv
                    infl_x = xs[i]

        # Terminal plateau check (last >=3 points span <= 3% of total amplitude or 2% of tail magnitude)
        tail_n = max(3, n // 4)
        tail = ys[-tail_n:]
        tail_span = max(tail) - min(tail)
        term_plateau = (n >= 4) and (y_span > 1.0e-9) and (tail_span <= max(0.03 * y_span, 0.015 * abs(y_end)))

        # Trapezoidal AUC
        auc = sum(0.5 * (ys[i] + ys[i + 1]) * (xs[i + 1] - xs[i]) for i in range(n - 1))
        end_ratio = (y_end / y_peak) if abs(y_peak) > 1.0e-12 else 0.0

        # Consecutive flat-top saturation detector (works at start, middle, OR tail!)
        tol_peak = max(1.0e-6, abs(y_peak) * 1.0e-4)
        max_run, cur_run = 0, 0
        for v in ys:
            if abs(v - y_peak) <= tol_peak:
                cur_run += 1
                if cur_run > max_run:
                    max_run = cur_run
            else:
                cur_run = 0
        hits_ceil = any(abs(y_peak - c) <= max(1.0e-4, abs(c) * 5.0e-4) for c in ceilings)
        saturated = (max_run >= 3 and y_span > 1.0e-7) or (max_run >= 2 and hits_ceil)

        # Within-curve single-point transient spike detector
        sp_x: float | None = None
        sp_y: float | None = None
        sp_z = 0.0
        if n >= 5:
            local_res: list[tuple[int, float, float]] = []
            for i in range(1, n - 1):
                interp = 0.5 * (ys[i - 1] + ys[i + 1])
                local_res.append((i, ys[i] - interp, interp))
            abs_r = [abs(r) for _, r, _ in local_res]
            _, med_r, _, _, mad_r = dispersion_stats(abs_r)
            scale = mad_r if mad_r > 1.0e-9 else (statistics.fmean(abs_r) if abs_r else 0.0)
            best_i, best_z = -1, 0.0
            for idx, rval, interp in local_res:
                z_loc = (MAD_CONSISTENCY * abs(rval - med_r) / scale) if scale > 1.0e-9 else 0.0
                rel_jump = abs(rval) / max(1.0e-9, abs(interp))
                if z_loc > best_z and rel_jump >= 0.18:
                    best_z = z_loc
                    best_i = idx
            if best_i >= 0 and best_z >= max(4.0, z_cut):
                sp_x = round(xs[best_i], 5)
                sp_y = round(ys[best_i], 5)
                sp_z = round(best_z, 3)

        # Dominant direction
        net = y_end - y_start
        if y_span <= 1.0e-9:
            direction = "flat_constant"
        elif abs(net) <= 0.05 * y_span:
            direction = "non_monotonic_peaked" if pk_i not in (0, n - 1) else "flat_stable"
        elif net > 0.0:
            direction = "increasing"
        else:
            direction = "decreasing"

        return TrajectoryDescriptor(
            trace_id=tr.trace_id,
            source_file=tr.source_file,
            locator=tr.locator,
            batch=tr.batch,
            channel=tr.channel,
            n_points=n,
            x_min=round(xs[0], 5),
            x_max=round(xs[-1], 5),
            y_start=round(y_start, 5),
            y_end=round(y_end, 5),
            y_min=round(y_min, 5),
            y_peak=round(y_peak, 5),
            peak_x=round(peak_x, 5),
            first_step_slope=round(first_slope, 6),
            ols_initial_slope=round(ols_init, 6),
            ols_slope=round(ols_slope, 6),
            ols_r2=round(ols_r2, 5),
            inflection_x=round(infl_x, 5),
            terminal_plateau=term_plateau,
            end_to_peak_ratio=round(end_ratio, 4),
            auc=round(auc, 5),
            max_flat_run=max_run,
            hits_declared_ceiling=hits_ceil,
            ceiling_saturated=saturated,
            spike_x=sp_x,
            spike_y=sp_y,
            spike_z=sp_z,
            dominant_direction=direction,
            tags=dict(tr.tags),
        )

    def _is_robust_outlier(
        self, val: float, q1: float, med: float, q3: float, iqr: float, mad: float, z_cut: float, vals: Sequence[float]
    ) -> tuple[bool, float | None, str]:
        lo, hi = q1 - self.iqr_k * iqr, q3 + self.iqr_k * iqr
        mz = (MAD_CONSISTENCY * (val - med) / mad) if mad > 1.0e-12 else None
        hit_mad = mz is not None and abs(mz) > z_cut
        hit_iqr = (iqr > 1.0e-12) and (val < lo or val > hi)

        if hit_mad and hit_iqr and mz is not None:
            return True, mz, f"|M|={abs(mz):.2f}>{z_cut} & IQR[{lo:.4g},{hi:.4g}]"
        if hit_mad and mz is not None:
            return True, mz, f"|M|={abs(mz):.2f}>{z_cut}"
        if hit_iqr:
            tag = f"Tukey_{self.iqr_k}xIQR[{lo:.4g},{hi:.4g}]" + (" (MAD=0 fallback)" if mad <= 1.0e-12 else "")
            return True, mz, tag

        # Degenerate zero-MAD & zero-IQR fallback (e.g., >=75% quantized identical repeats + 1-2 shifted values)
        if mad <= 1.0e-12 and iqr <= 1.0e-12 and len(vals) >= 4:
            eq_med = sum(1 for v in vals if abs(v - med) <= max(1.0e-9, abs(med) * 1.0e-6))
            if eq_med >= int(0.75 * len(vals)) and abs(val - med) > max(1.0e-6, 0.15 * abs(med)):
                return True, None, f"zero_MAD_zero_IQR_deviation_from_constant_med={med:.4g}"
        return False, mz, ""

    def _evaluate_population(
        self,
        descriptors: list[TrajectoryDescriptor],
        ceilings: Sequence[float],
        z_cut: float,
        out_anomalies: list[ArchetypeFinding],
    ) -> CohortSensitivity:
        peaks = [d.y_peak for d in descriptors]
        aucs = [d.auc for d in descriptors]
        q1_p, med_p, q3_p, iqr_p, mad_p = dispersion_stats(peaks)
        q1_a, med_a, q3_a, iqr_a, mad_a = dispersion_stats(aucs)

        lo_p, hi_p = q1_p - self.iqr_k * iqr_p, q3_p + self.iqr_k * iqr_p
        lo_a, hi_a = q1_a - self.iqr_k * iqr_a, q3_a + self.iqr_k * iqr_a

        flagged_ids: set[str] = set()
        arch_counts: Counter[str] = Counter()

        for d in descriptors:
            # Also catch all-constant flatline traces pinned high above cohort (e.g. [12.5]*14 in bending_197)
            if (not d.ceiling_saturated) and d.dominant_direction == "flat_constant" and d.max_flat_run >= 3:
                if d.hits_declared_ceiling or (d.y_peak > hi_p and iqr_p > 1.0e-12) or (mad_p > 1.0e-12 and abs(MAD_CONSISTENCY * (d.y_peak - med_p) / mad_p) > z_cut):
                    d.ceiling_saturated = True

            if len(descriptors) >= 4:
                hit_p, mz_p, rule_p = self._is_robust_outlier(d.y_peak, q1_p, med_p, q3_p, iqr_p, mad_p, z_cut, peaks)
                hit_a, mz_a, rule_a = self._is_robust_outlier(d.auc, q1_a, med_a, q3_a, iqr_a, mad_a, z_cut, aucs)
            else:
                hit_p, mz_p, rule_p = False, None, ""
                hit_a, mz_a, rule_a = False, None, ""
            hit_spike = d.spike_x is not None

            if not (d.ceiling_saturated or hit_p or hit_a or hit_spike):
                continue

            peak_ratio = (d.y_peak / med_p) if abs(med_p) > 1.0e-12 else 1.0
            auc_ratio = (d.auc / med_a) if abs(med_a) > 1.0e-12 else 1.0

            if d.ceiling_saturated:
                arch = "ceiling_saturation_clipping"
                metric = "y_peak_flatline"
                obs, ref_c, ref_s, mz_v = d.y_peak, med_p, mad_p, mz_p
                iqr_b = (round(lo_p, 5), round(hi_p, 5))
                ceil_note = " & matches_declared_ceiling" if d.hits_declared_ceiling else ""
                rule = f"consecutive_flat_run={d.max_flat_run}>=3 at y_peak={d.y_peak}{ceil_note}"
                sev = "saturation"
            elif hit_spike and abs(auc_ratio - 1.0) <= 0.14:
                arch = "narrow_localized_spike"
                metric = f"point_at_x={d.spike_x}"
                obs = d.spike_y if d.spike_y is not None else d.y_peak
                ref_c, ref_s = med_p, mad_p
                mz_v = max(d.spike_z, abs(mz_p)) if mz_p is not None else d.spike_z
                iqr_b = (round(lo_p, 5), round(hi_p, 5))
                rule = f"local_neighbor_z={d.spike_z}>={z_cut} & AUC_ratio={auc_ratio:.3f}"
                sev = "extreme" if d.spike_z >= 5.0 else "moderate"
            elif hit_p and hit_a and peak_ratio >= 1.25 and auc_ratio >= 1.25 and abs(peak_ratio - auc_ratio) / max(peak_ratio, 1.0e-6) <= 0.28:
                arch = "global_scaling_shift"
                metric = "y_peak_and_auc"
                obs, ref_c, ref_s, mz_v = d.y_peak, med_p, mad_p, mz_p
                iqr_b = (round(lo_p, 5), round(hi_p, 5))
                rule = f"proportional_scale peak_x{peak_ratio:.2f} & auc_x{auc_ratio:.2f}; {rule_p}"
                sev = "extreme"
            elif hit_p and peak_ratio < 0.75:
                arch = "low_amplitude_dropout"
                metric = "y_peak"
                obs, ref_c, ref_s, mz_v = d.y_peak, med_p, mad_p, mz_p
                iqr_b = (round(lo_p, 5), round(hi_p, 5))
                rule = rule_p
                sev = "extreme" if (mz_p is not None and abs(mz_p) > 5.0) else "moderate"
            elif hit_p:
                arch = "narrow_localized_spike" if abs(auc_ratio - 1.0) <= 0.14 else "peak_magnitude_outlier"
                metric = "y_peak"
                obs, ref_c, ref_s, mz_v = d.y_peak, med_p, mad_p, mz_p
                iqr_b = (round(lo_p, 5), round(hi_p, 5))
                rule = rule_p
                sev = "extreme" if (mz_p is not None and abs(mz_p) > 5.0) else "moderate"
            else:
                arch = "low_amplitude_dropout" if auc_ratio < 0.75 else "integrated_auc_drift"
                metric = "auc"
                obs, ref_c, ref_s, mz_v = d.auc, med_a, mad_a, mz_a
                iqr_b = (round(lo_a, 5), round(hi_a, 5))
                rule = rule_a
                sev = "extreme" if (mz_a is not None and abs(mz_a) > 5.0) else "moderate"

            d.archetype = arch
            flagged_ids.add(d.trace_id)
            arch_counts[arch] += 1
            loc = d.locator + (f"[x={d.spike_x}]" if (arch == "narrow_localized_spike" and d.spike_x is not None) else "")
            out_anomalies.append(
                ArchetypeFinding(
                    anomaly_id="",
                    source_file=d.source_file,
                    locator=loc,
                    entity_id=d.trace_id,
                    batch=d.batch,
                    channel=d.channel,
                    metric=metric,
                    observed_value=round(obs, 5),
                    baseline_median=round(ref_c, 5),
                    reference_mad=round(ref_s, 5),
                    modified_z=round(mz_v, 3) if mz_v is not None else None,
                    iqr_bounds=iqr_b,
                    deviation_pct=pct_delta(obs, ref_c),
                    threshold_rule=rule,
                    archetype=arch,
                    severity=sev,
                )
            )

        clean_desc = [d for d in descriptors if d.trace_id not in flagged_ids]
        clean_peaks = [d.y_peak for d in clean_desc] or peaks
        mean_all = statistics.fmean(peaks)
        sd_all = statistics.stdev(peaks) if len(peaks) >= 2 else 0.0
        cv_all = (100.0 * sd_all / abs(mean_all)) if abs(mean_all) > 1.0e-12 else 0.0

        mean_cln = statistics.fmean(clean_peaks)
        sd_cln = statistics.stdev(clean_peaks) if len(clean_peaks) >= 2 else 0.0
        cv_cln = (100.0 * sd_cln / abs(mean_cln)) if abs(mean_cln) > 1.0e-12 else 0.0

        mean_shift = (100.0 * abs(mean_all - mean_cln) / abs(mean_cln)) if abs(mean_cln) > 1.0e-12 else 0.0
        cv_collapse = (cv_all / cv_cln) if cv_cln > 1.0e-9 else (1.0 if cv_all <= 1.0e-9 else round(cv_all, 2))

        clean_base: dict[str, Any] = {}
        if clean_desc:
            starts = sorted(d.y_start for d in clean_desc)
            ends = sorted(d.y_end for d in clean_desc)
            slopes = sorted(d.ols_slope for d in clean_desc)
            r2s = sorted(d.ols_r2 for d in clean_desc)
            clean_base = {
                "n_clean": len(clean_desc),
                "x_range": [clean_desc[0].x_min, clean_desc[0].x_max],
                "start_range": [starts[0], starts[-1]],
                "start_median": statistics.median(starts),
                "end_range": [ends[0], ends[-1]],
                "end_median": statistics.median(ends),
                "ols_slope_median": round(statistics.median(slopes), 6),
                "ols_r2_median": round(statistics.median(r2s), 5),
            }

        return CohortSensitivity(
            n_total=len(descriptors),
            n_clean=len(clean_desc),
            n_flagged=len(flagged_ids),
            metric_name="y_peak",
            mean_all=round(mean_all, 5),
            sd_all=round(sd_all, 5),
            cv_pct_all=round(cv_all, 3),
            mean_clean=round(mean_cln, 5),
            sd_clean=round(sd_cln, 5),
            cv_pct_clean=round(cv_cln, 3),
            mean_shift_pct=round(mean_shift, 3),
            cv_collapse_ratio=round(cv_collapse, 3),
            median_peak=round(med_p, 5),
            q1_peak=round(q1_p, 5),
            q3_peak=round(q3_p, 5),
            mad_peak=round(mad_p, 5),
            median_auc=round(med_a, 5),
            median_first_step_slope=round(statistics.median([d.first_step_slope for d in descriptors]), 6),
            median_ols_initial_slope=round(statistics.median([d.ols_initial_slope for d in descriptors]), 6),
            median_inflection_x=round(statistics.median([d.inflection_x for d in descriptors]), 5),
            plateau_count=sum(1 for d in descriptors if d.terminal_plateau),
            saturated_count=sum(1 for d in descriptors if d.ceiling_saturated),
            clean_baseline=clean_base,
            archetype_counts=dict(arch_counts),
        )

    def _evaluate_grid_linearity_and_outliers(
        self, grid: GridRecord, z_cut: float, rep: ForensicsReport
    ) -> None:
        if grid.traces_spawned > 0:
            return
        if any(RE_FOLD_COL.match(h.strip()) for h in grid.headers):
            return

        loc = f"{grid.source_file}::{grid.sheet_name}" if grid.sheet_name != "main" else grid.source_file
        num_idx = [i for i, h in enumerate(grid.headers) if h in grid.numeric_cols]
        non_id_idx = [i for i in num_idx if not RE_ID_OR_AXIS_SKIP.match(grid.headers[i])]
        tag_idx = [
            i
            for i, h in enumerate(grid.headers)
            if i not in num_idx and (RE_ENTITY_COL.match(h.strip()) or RE_GROUP_COL.match(h.strip()))
        ]

        # Calibration / bivariate OLS + Leave-One-Out R^2 diagnostic
        pair_cols = non_id_idx[:2] if len(non_id_idx) >= 2 else (num_idx[:2] if len(num_idx) >= 2 else [])
        if len(pair_cols) == 2:
            xi, yi = pair_cols[0], pair_cols[1]
            pts: list[tuple[int, float, float]] = []
            for r_i, row in enumerate(grid.body_rows, start=grid.header_row + 2):
                if max(xi, yi) < len(row):
                    fx, fy = parse_float(row[xi]), parse_float(row[yi])
                    if fx is not None and fy is not None:
                        pts.append((r_i, fx, fy))
            if 4 <= len(pts) <= 120:
                xs = [p[1] for p in pts]
                ys = [p[2] for p in pts]
                if (max(xs) - min(xs)) > 1.0e-12 and (max(ys) - min(ys)) > 1.0e-12:
                    slope, intercept, r2_all = fit_ols_line(xs, ys)
                    resids = [(p[0], abs(p[2] - (slope * p[1] + intercept))) for p in pts]
                    w_row, w_res = max(resids, key=lambda item: item[1])
                    loo = [p for p in pts if p[0] != w_row]
                    _, _, r2_loo = fit_ols_line([p[1] for p in loo], [p[2] for p in loo])
                    if r2_loo >= 0.90 or r2_all >= 0.85:
                        rep.linearity_checks.append(
                            LinearityDiagnostic(
                                source=loc,
                                x_column=grid.headers[xi],
                                y_column=grid.headers[yi],
                                n_points=len(pts),
                                slope=round(slope, 6),
                                intercept=round(intercept, 6),
                                r2_all=round(r2_all, 6),
                                r2_loo=round(r2_loo, 6),
                                worst_row=w_row,
                                worst_residual=round(w_res, 5),
                            )
                        )

        # Robust column-level outlier scan
        cell_hits = 0
        for ci in num_idx[:20]:
            h = grid.headers[ci]
            if RE_ID_OR_AXIS_SKIP.match(h):
                continue
            pts_c = grid.numeric_cols[h]
            if len(pts_c) < 5:
                continue
            vals = [v for _, v in pts_c]
            q1, med, q3, iqr, mad = dispersion_stats(vals)
            lo, hi = q1 - self.iqr_k * iqr, q3 + self.iqr_k * iqr
            for r_i, v in pts_c:
                hit, mz, rule = self._is_robust_outlier(v, q1, med, q3, iqr, mad, z_cut, vals)
                # Require stronger evidence on general tabular cells to avoid flagging benign tails
                if not hit:
                    continue
                if mz is not None and abs(mz) < 2.5:
                    continue
                cell_hits += 1
                body_pos = r_i - (grid.header_row + 2)
                b_lbl = grid.sheet_name
                if 0 <= body_pos < len(grid.body_rows) and tag_idx:
                    tags = [
                        f"{grid.headers[ti]}={str(grid.body_rows[body_pos][ti]).strip()}"
                        for ti in tag_idx
                        if ti < len(grid.body_rows[body_pos]) and grid.body_rows[body_pos][ti] is not None and str(grid.body_rows[body_pos][ti]).strip()
                    ]
                    if tags:
                        b_lbl = ", ".join(tags[:2])
                rep.anomalies.append(
                    ArchetypeFinding(
                        anomaly_id="",
                        source_file=grid.source_file,
                        locator=f"{loc}[row={r_i},col={h}]",
                        entity_id=f"{grid.sheet_name}:R{r_i}",
                        batch=b_lbl,
                        channel=h,
                        metric=h,
                        observed_value=round(v, 5),
                        baseline_median=round(med, 5),
                        reference_mad=round(mad, 5),
                        modified_z=round(mz, 3) if mz is not None else None,
                        iqr_bounds=(round(lo, 5), round(hi, 5)),
                        deviation_pct=pct_delta(v, med),
                        threshold_rule=rule,
                        archetype="tabular_cell_outlier",
                        severity="extreme" if (mz is not None and abs(mz) > 5.0) else "moderate",
                    )
                )
        grid.cell_outliers = cell_hits

    def _evaluate_paired_split_outliers(
        self, corpus: CorpusSnapshot, z_cut: float, rep: ForensicsReport
    ) -> None:
        for ps in corpus.paired_studies:
            diffs = [b - a for a, b in zip(ps.values_a, ps.values_b)]
            if len(diffs) < 4:
                continue
            q1, med, q3, iqr, mad = dispersion_stats(diffs)
            lo, hi = q1 - self.iqr_k * iqr, q3 + self.iqr_k * iqr
            for sid, d in zip(ps.split_ids, diffs):
                hit, mz, rule = self._is_robust_outlier(d, q1, med, q3, iqr, mad, min(3.0, z_cut), diffs)
                if not hit:
                    continue
                if mz is not None and abs(mz) <= min(3.0, z_cut):
                    continue
                rep.anomalies.append(
                    ArchetypeFinding(
                        anomaly_id="",
                        source_file=ps.source_file,
                        locator=f"{ps.locator}[split={sid}]",
                        entity_id=f"{ps.metric_name}:{sid}",
                        batch=sid,
                        channel=ps.metric_name,
                        metric="paired_split_delta",
                        observed_value=round(d, 5),
                        baseline_median=round(med, 5),
                        reference_mad=round(mad, 5),
                        modified_z=round(mz, 3) if mz is not None else None,
                        iqr_bounds=(round(lo, 5), round(hi, 5)),
                        deviation_pct=pct_delta(d, med),
                        threshold_rule=rule,
                        archetype="paired_split_divergence",
                        severity="extreme" if (mz is not None and abs(mz) > 5.0) else "moderate",
                    )
                )

    @staticmethod
    def _consolidate_and_rank_anomalies(items: list[ArchetypeFinding]) -> list[ArchetypeFinding]:
        sev_ord = {"saturation": 0, "extreme": 1, "moderate": 2}
        items.sort(key=lambda a: (sev_ord.get(a.severity, 3), -(abs(a.modified_z) if a.modified_z is not None else 999.0)))
        out: list[ArchetypeFinding] = []
        primary: dict[tuple[str, str], ArchetypeFinding] = {}
        extras: dict[tuple[str, str], list[str]] = {}
        for rec in items:
            key = (rec.source_file, rec.entity_id)
            if key not in primary:
                primary[key] = rec
                extras[key] = []
                out.append(rec)
            elif rec.metric != primary[key].metric and rec.metric not in extras[key]:
                extras[key].append(rec.metric)
        for i, rec in enumerate(out, start=1):
            rec.anomaly_id = f"ANOM-{i:03d}"
            ex = extras[(rec.source_file, rec.entity_id)]
            if ex:
                rec.threshold_rule = f"{rec.threshold_rule}; co_flagged=[{','.join(ex)}]"
        return out

    @staticmethod
    def _cluster_enrichment(anomalies: Sequence[ArchetypeFinding]) -> dict[str, Any]:
        counts: Counter[str] = Counter()
        for a in anomalies:
            if a.batch:
                counts[a.batch] += 1
        return {
            "total_anomalies": len(anomalies),
            "top_batch_clusters": [{"batch": k, "count": v} for k, v in counts.most_common(5)],
        }

    @staticmethod
    def _build_ranked_hypotheses(rep: ForensicsReport, corpus: CorpusSnapshot) -> list[HypothesisEntry]:
        arch_c = Counter(a.archetype for a in rep.anomalies)
        hyps: list[HypothesisEntry] = []
        rk = 1

        if arch_c.get("ceiling_saturation_clipping", 0) > 0:
            ents = [a.entity_id for a in rep.anomalies if a.archetype == "ceiling_saturation_clipping"][:4]
            hyps.append(
                HypothesisEntry(
                    rank=rk,
                    archetype_scope="ceiling_saturation_clipping",
                    hypothesis="Instrument ADC/load-cell/flowmeter ceiling clamping rather than true material plateau.",
                    evidence_tier="strong_instrumental_signature",
                    supporting_evidence=f"Consecutive flat-top points pinned at peak on {', '.join(ents)} matching hardware clamping fingerprint.",
                    excluding_evidence="Sibling traces in the same cohort vary smoothly without flat-top ceiling clipping.",
                    correlation_vs_causation_guard="Flat-top clipping strongly points to range saturation, yet raw range-setting logs must be audited before ruling out physical yield plateau.",
                    discriminating_check="Inspect instrument full-scale ceiling setting / firmware overflow logs and repeat at higher range or diluted feed (currently not_done).",
                )
            )
            rk += 1

        if arch_c.get("global_scaling_shift", 0) > 0:
            ents = [a.entity_id for a in rep.anomalies if a.archetype == "global_scaling_shift"][:4]
            hyps.append(
                HypothesisEntry(
                    rank=rk,
                    archetype_scope="global_scaling_shift",
                    hypothesis="Multiplicative calibration/gain offset, active-area/mass entry mistake, or unit-scale mismatch.",
                    evidence_tier="strong_proportional_signature",
                    supporting_evidence=f"Peak and integrated AUC shift by nearly identical multipliers on {', '.join(ents)} while preserving trajectory shape.",
                    excluding_evidence="Single-point sensor glitches would not elevate AUC proportionally across the entire interval.",
                    correlation_vs_causation_guard="Proportional scaling matches metadata/unit errors but does not prove root cause without verifying raw weighing/geometry records.",
                    discriminating_check="Audit sample mass/area metadata, gain multiplier, and unit headers in raw instrument exports.",
                )
            )
            rk += 1

        if arch_c.get("narrow_localized_spike", 0) > 0:
            ents = [a.entity_id for a in rep.anomalies if a.archetype == "narrow_localized_spike"][:4]
            hyps.append(
                HypothesisEntry(
                    rank=rk,
                    archetype_scope="narrow_localized_spike",
                    hypothesis="Transient contact glitch, bubble/debris pulse, EMI burst, or single-cell transcription error.",
                    evidence_tier="moderate_localized_signature",
                    supporting_evidence=f"Isolated sharp jump on {', '.join(ents)} with small integrated AUC shift relative to cohort baseline.",
                    excluding_evidence="Sustained gain drift or batch degradation would displace adjacent timepoints and AUC.",
                    correlation_vs_causation_guard="Temporal isolation favors transient artifact, yet physical micro-slip/event remains possible until raw timestamps are checked.",
                    discriminating_check="Inspect high-rate timestamped trace around flagged x coordinate and check sibling channel logs for synchronized interference.",
                )
            )
            rk += 1

        if arch_c.get("paired_split_divergence", 0) > 0 or corpus.paired_studies:
            hyps.append(
                HypothesisEntry(
                    rank=rk,
                    archetype_scope="paired_split_divergence",
                    hypothesis="Resampling partition stratum skew or tail-sample concentration across overlapping CV folds.",
                    evidence_tier="moderate_computational_signature",
                    supporting_evidence=f"Paired estimator deltas show split-level variance across {len(corpus.paired_studies)} paired benchmark table(s).",
                    excluding_evidence="Uniform preprocessing and fixed seeds across splits argue against code-level pipeline drift.",
                    correlation_vs_causation_guard="Overlapping CV training partitions violate sample independence; split-level CIs reflect resampling sensitivity, not independent physical replicates.",
                    discriminating_check="Audit per-fold class/tail composition and run repeated nested resampling on disjoint holdout splits.",
                )
            )
            rk += 1

        if not hyps or arch_c.get("tabular_cell_outlier", 0) > 0 or arch_c.get("low_amplitude_dropout", 0) > 0:
            hyps.append(
                HypothesisEntry(
                    rank=rk,
                    archetype_scope="batch_or_prep_variance",
                    hypothesis="Localized sample preparation/dosing error, fixture slip, or unrecorded unit/protocol drift.",
                    evidence_tier="provisional_requires_log_audit",
                    supporting_evidence=f"Observed {len(rep.anomalies)} localized outlier(s) and {len(corpus.ambiguities)} retained unit/method ambiguity item(s).",
                    excluding_evidence="Non-flagged sibling replicates within the same batch track baseline curves closely.",
                    correlation_vs_causation_guard="Association with a batch, lot, or sheet row is observational only; correlation does not establish single-cause proof.",
                    discriminating_check="Cross-check batch preparation logs, blank controls, and raw chromatograms/exports before attributing physical mechanism.",
                )
            )
        return hyps

    @staticmethod
    def _compose_trend_overview(rep: ForensicsReport, corpus: CorpusSnapshot) -> dict[str, Any]:
        if rep.sensitivity is not None:
            s = rep.sensitivity
            dirs = Counter(d.dominant_direction for d in rep.descriptors)
            dom = dirs.most_common(1)[0][0] if dirs else "evaluated"
            return {
                "n_traces": s.n_total,
                "n_clean_traces": s.n_clean,
                "n_flagged_traces": s.n_flagged,
                "dominant_direction": dom,
                "direction_counts": dict(dirs),
                "median_peak": s.median_peak,
                "median_auc": s.median_auc,
                "median_first_step_slope": s.median_first_step_slope,
                "median_ols_initial_slope": s.median_ols_initial_slope,
                "median_inflection_x": s.median_inflection_x,
                "mean_peak_all": s.mean_all,
                "mean_peak_clean": s.mean_clean,
                "cv_pct_all": s.cv_pct_all,
                "cv_pct_clean": s.cv_pct_clean,
                "cv_collapse_ratio": s.cv_collapse_ratio,
                "plateau_traces": s.plateau_count,
                "saturated_traces": s.saturated_count,
                "archetype_counts": s.archetype_counts,
                "n_linearity_checks": len(rep.linearity_checks),
            }
        return {
            "n_traces": 0,
            "dominant_direction": "tabular_and_paired_analysis" if (corpus.paired_studies or corpus.group_studies) else "tabular_audit",
            "n_grids": len(corpus.grids),
            "n_primary_grids": sum(1 for g in corpus.grids if g.kind == SheetKind.PRIMARY_NUMERIC),
            "n_metadata_sheets": sum(1 for g in corpus.grids if g.kind == SheetKind.METADATA_LEGEND),
            "n_linearity_checks": len(rep.linearity_checks),
        }
