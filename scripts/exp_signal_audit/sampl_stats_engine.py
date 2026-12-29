"""Deterministic curve feature extraction, robust MAD/IQR anomaly localization, and M7 SAMPL 5-tuple engine."""
from __future__ import annotations

import math
import statistics
import warnings
from dataclasses import dataclass, field
from typing import Any, Sequence

from .corpus_decoders import (
    DecodedCorpus,
    GroupComparisonDataset,
    PairedDataset,
    SheetRole,
    TraceSeries,
)

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    try:
        import numpy as _np
    except ImportError:
        _np = None

    try:
        import scipy.stats as _scipy_stats
    except ImportError:
        _scipy_stats = None


@dataclass(slots=True)
class CurveProfile:
    trace_id: str
    source_file: str
    locator: str
    batch: str
    channel: str
    n_points: int
    start_val: float
    end_val: float
    min_val: float
    max_val: float
    peak_x: float
    first_step_slope: float
    ols_initial_slope: float
    overall_slope: float
    r_squared: float
    inflection_x: float
    plateau_detected: bool
    end_to_peak_ratio: float
    auc: float
    saturation_flag: bool
    saturation_points: int
    dominant_direction: str


@dataclass(slots=True)
class AnomalyRecord:
    anomaly_id: str
    source_file: str
    locator: str
    entity_id: str
    batch: str
    channel: str
    metric: str
    observed_value: float
    reference_center: float
    reference_scale: float
    modified_z: float | None
    iqr_bounds: tuple[float, float]
    threshold_rule: str
    severity: str
    deviation_pct: float


@dataclass(slots=True)
class DescriptiveBlock:
    label: str
    n: int
    mean: float
    sd: float
    median: float
    q1: float
    q3: float
    iqr: float
    min_val: float
    max_val: float
    preferred_summary: str


@dataclass(slots=True)
class SamplTuple:
    comparison_id: str
    design: str  # "paired" | "unpaired"
    source_file: str
    locator: str
    metric_name: str
    group_a: DescriptiveBlock
    group_b: DescriptiveBlock
    normality_test: str
    normality_p: float | None
    normality_passed: bool
    variance_test: str
    variance_p: float | None
    selected_test: str
    test_statistic_name: str
    test_statistic: float
    df: float | None
    p_value_two_sided: float
    p_value_formatted: str
    sensitivity_test: str
    sensitivity_p: float
    effect_size_name: str
    effect_size: float
    effect_ci_low: float
    effect_ci_high: float
    mean_diff: float
    mean_diff_ci_low: float
    mean_diff_ci_high: float
    bh_fdr_p: float = 1.0
    holm_p: float = 1.0
    multiplicity_family_size: int = 1
    split_diffs: dict[str, float] = field(default_factory=dict)


@dataclass(slots=True)
class AnalysisBundle:
    curve_profiles: list[CurveProfile] = field(default_factory=list)
    anomalies: list[AnomalyRecord] = field(default_factory=list)
    sampl_results: list[SamplTuple] = field(default_factory=list)
    trend_summary: dict[str, Any] = field(default_factory=dict)
    workbook_inventory: list[dict[str, Any]] = field(default_factory=list)


class _ExactDistributions:
    """Pure-Python exact special distributions for t, F, Wilcoxon signed-rank, and Mann-Whitney U."""

    @staticmethod
    def betacf(a: float, b: float, x: float) -> float:
        eps = 3.0e-12
        fpmin = 1.0e-300
        qab = a + b
        qap = a + 1.0
        qam = a - 1.0
        c = 1.0
        d = 1.0 - qab * x / qap
        if abs(d) < fpmin:
            d = fpmin
        d = 1.0 / d
        h = d
        for m in range(1, 250):
            m2 = 2 * m
            aa = m * (b - m) * x / ((qam + m2) * (a + m2))
            d = 1.0 + aa * d
            if abs(d) < fpmin:
                d = fpmin
            c = 1.0 + aa / c
            if abs(c) < fpmin:
                c = fpmin
            d = 1.0 / d
            h *= d * c
            aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
            d = 1.0 + aa * d
            if abs(d) < fpmin:
                d = fpmin
            c = 1.0 + aa / c
            if abs(c) < fpmin:
                c = fpmin
            d = 1.0 / d
            delta = d * c
            h *= delta
            if abs(delta - 1.0) < eps:
                break
        return h

    @classmethod
    def betainc(cls, a: float, b: float, x: float) -> float:
        if x <= 0.0:
            return 0.0
        if x >= 1.0:
            return 1.0
        lbeta = math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)
        bt = math.exp(a * math.log(x) + b * math.log(1.0 - x) - lbeta)
        if x < (a + 1.0) / (a + b + 2.0):
            return min(max(bt * cls.betacf(a, b, x) / a, 0.0), 1.0)
        return min(max(1.0 - bt * cls.betacf(b, a, 1.0 - x) / b, 0.0), 1.0)

    @classmethod
    def student_t_two_sided_p(cls, t_stat: float, df: float) -> float:
        if df <= 0.0:
            return 1.0
        if not math.isfinite(t_stat):
            return 0.0
        x = df / (df + t_stat * t_stat)
        return min(max(cls.betainc(0.5 * df, 0.5, x), 0.0), 1.0)

    @classmethod
    def student_t_critical(cls, df: float, alpha: float = 0.05) -> float:
        if df <= 0.0:
            return 1.95996398454
        lo, hi = 0.0, 2.0
        while cls.student_t_two_sided_p(hi, df) > alpha and hi < 1.0e4:
            hi *= 2.0
        for _ in range(70):
            mid = 0.5 * (lo + hi)
            if cls.student_t_two_sided_p(mid, df) > alpha:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    @classmethod
    def f_upper_tail_p(cls, f_stat: float, df1: float, df2: float) -> float:
        if f_stat <= 0.0 or df1 <= 0.0 or df2 <= 0.0:
            return 1.0
        x = df2 / (df2 + df1 * f_stat)
        return min(max(cls.betainc(0.5 * df2, 0.5 * df1, x), 0.0), 1.0)

    @staticmethod
    def normal_two_sided_p(z_stat: float) -> float:
        return min(max(math.erfc(abs(z_stat) / math.sqrt(2.0)), 0.0), 1.0)

    @staticmethod
    def average_ranks(values: Sequence[float]) -> tuple[list[float], list[int]]:
        order = sorted(range(len(values)), key=lambda i: values[i])
        ranks = [0.0] * len(values)
        tie_sizes: list[int] = []
        i = 0
        n = len(values)
        while i < n:
            j = i
            while j + 1 < n and values[order[j + 1]] == values[order[i]]:
                j += 1
            avg_rank = 0.5 * (i + j) + 1.0
            for k in range(i, j + 1):
                ranks[order[k]] = avg_rank
            if j > i:
                tie_sizes.append(j - i + 1)
            i = j + 1
        return ranks, tie_sizes

    @classmethod
    def wilcoxon_signed_rank(cls, diffs: Sequence[float]) -> tuple[float, float]:
        nz = [d for d in diffs if abs(d) > 1.0e-12]
        m = len(nz)
        if m == 0:
            return 0.0, 1.0
        abs_d = [abs(d) for d in nz]
        ranks, tie_sizes = cls.average_ranks(abs_d)
        w_pos = sum(r for r, d in zip(ranks, nz) if d > 0.0)
        w_neg = sum(r for r, d in zip(ranks, nz) if d < 0.0)
        w_stat = min(w_pos, w_neg)
        if m <= 16:
            # Exact enumeration over all 2^m sign assignments
            total_ways = 1 << m
            extreme = 0
            tol = 1.0e-9
            for mask in range(total_ways):
                s_pos = sum(ranks[i] for i in range(m) if (mask >> i) & 1)
                s_min = min(s_pos, sum(ranks) - s_pos)
                if s_min <= w_stat + tol:
                    extreme += 1
            return w_stat, min(max(extreme / total_ways, 0.0), 1.0)
        mean_w = m * (m + 1) / 4.0
        tie_corr = sum(t * (t * t - 1) for t in tie_sizes) / 48.0
        var_w = max(m * (m + 1) * (2 * m + 1) / 24.0 - tie_corr, 1.0e-12)
        z = (abs(w_stat - mean_w) - 0.5) / math.sqrt(var_w)
        return w_stat, cls.normal_two_sided_p(max(z, 0.0))

    @classmethod
    def mann_whitney_u(cls, xs: Sequence[float], ys: Sequence[float]) -> tuple[float, float, float]:
        n1, n2 = len(xs), len(ys)
        if n1 == 0 or n2 == 0:
            return 0.0, 1.0, 0.0
        pooled = list(xs) + list(ys)
        ranks, tie_sizes = cls.average_ranks(pooled)
        r1 = sum(ranks[:n1])
        u1 = r1 - n1 * (n1 + 1) / 2.0
        u2 = n1 * n2 - u1
        u_stat = min(u1, u2)
        # Rank-biserial correlation: positive when xs > ys
        r_rb = (u1 - u2) / (n1 * n2)
        if _scipy_stats is not None:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    res = _scipy_stats.mannwhitneyu(xs, ys, alternative="two-sided")
                p_val = float(res.pvalue)
                if math.isfinite(p_val):
                    return float(res.statistic), p_val, float(r_rb)
            except Exception:
                pass
        n = n1 + n2
        tie_term = sum(t * (t * t - 1) for t in tie_sizes)
        var_u = (n1 * n2 / 12.0) * ((n + 1.0) - tie_term / max(n * (n - 1.0), 1.0))
        if var_u <= 1.0e-12:
            return u_stat, 1.0, r_rb
        mean_u = 0.5 * n1 * n2
        z = (abs(u_stat - mean_u) - 0.5) / math.sqrt(var_u)
        return u_stat, cls.normal_two_sided_p(max(z, 0.0)), r_rb


def _quantile(sorted_vals: Sequence[float], prob: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = prob * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _skew_kurtosis(vals: Sequence[float]) -> tuple[float, float]:
    n = len(vals)
    if n < 3:
        return 0.0, 0.0
    mu = statistics.fmean(vals)
    diffs = [v - mu for v in vals]
    m2 = sum(d * d for d in diffs) / n
    if m2 <= 1.0e-18:
        return 0.0, 0.0
    m3 = sum(d ** 3 for d in diffs) / n
    m4 = sum(d ** 4 for d in diffs) / n
    skew = m3 / (m2 ** 1.5)
    ex_kurt = (m4 / (m2 * m2)) - 3.0
    return skew, ex_kurt


def format_exact_p(p: float) -> str:
    """SAMPL rule: report exact two-sided p-value (4 decimals); only use '< 0.001' below 0.001."""
    if not math.isfinite(p):
        return "p = 1.0000"
    clamped = min(max(p, 0.0), 1.0)
    if clamped < 0.001:
        return "p < 0.001"
    return f"p = {clamped:.4f}"


class SamplAnalyticsEngine:
    """Runs deterministic curve profiling, MAD/IQR anomaly detection, and SAMPL 5-tuple statistical testing."""

    MAD_THRESHOLD = 3.5
    IQR_MULTIPLIER = 1.5
    MAD_SCALE = 0.6744897501960817

    def analyze_corpus(self, corpus: DecodedCorpus) -> AnalysisBundle:
        profiles = [self.profile_trace(tr) for tr in corpus.traces]
        anomalies = self.localize_anomalies(corpus, profiles)
        sampl_list: list[SamplTuple] = []
        for pds in corpus.paired_datasets:
            sampl_list.append(self.compute_sampl_paired(pds))
        for gds in corpus.group_datasets:
            sampl_list.append(self.compute_sampl_unpaired(gds))
        self.apply_multiplicity_corrections(sampl_list)

        trend_summary = self._summarize_trends(profiles, sampl_list, corpus)
        workbook_inv = [
            {
                "workbook": sh.workbook_file,
                "sheet": sh.sheet_name,
                "role": sh.role.value,
                "nonempty_rows": sh.nonempty_rows,
                "numeric_rows": sh.numeric_rows,
                "numeric_columns": list(sh.numeric_columns.keys())[:12],
            }
            for sh in corpus.sheets
        ]
        return AnalysisBundle(
            curve_profiles=profiles,
            anomalies=anomalies,
            sampl_results=sampl_list,
            trend_summary=trend_summary,
            workbook_inventory=workbook_inv,
        )

    def profile_trace(self, tr: TraceSeries) -> CurveProfile:
        xs = tr.x_values
        ys = tr.y_values
        n = min(len(xs), len(ys))
        xs = xs[:n]
        ys = ys[:n]
        start_v = ys[0]
        end_v = ys[-1]
        min_v = min(ys)
        max_v = max(ys)
        peak_idx = max(range(n), key=lambda i: ys[i])
        peak_x = xs[peak_idx]

        # Exact first-interval secant slope AND multi-point OLS initial-window slope
        dx_step = xs[1] - xs[0] if n >= 2 else 0.0
        first_step_slope = (ys[1] - ys[0]) / dx_step if abs(dx_step) > 1.0e-12 else 0.0

        k_init = max(3, min(n, max(3, (n // 5) + 1)))
        ixs, iys = xs[:k_init], ys[:k_init]
        imx, imy = statistics.fmean(ixs), statistics.fmean(iys)
        isxx = sum((x - imx) ** 2 for x in ixs)
        isxy = sum((x - imx) * (y - imy) for x, y in zip(ixs, iys))
        ols_init_slope = isxy / isxx if isxx > 1.0e-12 else first_step_slope

        # Overall OLS linear slope & R^2
        mx = statistics.fmean(xs)
        my = statistics.fmean(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        syy = sum((y - my) ** 2 for y in ys)
        overall_slope = sxy / sxx if sxx > 1.0e-12 else 0.0
        r2 = (sxy * sxy) / (sxx * syy) if (sxx > 1.0e-12 and syy > 1.0e-12) else 0.0

        # Discrete inflection point (max absolute second difference)
        inflection_x = xs[n // 2]
        if n >= 3:
            best_curv = -1.0
            for i in range(1, n - 1):
                curv = abs(ys[i + 1] - 2.0 * ys[i] + ys[i - 1])
                if curv > best_curv:
                    best_curv = curv
                    inflection_x = xs[i]

        # Trailing plateau detection (last 25% window variation <= 5% of total amplitude)
        span = max(max_v - min_v, 1.0e-12)
        tail_n = max(3, n // 4)
        tail = ys[-tail_n:]
        tail_range = max(tail) - min(tail)
        plateau_detected = (tail_range <= 0.05 * span) and (span > 1.0e-9)

        # Trapezoidal AUC
        auc = sum(0.5 * (ys[i] + ys[i + 1]) * (xs[i + 1] - xs[i]) for i in range(n - 1))

        # Detector / ADC saturation detection (>= 3 consecutive or total points pinned at ceiling max)
        tol_sat = max(1.0e-6, 1.0e-4 * abs(max_v))
        sat_pts = sum(1 for y in ys if abs(y - max_v) <= tol_sat)
        sat_flag = (sat_pts >= 3) and (max_v > 0.0) and (
            all(abs(ys[i] - max_v) <= tol_sat for i in range(min(3, n)))
            or sat_pts >= max(4, n // 3)
        )

        # Dominant direction
        net_delta = end_v - start_v
        if abs(net_delta) <= 0.05 * span:
            direction = "non_monotonic_or_peaked" if peak_idx not in (0, n - 1) else "flat_stable"
        elif net_delta > 0.0:
            direction = "increasing"
        else:
            direction = "decreasing"

        ratio = (end_v / max_v) if abs(max_v) > 1.0e-12 else 0.0
        return CurveProfile(
            trace_id=tr.trace_id,
            source_file=tr.source_file,
            locator=tr.locator,
            batch=tr.batch,
            channel=tr.channel,
            n_points=n,
            start_val=round(start_v, 6),
            end_val=round(end_v, 6),
            min_val=round(min_v, 6),
            max_val=round(max_v, 6),
            peak_x=round(peak_x, 6),
            first_step_slope=round(first_step_slope, 6),
            ols_initial_slope=round(ols_init_slope, 6),
            overall_slope=round(overall_slope, 6),
            r_squared=round(r2, 4),
            inflection_x=round(inflection_x, 6),
            plateau_detected=plateau_detected,
            end_to_peak_ratio=round(ratio, 4),
            auc=round(auc, 6),
            saturation_flag=sat_flag,
            saturation_points=sat_pts,
            dominant_direction=direction,
        )

    def localize_anomalies(
        self, corpus: DecodedCorpus, profiles: list[CurveProfile]
    ) -> list[AnomalyRecord]:
        found: list[AnomalyRecord] = []
        seen_keys: set[tuple[str, str]] = set()
        counter = 0

        # 1. Trace-level saturation & cross-trace MAD/IQR anomalies
        if profiles:
            for pf in profiles:
                if pf.saturation_flag:
                    counter += 1
                    seen_keys.add((pf.trace_id, "saturation"))
                    found.append(
                        AnomalyRecord(
                            anomaly_id=f"ANOM-{counter:03d}",
                            source_file=pf.source_file,
                            locator=pf.locator,
                            entity_id=pf.trace_id,
                            batch=pf.batch,
                            channel=pf.channel,
                            metric="ceiling_saturation",
                            observed_value=pf.max_val,
                            reference_center=round(statistics.median([p.max_val for p in profiles]), 6),
                            reference_scale=round(self._mad([p.max_val for p in profiles]), 6),
                            modified_z=None,
                            iqr_bounds=self._iqr_fence([p.max_val for p in profiles]),
                            threshold_rule=f"pinned_ceiling_points>={pf.saturation_points}",
                            severity="saturation",
                            deviation_pct=self._pct_dev(pf.max_val, statistics.median([p.max_val for p in profiles])),
                        )
                    )

        if len(profiles) >= 4:
            metric_getters: tuple[tuple[str, Any], ...] = (
                ("max_val", lambda p: p.max_val),
                ("auc", lambda p: p.auc),
                ("ols_initial_slope", lambda p: p.ols_initial_slope),
                ("end_val", lambda p: p.end_val),
                ("end_to_peak_ratio", lambda p: p.end_to_peak_ratio),
            )
            for m_name, getter in metric_getters:
                vals = [float(getter(p)) for p in profiles]
                med = statistics.median(vals)
                mad = self._mad(vals)
                lo, hi = self._iqr_fence(vals)
                iqr = (hi - lo) / (2.0 * self.IQR_MULTIPLIER) if hi > lo else 0.0
                for pf, val in zip(profiles, vals):
                    mz = (self.MAD_SCALE * (val - med) / mad) if mad > 1.0e-12 else None
                    hit_mad = mz is not None and abs(mz) > self.MAD_THRESHOLD
                    hit_iqr = (iqr > 1.0e-12) and (val < lo or val > hi)
                    if not (hit_mad or hit_iqr):
                        continue
                    key = (pf.trace_id, m_name)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    counter += 1
                    severe = (mz is not None and abs(mz) > 5.0) or (
                        iqr > 1.0e-12 and (val < lo - 1.5 * iqr or val > hi + 1.5 * iqr)
                    )
                    rule = (
                        f"|M|={abs(mz):.2f}>{self.MAD_THRESHOLD} & IQR[{lo:.4g},{hi:.4g}]"
                        if (hit_mad and hit_iqr and mz is not None)
                        else (f"|M|={abs(mz):.2f}>{self.MAD_THRESHOLD}" if (hit_mad and mz is not None) else f"Tukey_1.5xIQR[{lo:.4g},{hi:.4g}]")
                    )
                    found.append(
                        AnomalyRecord(
                            anomaly_id=f"ANOM-{counter:03d}",
                            source_file=pf.source_file,
                            locator=pf.locator,
                            entity_id=pf.trace_id,
                            batch=pf.batch,
                            channel=pf.channel,
                            metric=m_name,
                            observed_value=round(val, 6),
                            reference_center=round(med, 6),
                            reference_scale=round(mad, 6),
                            modified_z=round(mz, 4) if mz is not None else None,
                            iqr_bounds=(round(lo, 6), round(hi, 6)),
                            threshold_rule=rule,
                            severity="extreme" if severe else "moderate",
                            deviation_pct=self._pct_dev(val, med),
                        )
                    )

        # 2. Primary numeric workbook column-level outlier scan
        for sh in corpus.sheets:
            if sh.role != SheetRole.PRIMARY_NUMERIC:
                continue
            for col_name, vals in sh.numeric_columns.items():
                if len(vals) < 6:
                    continue
                med = statistics.median(vals)
                mad = self._mad(vals)
                lo, hi = self._iqr_fence(vals)
                for row_i, val in enumerate(vals, start=sh.header_row_index + 2):
                    mz = (self.MAD_SCALE * (val - med) / mad) if mad > 1.0e-12 else None
                    if mz is not None and abs(mz) > self.MAD_THRESHOLD and (val < lo or val > hi):
                        eid = f"{sh.sheet_name}:R{row_i}"
                        if (eid, col_name) in seen_keys:
                            continue
                        seen_keys.add((eid, col_name))
                        counter += 1
                        found.append(
                            AnomalyRecord(
                                anomaly_id=f"ANOM-{counter:03d}",
                                source_file=sh.workbook_file,
                                locator=f"{sh.workbook_file}::{sh.sheet_name}[row={row_i},col={col_name}]",
                                entity_id=eid,
                                batch=sh.sheet_name,
                                channel=col_name,
                                metric=col_name,
                                observed_value=round(val, 6),
                                reference_center=round(med, 6),
                                reference_scale=round(mad, 6),
                                modified_z=round(mz, 4),
                                iqr_bounds=(round(lo, 6), round(hi, 6)),
                                threshold_rule=f"|M|={abs(mz):.2f}>{self.MAD_THRESHOLD} & IQR[{lo:.4g},{hi:.4g}]",
                                severity="extreme" if abs(mz) > 5.0 else "moderate",
                                deviation_pct=self._pct_dev(val, med),
                            )
                        )

        # 3. Paired split fold-level outlier scan
        for pds in corpus.paired_datasets:
            diffs = [a - b for a, b in zip(pds.values_a, pds.values_b)]
            if len(diffs) < 4:
                continue
            med = statistics.median(diffs)
            mad = self._mad(diffs)
            lo, hi = self._iqr_fence(diffs)
            for sp, d in zip(pds.split_labels, diffs):
                mz = (self.MAD_SCALE * (d - med) / mad) if mad > 1.0e-12 else None
                if mz is not None and abs(mz) > self.MAD_THRESHOLD and (d < lo or d > hi):
                    eid = f"{pds.metric_name}:{sp}"
                    if (eid, "paired_diff") in seen_keys:
                        continue
                    seen_keys.add((eid, "paired_diff"))
                    counter += 1
                    found.append(
                        AnomalyRecord(
                            anomaly_id=f"ANOM-{counter:03d}",
                            source_file=pds.source_file,
                            locator=f"{pds.locator}[split={sp}]",
                            entity_id=eid,
                            batch=sp,
                            channel=pds.metric_name,
                            metric="paired_diff",
                            observed_value=round(d, 6),
                            reference_center=round(med, 6),
                            reference_scale=round(mad, 6),
                            modified_z=round(mz, 4),
                            iqr_bounds=(round(lo, 6), round(hi, 6)),
                            threshold_rule=f"|M|={abs(mz):.2f}>{self.MAD_THRESHOLD} & IQR[{lo:.4g},{hi:.4g}]",
                            severity="extreme" if abs(mz) > 5.0 else "moderate",
                            deviation_pct=self._pct_dev(d, med),
                        )
                    )

        # Sort by severity rank then magnitude of |M|, and consolidate duplicate triggers per trace entity
        sev_rank = {"saturation": 0, "extreme": 1, "moderate": 2}
        found.sort(key=lambda a: (sev_rank.get(a.severity, 3), -(abs(a.modified_z) if a.modified_z is not None else 999.0)))

        grouped_out: list[AnomalyRecord] = []
        by_entity: dict[tuple[str, str], AnomalyRecord] = {}
        extra_metrics: dict[tuple[str, str], list[str]] = {}
        for rec in found:
            ekey = (rec.source_file, rec.entity_id)
            if ekey not in by_entity:
                by_entity[ekey] = rec
                extra_metrics[ekey] = []
                grouped_out.append(rec)
            elif rec.metric != by_entity[ekey].metric and rec.metric not in extra_metrics[ekey]:
                extra_metrics[ekey].append(rec.metric)

        for idx, rec in enumerate(grouped_out, start=1):
            rec.anomaly_id = f"ANOM-{idx:03d}"
            extras = extra_metrics[(rec.source_file, rec.entity_id)]
            if extras:
                rec.threshold_rule = f"{rec.threshold_rule}; co_flagged=[{','.join(extras)}]"
        return grouped_out

    def compute_sampl_paired(self, ds: PairedDataset) -> SamplTuple:
        va, vb = ds.values_a, ds.values_b
        n = min(len(va), len(vb))
        va, vb = va[:n], vb[:n]
        diffs = [a - b for a, b in zip(va, vb)]
        norm_name, norm_p, norm_ok = self._test_normality(diffs)

        blk_a = self._descriptive(ds.estimator_a, va, norm_ok)
        blk_b = self._descriptive(ds.estimator_b, vb, norm_ok)

        mean_d = statistics.fmean(diffs)
        sd_d = statistics.stdev(diffs) if n >= 2 else 0.0
        df = float(max(n - 1, 1))
        se_d = sd_d / math.sqrt(n) if n > 0 else 0.0
        t_stat = (mean_d / se_d) if se_d > 1.0e-12 else (0.0 if abs(mean_d) <= 1.0e-12 else math.copysign(1.0e6, mean_d))
        p_t = _ExactDistributions.student_t_two_sided_p(t_stat, df)
        t_crit = _ExactDistributions.student_t_critical(df, 0.05)
        md_lo = mean_d - t_crit * se_d
        md_hi = mean_d + t_crit * se_d

        w_stat, p_w = _ExactDistributions.wilcoxon_signed_rank(diffs)

        # Standardized effect size: Hedges' g_z (bias-corrected Cohen's d_z)
        dz = (mean_d / sd_d) if sd_d > 1.0e-12 else 0.0
        j_corr = (1.0 - 3.0 / (4.0 * df - 1.0)) if df > 1.0 else 1.0
        gz = dz * j_corr
        se_gz = math.sqrt((1.0 / max(n, 1)) + (gz * gz) / max(2.0 * n, 2.0))
        eff_lo = gz - t_crit * se_gz
        eff_hi = gz + t_crit * se_gz

        if norm_ok:
            sel_test, stat_name, stat_val, sel_df, sel_p = ("paired_t_test", "t", t_stat, df, p_t)
            sens_test, sens_p = ("wilcoxon_signed_rank", p_w)
        else:
            sel_test, stat_name, stat_val, sel_df, sel_p = ("wilcoxon_signed_rank", "W", w_stat, None, p_w)
            sens_test, sens_p = ("paired_t_test", p_t)

        return SamplTuple(
            comparison_id=ds.dataset_id,
            design="paired",
            source_file=ds.source_file,
            locator=ds.locator,
            metric_name=ds.metric_name,
            group_a=blk_a,
            group_b=blk_b,
            normality_test=norm_name,
            normality_p=round(norm_p, 4) if norm_p is not None else None,
            normality_passed=norm_ok,
            variance_test="not_applicable_paired_differences",
            variance_p=None,
            selected_test=sel_test,
            test_statistic_name=stat_name,
            test_statistic=round(stat_val, 4),
            df=round(sel_df, 2) if sel_df is not None else None,
            p_value_two_sided=round(sel_p, 6),
            p_value_formatted=format_exact_p(sel_p),
            sensitivity_test=sens_test,
            sensitivity_p=round(sens_p, 6),
            effect_size_name="Hedges_gz (bias-corrected Cohen_dz)",
            effect_size=round(gz, 4),
            effect_ci_low=round(eff_lo, 4),
            effect_ci_high=round(eff_hi, 4),
            mean_diff=round(mean_d, 6),
            mean_diff_ci_low=round(md_lo, 6),
            mean_diff_ci_high=round(md_hi, 6),
            split_diffs={sp: round(d, 6) for sp, d in zip(ds.split_labels, diffs)},
        )

    def compute_sampl_unpaired(self, ds: GroupComparisonDataset) -> SamplTuple:
        va, vb = ds.values_a, ds.values_b
        n1, n2 = len(va), len(vb)
        n_name_a, n_p_a, n_ok_a = self._test_normality(va)
        _, n_p_b, n_ok_b = self._test_normality(vb)
        norm_ok = n_ok_a and n_ok_b
        norm_p = min(p for p in (n_p_a, n_p_b) if p is not None) if any(p is not None for p in (n_p_a, n_p_b)) else None

        var_name, var_p = self._test_levene_brown_forsythe(va, vb)
        equal_var = (var_p is not None) and (var_p >= 0.05)

        blk_a = self._descriptive(ds.group_a_name, va, norm_ok)
        blk_b = self._descriptive(ds.group_b_name, vb, norm_ok)

        m1, m2 = blk_a.mean, blk_b.mean
        v1 = statistics.variance(va) if n1 >= 2 else 0.0
        v2 = statistics.variance(vb) if n2 >= 2 else 0.0
        mean_diff = m1 - m2

        # Welch's t-test (default robust parametric)
        se_w = math.sqrt(v1 / max(n1, 1) + v2 / max(n2, 1))
        t_w = (mean_diff / se_w) if se_w > 1.0e-12 else 0.0
        num_df = (v1 / max(n1, 1) + v2 / max(n2, 1)) ** 2
        den_df = (
            ((v1 / max(n1, 1)) ** 2) / max(n1 - 1, 1)
            + ((v2 / max(n2, 1)) ** 2) / max(n2 - 1, 1)
        )
        df_w = (num_df / den_df) if den_df > 1.0e-12 else float(max(n1 + n2 - 2, 1))
        p_w = _ExactDistributions.student_t_two_sided_p(t_w, df_w)

        # Student pooled t-test
        df_pool = float(max(n1 + n2 - 2, 1))
        sp2 = ((n1 - 1) * v1 + (n2 - 1) * v2) / df_pool
        se_pool = math.sqrt(sp2 * (1.0 / max(n1, 1) + 1.0 / max(n2, 1)))
        t_pool = (mean_diff / se_pool) if se_pool > 1.0e-12 else 0.0
        p_pool = _ExactDistributions.student_t_two_sided_p(t_pool, df_pool)

        u_stat, p_u, r_rb = _ExactDistributions.mann_whitney_u(va, vb)

        # Hedges' g + Hedges-Olkin 95% CI
        sd_pool = math.sqrt(max(sp2, 1.0e-18))
        d_cohen = mean_diff / sd_pool if sd_pool > 1.0e-12 else 0.0
        j_corr = 1.0 - 3.0 / max(4.0 * df_pool - 1.0, 1.0)
        g_hedges = d_cohen * j_corr
        se_g = math.sqrt((n1 + n2) / max(n1 * n2, 1) + (g_hedges * g_hedges) / max(2.0 * (n1 + n2), 2.0))
        t_crit_g = _ExactDistributions.student_t_critical(df_pool, 0.05)

        t_crit_md = _ExactDistributions.student_t_critical(df_w if not equal_var else df_pool, 0.05)
        se_md = se_w if not equal_var else se_pool

        if norm_ok:
            if equal_var:
                sel_test, stat_name, stat_val, sel_df, sel_p = ("student_t_test", "t", t_pool, df_pool, p_pool)
            else:
                sel_test, stat_name, stat_val, sel_df, sel_p = ("welch_t_test", "t_welch", t_w, df_w, p_w)
            sens_test, sens_p = ("mann_whitney_u", p_u)
            eff_name, eff_val = ("Hedges_g", g_hedges)
            eff_lo, eff_hi = (g_hedges - t_crit_g * se_g, g_hedges + t_crit_g * se_g)
        else:
            sel_test, stat_name, stat_val, sel_df, sel_p = ("mann_whitney_u", "U", u_stat, None, p_u)
            sens_test, sens_p = ("welch_t_test", p_w)
            eff_name, eff_val = ("rank_biserial_r (with Hedges_g sensitivity)", r_rb)
            se_r = math.sqrt(max((1.0 - r_rb * r_rb) / max(n1 + n2 - 2, 1), 1.0e-6))
            eff_lo, eff_hi = (max(-1.0, r_rb - 1.96 * se_r), min(1.0, r_rb + 1.96 * se_r))

        return SamplTuple(
            comparison_id=ds.dataset_id,
            design="unpaired",
            source_file=ds.source_file,
            locator=ds.locator,
            metric_name=ds.metric_name,
            group_a=blk_a,
            group_b=blk_b,
            normality_test=n_name_a,
            normality_p=round(norm_p, 4) if norm_p is not None else None,
            normality_passed=norm_ok,
            variance_test=var_name,
            variance_p=round(var_p, 4) if var_p is not None else None,
            selected_test=sel_test,
            test_statistic_name=stat_name,
            test_statistic=round(stat_val, 4),
            df=round(sel_df, 2) if sel_df is not None else None,
            p_value_two_sided=round(sel_p, 6),
            p_value_formatted=format_exact_p(sel_p),
            sensitivity_test=sens_test,
            sensitivity_p=round(sens_p, 6),
            effect_size_name=eff_name,
            effect_size=round(eff_val, 4),
            effect_ci_low=round(eff_lo, 4),
            effect_ci_high=round(eff_hi, 4),
            mean_diff=round(mean_diff, 6),
            mean_diff_ci_low=round(mean_diff - t_crit_md * se_md, 6),
            mean_diff_ci_high=round(mean_diff + t_crit_md * se_md, 6),
        )

    @staticmethod
    def apply_multiplicity_corrections(tuples: list[SamplTuple]) -> None:
        m = len(tuples)
        if m == 0:
            return
        indexed = sorted(enumerate(tuples), key=lambda item: item[1].p_value_two_sided)

        # Benjamini-Hochberg FDR step-up
        bh = [0.0] * m
        running_min = 1.0
        for rank_rev in range(m - 1, -1, -1):
            orig_i, tup = indexed[rank_rev]
            adj = min(tup.p_value_two_sided * m / (rank_rev + 1), 1.0)
            running_min = min(running_min, adj)
            bh[orig_i] = round(running_min, 6)

        # Holm-Bonferroni step-down
        holm = [0.0] * m
        running_max = 0.0
        for rank_i, (orig_i, tup) in enumerate(indexed):
            adj = min(tup.p_value_two_sided * (m - rank_i), 1.0)
            running_max = max(running_max, adj)
            holm[orig_i] = round(running_max, 6)

        for idx, tup in enumerate(tuples):
            tup.bh_fdr_p = bh[idx]
            tup.holm_p = holm[idx]
            tup.multiplicity_family_size = m

    def _test_normality(self, vals: Sequence[float]) -> tuple[str, float | None, bool]:
        n = len(vals)
        if n < 3:
            return "insufficient_n_for_normality", None, False
        if max(vals) - min(vals) <= 1.0e-12:
            return "constant_series", 1.0, True
        if _scipy_stats is not None and 3 <= n <= 5000:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    res = _scipy_stats.shapiro(vals)
                p = float(res.pvalue)
                if math.isfinite(p):
                    return "Shapiro-Wilk", p, (p >= 0.05)
            except Exception:
                pass
        skew, ex_kurt = _skew_kurtosis(vals)
        # Jarque-Bera chi2(2) exact survival = exp(-JB/2)
        jb = (n / 6.0) * (skew * skew + 0.25 * ex_kurt * ex_kurt)
        p_jb = math.exp(-0.5 * jb)
        passed = (abs(skew) <= 1.2) and (abs(ex_kurt) <= 2.5) and (p_jb >= 0.05)
        return f"skewness_kurtosis_JB(g1={skew:.2f},g2={ex_kurt:.2f})", p_jb, passed

    def _test_levene_brown_forsythe(self, xs: Sequence[float], ys: Sequence[float]) -> tuple[str, float | None]:
        if len(xs) < 2 or len(ys) < 2:
            return "insufficient_n_for_levene", None
        if _scipy_stats is not None:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    res = _scipy_stats.levene(xs, ys, center="median")
                p_val = float(res.pvalue)
                if math.isfinite(p_val):
                    return "Brown-Forsythe_Levene(median)", p_val
            except Exception:
                pass
        mx, my = statistics.median(xs), statistics.median(ys)
        zx = [abs(v - mx) for v in xs]
        zy = [abs(v - my) for v in ys]
        n1, n2 = len(zx), len(zy)
        n = n1 + n2
        if n <= 2:
            return "Brown-Forsythe_F_fallback", 1.0
        grand = statistics.fmean(zx + zy)
        m1, m2 = statistics.fmean(zx), statistics.fmean(zy)
        ss_between = n1 * (m1 - grand) ** 2 + n2 * (m2 - grand) ** 2
        ss_within = sum((v - m1) ** 2 for v in zx) + sum((v - m2) ** 2 for v in zy)
        if ss_within <= 1.0e-12:
            return "Brown-Forsythe_F_fallback", 1.0
        f_stat = (ss_between / 1.0) / (ss_within / (n - 2.0))
        p_val = _ExactDistributions.f_upper_tail_p(f_stat, 1.0, float(n - 2))
        return "Brown-Forsythe_F_fallback", p_val

    def _descriptive(self, label: str, vals: Sequence[float], normal: bool) -> DescriptiveBlock:
        svals = sorted(float(v) for v in vals)
        n = len(svals)
        mu = statistics.fmean(svals) if n else 0.0
        sd = statistics.stdev(svals) if n >= 2 else 0.0
        med = statistics.median(svals) if n else 0.0
        q1 = _quantile(svals, 0.25)
        q3 = _quantile(svals, 0.75)
        iqr = q3 - q1
        pref = f"{mu:.4g} ± {sd:.4g} (Mean±SD, n={n})" if normal else f"{med:.4g} [{q1:.4g}, {q3:.4g}] (Median[IQR], n={n})"
        return DescriptiveBlock(
            label=label,
            n=n,
            mean=round(mu, 6),
            sd=round(sd, 6),
            median=round(med, 6),
            q1=round(q1, 6),
            q3=round(q3, 6),
            iqr=round(iqr, 6),
            min_val=round(svals[0], 6) if n else 0.0,
            max_val=round(svals[-1], 6) if n else 0.0,
            preferred_summary=pref,
        )

    @staticmethod
    def _mad(vals: Sequence[float]) -> float:
        if not vals:
            return 0.0
        med = statistics.median(vals)
        return statistics.median([abs(v - med) for v in vals])

    @classmethod
    def _iqr_fence(cls, vals: Sequence[float]) -> tuple[float, float]:
        if len(vals) < 4:
            lo = min(vals) if vals else 0.0
            hi = max(vals) if vals else 0.0
            return lo, hi
        sv = sorted(vals)
        q1 = _quantile(sv, 0.25)
        q3 = _quantile(sv, 0.75)
        iqr = q3 - q1
        return q1 - cls.IQR_MULTIPLIER * iqr, q3 + cls.IQR_MULTIPLIER * iqr

    @staticmethod
    def _pct_dev(obs: float, ref: float) -> float:
        if abs(ref) <= 1.0e-12:
            return 0.0
        return round(100.0 * (obs - ref) / abs(ref), 2)

    def _summarize_trends(
        self,
        profiles: list[CurveProfile],
        sampl_list: list[SamplTuple],
        corpus: DecodedCorpus,
    ) -> dict[str, Any]:
        if profiles:
            dirs: dict[str, int] = {}
            for p in profiles:
                dirs[p.dominant_direction] = dirs.get(p.dominant_direction, 0) + 1
            dom_dir = max(dirs.items(), key=lambda kv: kv[1])[0]
            med_peak = round(statistics.median([p.max_val for p in profiles]), 4)
            med_auc = round(statistics.median([p.auc for p in profiles]), 4)
            med_first_slope = round(statistics.median([p.first_step_slope for p in profiles]), 4)
            med_ols_init = round(statistics.median([p.ols_initial_slope for p in profiles]), 4)
            med_infl = round(statistics.median([p.inflection_x for p in profiles]), 4)
            plateau_cnt = sum(1 for p in profiles if p.plateau_detected)
            sat_cnt = sum(1 for p in profiles if p.saturation_flag)
            return {
                "n_traces": len(profiles),
                "dominant_direction": dom_dir,
                "direction_counts": dirs,
                "median_peak": med_peak,
                "median_auc": med_auc,
                "median_first_step_slope": med_first_slope,
                "median_ols_initial_slope": med_ols_init,
                "median_inflection_x": med_infl,
                "plateau_traces": plateau_cnt,
                "saturated_traces": sat_cnt,
                "n_sampl_comparisons": len(sampl_list),
            }
        return {
            "n_traces": 0,
            "dominant_direction": "tabular_comparison_only" if sampl_list else "no_numeric_traces",
            "n_workbook_sheets": len(corpus.sheets),
            "n_primary_sheets": sum(1 for s in corpus.sheets if s.role == SheetRole.PRIMARY_NUMERIC),
            "n_metadata_sheets": sum(1 for s in corpus.sheets if s.role == SheetRole.METADATA_SPARSE),
            "n_sampl_comparisons": len(sampl_list),
        }
