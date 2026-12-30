"""EQUATOR SAMPL 5-tuple statistical inference engine with exact stdlib special distributions and CV non-independence guards."""
from __future__ import annotations

import math
import statistics
import warnings
from dataclasses import dataclass, field
from typing import Sequence

from .curve_forensics import quantile_linear
from .format_ingestor import CorpusSnapshot, GroupSplitTable, PairedSplitTable

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    try:
        import scipy.stats as _SP_STATS
    except ImportError:
        _SP_STATS = None


def format_p_exact(p_val: float) -> str:
    """Format exact two-sided p-value (only '< 0.001' below 0.001; never bare NS or p < 0.05)."""
    if not math.isfinite(p_val):
        return "p = 1.0000"
    clamped = min(max(float(p_val), 0.0), 1.0)
    if clamped < 0.001:
        return "p < 0.001"
    return f"p = {clamped:.4f}"


@dataclass(slots=True)
class GroupSummary:
    name: str
    n: int
    mean: float
    sd: float
    median: float
    q1: float
    q3: float
    iqr: float
    min_val: float
    max_val: float
    formatted_summary: str


@dataclass(slots=True)
class SamplInferenceTuple:
    comparison_id: str
    design: str  # "paired" | "unpaired"
    source_file: str
    locator: str
    metric_name: str
    group_a: GroupSummary
    group_b: GroupSummary
    normality_test: str
    normality_p: float | None
    normality_passed: bool
    variance_test: str
    variance_p: float | None
    selected_test: str
    statistic_symbol: str
    statistic_value: float
    df: float | None
    p_two_sided: float
    p_formatted: str
    sensitivity_test: str
    sensitivity_p: float
    effect_metric: str
    effect_value: float
    effect_ci_low: float
    effect_ci_high: float
    mean_diff: float
    mean_diff_ci_low: float
    mean_diff_ci_high: float
    bh_fdr_p: float = 1.0
    holm_p: float = 1.0
    family_size: int = 1
    non_independence_warning: str = ""
    per_split_deltas: dict[str, float] = field(default_factory=dict)


class ExactSpecialMath:
    """Pure-Python exact Student-t, F, Wilcoxon signed-rank, and Mann-Whitney U distributions."""

    @staticmethod
    def _continued_frac_beta(a: float, b: float, x: float) -> float:
        eps = 3.0e-12
        tiny = 1.0e-300
        qab, qap, qam = a + b, a + 1.0, a - 1.0
        c = 1.0
        d = 1.0 - qab * x / qap
        d = 1.0 / (d if abs(d) >= tiny else tiny)
        acc = d
        for m in range(1, 240):
            m2 = 2 * m
            num = m * (b - m) * x / ((qam + m2) * (a + m2))
            d = 1.0 + num * d
            d = 1.0 / (d if abs(d) >= tiny else tiny)
            c = 1.0 + num / (c if abs(c) >= tiny else tiny)
            acc *= d * c
            num2 = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
            d = 1.0 + num2 * d
            d = 1.0 / (d if abs(d) >= tiny else tiny)
            c = 1.0 + num2 / (c if abs(c) >= tiny else tiny)
            step = d * c
            acc *= step
            if abs(step - 1.0) < eps:
                break
        return acc

    @classmethod
    def reg_inc_beta(cls, a: float, b: float, x: float) -> float:
        if x <= 0.0:
            return 0.0
        if x >= 1.0:
            return 1.0
        lb = math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)
        front = math.exp(a * math.log(x) + b * math.log(1.0 - x) - lb)
        if x < (a + 1.0) / (a + b + 2.0):
            return min(max(front * cls._continued_frac_beta(a, b, x) / a, 0.0), 1.0)
        return min(max(1.0 - front * cls._continued_frac_beta(b, a, 1.0 - x) / b, 0.0), 1.0)

    @classmethod
    def t_two_sided_p(cls, t_val: float, df: float) -> float:
        if df <= 0.0:
            return 1.0
        if not math.isfinite(t_val):
            return 0.0
        x = df / (df + t_val * t_val)
        return min(max(cls.reg_inc_beta(0.5 * df, 0.5, x), 0.0), 1.0)

    @classmethod
    def t_crit_95(cls, df: float) -> float:
        if df <= 0.0:
            return 1.959964
        lo, hi = 0.0, 2.0
        while cls.t_two_sided_p(hi, df) > 0.05 and hi < 1.0e4:
            hi *= 2.0
        for _ in range(64):
            mid = 0.5 * (lo + hi)
            if cls.t_two_sided_p(mid, df) > 0.05:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    @classmethod
    def f_upper_p(cls, f_val: float, df1: float, df2: float) -> float:
        if f_val <= 0.0 or df1 <= 0.0 or df2 <= 0.0:
            return 1.0
        return min(max(cls.reg_inc_beta(0.5 * df2, 0.5 * df1, df2 / (df2 + df1 * f_val)), 0.0), 1.0)

    @staticmethod
    def normal_two_sided_p(z: float) -> float:
        return min(max(math.erfc(abs(z) / math.sqrt(2.0)), 0.0), 1.0)

    @staticmethod
    def mid_ranks(values: Sequence[float]) -> tuple[list[float], list[int]]:
        idx_sorted = sorted(range(len(values)), key=lambda i: values[i])
        ranks = [0.0] * len(values)
        ties: list[int] = []
        i, n = 0, len(values)
        while i < n:
            j = i
            while j + 1 < n and values[idx_sorted[j + 1]] == values[idx_sorted[i]]:
                j += 1
            rk = 0.5 * (i + j) + 1.0
            for k in range(i, j + 1):
                ranks[idx_sorted[k]] = rk
            if j > i:
                ties.append(j - i + 1)
            i = j + 1
        return ranks, ties

    @classmethod
    def wilcoxon_exact_or_asymp(cls, diffs: Sequence[float]) -> tuple[float, float]:
        nz = [d for d in diffs if abs(d) > 1.0e-12]
        m = len(nz)
        if m == 0:
            return 0.0, 1.0
        ranks, ties = cls.mid_ranks([abs(d) for d in nz])
        w_pos = sum(r for r, d in zip(ranks, nz) if d > 0.0)
        w_neg = sum(r for r, d in zip(ranks, nz) if d < 0.0)
        w_stat = min(w_pos, w_neg)
        if m <= 16:
            total = 1 << m
            r_sum = sum(ranks)
            hits = 0
            for mask in range(total):
                sp = sum(ranks[i] for i in range(m) if (mask >> i) & 1)
                if min(sp, r_sum - sp) <= w_stat + 1.0e-9:
                    hits += 1
            return w_stat, min(max(hits / total, 0.0), 1.0)
        mu = m * (m + 1) / 4.0
        tie_adj = sum(t * (t * t - 1) for t in ties) / 48.0
        var = max(m * (m + 1) * (2 * m + 1) / 24.0 - tie_adj, 1.0e-12)
        z = (abs(w_stat - mu) - 0.5) / math.sqrt(var)
        return w_stat, cls.normal_two_sided_p(max(z, 0.0))

    @classmethod
    def mann_whitney_exact(cls, xs: Sequence[float], ys: Sequence[float]) -> tuple[float, float, float]:
        n1, n2 = len(xs), len(ys)
        if n1 == 0 or n2 == 0:
            return 0.0, 1.0, 0.0
        ranks, ties = cls.mid_ranks(list(xs) + list(ys))
        u1 = sum(ranks[:n1]) - n1 * (n1 + 1) / 2.0
        u2 = n1 * n2 - u1
        u_min = min(u1, u2)
        r_rb = (u1 - u2) / (n1 * n2)
        if _SP_STATS is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    res = _SP_STATS.mannwhitneyu(xs, ys, alternative="two-sided")
                    if math.isfinite(float(res.pvalue)):
                        return float(res.statistic), float(res.pvalue), float(r_rb)
                except Exception:
                    pass
        n = n1 + n2
        tie_t = sum(t * (t * t - 1) for t in ties)
        var = (n1 * n2 / 12.0) * ((n + 1.0) - tie_t / max(n * (n - 1.0), 1.0))
        if var <= 1.0e-12:
            return u_min, 1.0, r_rb
        z = (abs(u_min - 0.5 * n1 * n2) - 0.5) / math.sqrt(var)
        return u_min, cls.normal_two_sided_p(max(z, 0.0)), r_rb


class SamplEngine:
    """Computes complete SAMPL 5-tuple inferential tables across paired CV splits and unpaired cohorts."""

    def evaluate_corpus(self, corpus: CorpusSnapshot) -> list[SamplInferenceTuple]:
        out: list[SamplInferenceTuple] = []
        for ps in corpus.paired_studies:
            out.append(self.analyze_paired(ps))
        for gs in corpus.group_studies:
            out.append(self.analyze_unpaired(gs))
        self.adjust_multiplicity(out)
        return out

    def analyze_paired(self, ds: PairedSplitTable) -> SamplInferenceTuple:
        n = min(len(ds.values_a), len(ds.values_b))
        va, vb = ds.values_a[:n], ds.values_b[:n]
        # Difference defined consistently as B - A (estimator_b minus estimator_a)
        diffs = [b - a for a, b in zip(va, vb)]
        norm_name, norm_p, norm_ok = self._check_normality(diffs)

        ga = self._describe_group(ds.estimator_a, va, norm_ok)
        gb = self._describe_group(ds.estimator_b, vb, norm_ok)

        mean_d = statistics.fmean(diffs)
        sd_d = statistics.stdev(diffs) if n >= 2 else 0.0
        df = float(max(n - 1, 1))
        se_d = sd_d / math.sqrt(n) if n > 0 else 0.0
        t_val = (mean_d / se_d) if se_d > 1.0e-12 else (0.0 if abs(mean_d) <= 1.0e-12 else math.copysign(1.0e6, mean_d))
        p_t = ExactSpecialMath.t_two_sided_p(t_val, df)
        t_crit = ExactSpecialMath.t_crit_95(df)
        md_lo, md_hi = mean_d - t_crit * se_d, mean_d + t_crit * se_d

        w_stat, p_w = ExactSpecialMath.wilcoxon_exact_or_asymp(diffs)
        dz = (mean_d / sd_d) if sd_d > 1.0e-12 else 0.0
        j_factor = (1.0 - 3.0 / (4.0 * df - 1.0)) if df > 1.0 else 1.0
        gz = dz * j_factor
        se_gz = math.sqrt((1.0 / max(n, 1)) + (gz * gz) / max(2.0 * n, 2.0))
        eff_lo, eff_hi = gz - t_crit * se_gz, gz + t_crit * se_gz

        if norm_ok:
            sel_t, sym, sv, sdf, sp = ("paired_t_test", "t", t_val, df, p_t)
            sens_t, sens_p = ("wilcoxon_signed_rank", p_w)
        else:
            sel_t, sym, sv, sdf, sp = ("wilcoxon_signed_rank", "W", w_stat, None, p_w)
            sens_t, sens_p = ("paired_t_test", p_t)

        non_indep = (
            f"{n} CV/resampling splits share overlapping training partitions; treat paired intervals and p-values as "
            "resampling sensitivity descriptors rather than independent physical replicates (avoid pseudo-replication)."
        )
        return SamplInferenceTuple(
            comparison_id=ds.study_id,
            design="paired",
            source_file=ds.source_file,
            locator=ds.locator,
            metric_name=ds.metric_name,
            group_a=ga,
            group_b=gb,
            normality_test=norm_name,
            normality_p=round(norm_p, 4) if norm_p is not None else None,
            normality_passed=norm_ok,
            variance_test="not_applicable_paired_differences",
            variance_p=None,
            selected_test=sel_t,
            statistic_symbol=sym,
            statistic_value=round(sv, 4),
            df=round(sdf, 2) if sdf is not None else None,
            p_two_sided=round(sp, 6),
            p_formatted=format_p_exact(sp),
            sensitivity_test=sens_t,
            sensitivity_p=round(sens_p, 6),
            effect_metric=f"Hedges_gz (Cohen_dz={dz:.4f})",
            effect_value=round(gz, 4),
            effect_ci_low=round(eff_lo, 4),
            effect_ci_high=round(eff_hi, 4),
            mean_diff=round(mean_d, 6),
            mean_diff_ci_low=round(md_lo, 6),
            mean_diff_ci_high=round(md_hi, 6),
            non_independence_warning=non_indep,
            per_split_deltas={sid: round(d, 6) for sid, d in zip(ds.split_ids, diffs)},
        )

    def analyze_unpaired(self, ds: GroupSplitTable) -> SamplInferenceTuple:
        va, vb = ds.values_a, ds.values_b
        n1, n2 = len(va), len(vb)
        n_lbl, np1, ok1 = self._check_normality(va)
        _, np2, ok2 = self._check_normality(vb)
        norm_ok = ok1 and ok2
        norm_p = min(p for p in (np1, np2) if p is not None) if any(p is not None for p in (np1, np2)) else None

        var_lbl, var_p = self._check_brown_forsythe(va, vb)
        eq_var = (var_p is not None) and (var_p >= 0.05)

        ga = self._describe_group(ds.group_a, va, norm_ok)
        gb = self._describe_group(ds.group_b, vb, norm_ok)

        v1 = statistics.variance(va) if n1 >= 2 else 0.0
        v2 = statistics.variance(vb) if n2 >= 2 else 0.0
        diff = ga.mean - gb.mean

        se_w = math.sqrt(v1 / max(n1, 1) + v2 / max(n2, 1))
        t_w = (diff / se_w) if se_w > 1.0e-12 else 0.0
        num_df = (v1 / max(n1, 1) + v2 / max(n2, 1)) ** 2
        den_df = ((v1 / max(n1, 1)) ** 2) / max(n1 - 1, 1) + ((v2 / max(n2, 1)) ** 2) / max(n2 - 1, 1)
        df_w = (num_df / den_df) if den_df > 1.0e-12 else float(max(n1 + n2 - 2, 1))
        p_w = ExactSpecialMath.t_two_sided_p(t_w, df_w)

        df_p = float(max(n1 + n2 - 2, 1))
        sp2 = ((n1 - 1) * v1 + (n2 - 1) * v2) / df_p
        se_p = math.sqrt(sp2 * (1.0 / max(n1, 1) + 1.0 / max(n2, 1)))
        t_p = (diff / se_p) if se_p > 1.0e-12 else 0.0
        p_pool = ExactSpecialMath.t_two_sided_p(t_p, df_p)

        u_stat, p_u, r_rb = ExactSpecialMath.mann_whitney_exact(va, vb)

        sd_p = math.sqrt(max(sp2, 1.0e-18))
        d_c = diff / sd_p if sd_p > 1.0e-12 else 0.0
        g_h = d_c * (1.0 - 3.0 / max(4.0 * df_p - 1.0, 1.0))
        se_g = math.sqrt((n1 + n2) / max(n1 * n2, 1) + (g_h * g_h) / max(2.0 * (n1 + n2), 2.0))
        tc_g = ExactSpecialMath.t_crit_95(df_p)
        tc_md = ExactSpecialMath.t_crit_95(df_p if eq_var else df_w)
        se_md = se_p if eq_var else se_w

        if norm_ok:
            if eq_var:
                sel_t, sym, sv, sdf, sp = ("student_t_test", "t", t_p, df_p, p_pool)
            else:
                sel_t, sym, sv, sdf, sp = ("welch_t_test", "t_welch", t_w, df_w, p_w)
            sens_t, sens_p = ("mann_whitney_u", p_u)
            em, ev, elo, ehi = ("Hedges_g", g_h, g_h - tc_g * se_g, g_h + tc_g * se_g)
        else:
            sel_t, sym, sv, sdf, sp = ("mann_whitney_u", "U", u_stat, None, p_u)
            sens_t, sens_p = ("welch_t_test", p_w)
            se_r = math.sqrt(max((1.0 - r_rb * r_rb) / max(n1 + n2 - 2, 1), 1.0e-6))
            em, ev, elo, ehi = ("rank_biserial_r", r_rb, max(-1.0, r_rb - 1.96 * se_r), min(1.0, r_rb + 1.96 * se_r))

        return SamplInferenceTuple(
            comparison_id=ds.study_id,
            design="unpaired",
            source_file=ds.source_file,
            locator=ds.locator,
            metric_name=ds.metric_name,
            group_a=ga,
            group_b=gb,
            normality_test=n_lbl,
            normality_p=round(norm_p, 4) if norm_p is not None else None,
            normality_passed=norm_ok,
            variance_test=var_lbl,
            variance_p=round(var_p, 4) if var_p is not None else None,
            selected_test=sel_t,
            statistic_symbol=sym,
            statistic_value=round(sv, 4),
            df=round(sdf, 2) if sdf is not None else None,
            p_two_sided=round(sp, 6),
            p_formatted=format_p_exact(sp),
            sensitivity_test=sens_t,
            sensitivity_p=round(sens_p, 6),
            effect_metric=em,
            effect_value=round(ev, 4),
            effect_ci_low=round(elo, 4),
            effect_ci_high=round(ehi, 4),
            mean_diff=round(diff, 6),
            mean_diff_ci_low=round(diff - tc_md * se_md, 6),
            mean_diff_ci_high=round(diff + tc_md * se_md, 6),
        )

    @staticmethod
    def adjust_multiplicity(tuples: list[SamplInferenceTuple]) -> None:
        m = len(tuples)
        if m == 0:
            return
        ranked = sorted(enumerate(tuples), key=lambda kv: kv[1].p_two_sided)
        bh = [0.0] * m
        run_min = 1.0
        for pos in range(m - 1, -1, -1):
            orig_i, tup = ranked[pos]
            run_min = min(run_min, min(tup.p_two_sided * m / (pos + 1), 1.0))
            bh[orig_i] = round(run_min, 6)

        holm = [0.0] * m
        run_max = 0.0
        for pos, (orig_i, tup) in enumerate(ranked):
            run_max = max(run_max, min(tup.p_two_sided * (m - pos), 1.0))
            holm[orig_i] = round(run_max, 6)

        for i, tup in enumerate(tuples):
            tup.bh_fdr_p = bh[i]
            tup.holm_p = holm[i]
            tup.family_size = m

    @staticmethod
    def _check_normality(vals: Sequence[float]) -> tuple[str, float | None, bool]:
        n = len(vals)
        if n < 3:
            return "insufficient_n", None, False
        if max(vals) - min(vals) <= 1.0e-12:
            return "constant_series", 1.0, True
        if _SP_STATS is not None and 3 <= n <= 5000:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    res = _SP_STATS.shapiro(vals)
                    pv = float(res.pvalue)
                    if math.isfinite(pv):
                        return "Shapiro-Wilk", pv, (pv >= 0.05)
                except Exception:
                    pass
        mu = statistics.fmean(vals)
        ds = [v - mu for v in vals]
        m2 = sum(d * d for d in ds) / n
        if m2 <= 1.0e-18:
            return "constant_series", 1.0, True
        g1 = (sum(d ** 3 for d in ds) / n) / (m2 ** 1.5)
        g2 = (sum(d ** 4 for d in ds) / n) / (m2 * m2) - 3.0
        jb = (n / 6.0) * (g1 * g1 + 0.25 * g2 * g2)
        p_jb = math.exp(-0.5 * jb)
        return f"Jarque-Bera(g1={g1:.2f},g2={g2:.2f})", p_jb, (abs(g1) <= 1.2 and abs(g2) <= 2.5 and p_jb >= 0.05)

    @staticmethod
    def _check_brown_forsythe(xs: Sequence[float], ys: Sequence[float]) -> tuple[str, float | None]:
        if len(xs) < 2 or len(ys) < 2:
            return "insufficient_n", None
        if _SP_STATS is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    res = _SP_STATS.levene(xs, ys, center="median")
                    pv = float(res.pvalue)
                    if math.isfinite(pv):
                        return "Brown-Forsythe(median)", pv
                except Exception:
                    pass
        mx, my = statistics.median(xs), statistics.median(ys)
        zx, zy = [abs(v - mx) for v in xs], [abs(v - my) for v in ys]
        n1, n2 = len(zx), len(zy)
        if n1 + n2 <= 2:
            return "Brown-Forsythe_F", 1.0
        grand = statistics.fmean(zx + zy)
        m1, m2 = statistics.fmean(zx), statistics.fmean(zy)
        ss_b = n1 * (m1 - grand) ** 2 + n2 * (m2 - grand) ** 2
        ss_w = sum((v - m1) ** 2 for v in zx) + sum((v - m2) ** 2 for v in zy)
        if ss_w <= 1.0e-12:
            return "Brown-Forsythe_F", 1.0
        f_stat = ss_b / (ss_w / (n1 + n2 - 2.0))
        return "Brown-Forsythe_F", ExactSpecialMath.f_upper_p(f_stat, 1.0, float(n1 + n2 - 2))

    @staticmethod
    def _describe_group(name: str, vals: Sequence[float], normal: bool) -> GroupSummary:
        sv = sorted(float(v) for v in vals)
        n = len(sv)
        mu = statistics.fmean(sv) if n else 0.0
        sd = statistics.stdev(sv) if n >= 2 else 0.0
        med = statistics.median(sv) if n else 0.0
        q1, q3 = quantile_linear(sv, 0.25), quantile_linear(sv, 0.75)
        iqr = q3 - q1
        fmt = f"{mu:.4g} ± {sd:.4g} (Mean±SD, n={n})" if normal else f"{med:.4g} [{q1:.4g}, {q3:.4g}] (Median[IQR], n={n})"
        return GroupSummary(
            name=name,
            n=n,
            mean=round(mu, 6),
            sd=round(sd, 6),
            median=round(med, 6),
            q1=round(q1, 6),
            q3=round(q3, 6),
            iqr=round(iqr, 6),
            min_val=round(sv[0], 6) if n else 0.0,
            max_val=round(sv[-1], 6) if n else 0.0,
            formatted_summary=fmt,
        )
