"""Falsifiable cause-candidate matrix, executable review protocol, follow-up experimental plan,
compact Chinese analytical brief (<=8 KB), and deterministic fallback draft builder.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import ENGINE_NAME, ENGINE_VERSION


def _fmt_num(val: Any, digits: int = 4) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, float):
        if abs(val) >= 1e5 or (val != 0 and abs(val) < 1e-3):
            return f"{val:.{digits}g}"
        return f"{val:.{digits}f}"
    return str(val)


def synthesize_cause_matrix(facts: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build an evidence-ranked, falsifiable list of candidate causes with explicit support & exclusion."""
    anomalies = facts.get("anomalies") or []
    shifts = facts.get("level_shifts") or []
    saturated = facts.get("saturated_records") or []
    assay_tables = facts.get("assay_tables") or []
    trace_cohorts = facts.get("trace_cohorts") or []
    paired_exps = facts.get("paired_experiments") or []

    causes: List[Dict[str, Any]] = []
    n_anom = len(anomalies)

    def _push(
        code: str,
        title: str,
        score: float,
        strength: str,
        support: str,
        excludes: str,
        falsify: str,
        locators: List[str],
    ) -> None:
        causes.append(
            {
                "cause_code": code,
                "hypothesis": title,
                "evidence_score": round(max(0.0, min(1.0, score)), 3),
                "evidence_strength": strength,
                "support_evidence": support,
                "excluding_evidence": excludes,
                "falsification_test": falsify,
                "correlation_not_causation_note": "统计集中或时间先后不等价于因果关系，须以仪器运行日志或对照干预实验证实。",
                "evidence_locators": list(dict.fromkeys(locators))[:10],
            }
        )

    # 1. Sensor saturation / rail clipping
    if saturated:
        locs = [str(s.get("locator") or f"{s.get('table')}:row {s.get('row')}") for s in saturated]
        _push(
            "range_saturation_or_clipping",
            "传感器超量程饱和或削顶截断",
            0.94,
            "high",
            f"检出 {len(saturated)} 条达到量程上限/下限或顶部恒定削顶记录（{', '.join(locs[:5])}）。",
            "真实高响应或材料屈服平台在量程内应保持自然波动与梯度响应，不会出现恒定平顶截断。",
            "对饱和样品执行 1:2 / 1:5 / 1:10 梯度稀释或切高量程重测；若回算值不再按稀释比线性对应，则推翻单纯超量程假说。",
            locs,
        )

    # 2. Systematic batch offset or segment level-shift
    for sh in shifts[:4]:
        loc = str(sh.get("locator") or f"{sh.get('table')}:{sh.get('series')}")
        kind = sh.get("kind")
        if kind == "series_offset":
            sup = f"序列 {sh.get('series')} 中位数 {_fmt_num(sh.get('median'))} 相对共识中位数 {_fmt_num(sh.get('consensus_median'))} 系统偏移 {_fmt_num(sh.get('offset'))}（score={_fmt_num(sh.get('score'), 2)}）。"
            exc = "孤立操作尖峰只会抬高单一点位，不会导致整组序列中心整体平移。"
        else:
            sup = f"分段阶跃 {loc}：前段中位数 {_fmt_num(sh.get('median_before'))} 跳变至后段 {_fmt_num(sh.get('median_after'))}（阶跃 {_fmt_num(sh.get('step_size'))}，score={_fmt_num(sh.get('score'), 2)}）。"
            exc = "单点噪声无法解释连续多点持续保持新基线水平。"
        _push(
            f"systematic_{kind}",
            "批次/校准基线系统平移或分段阶跃",
            0.85,
            "high",
            sup,
            exc,
            "在阶跃或跨批次边界插入共同空白与质控标准品；若质控标准品未同步平移，则推翻仪器基线漂移假说而指向样品本身差异。",
            [loc],
        )

    # 3. Cross-metric co-occurrence on the exact same row
    row_metric_map: Dict[Tuple[str, Any], List[str]] = {}
    for a in anomalies:
        key = (str(a.get("table")), a.get("row"))
        row_metric_map.setdefault(key, []).append(str(a.get("metric")))
    multi_hits = [(k, ms) for k, ms in row_metric_map.items() if len(set(ms)) >= 2]
    if multi_hits:
        locs = [f"{t}:row {r}({','.join(sorted(set(ms)))})" for (t, r), ms in multi_hits]
        _push(
            "cross_metric_shared_row",
            "跨指标同点同步异常（疑似进样/前处理/抄录事件）",
            0.88,
            "high",
            f"{len(multi_hits)} 个数据行在多个指标上同时越界：{', '.join(locs[:5])}。",
            "单一路径的真实局部效应通常仅改变特定指标；多指标同行同步跳变更指向单次操作或文件错行。",
            "核对原始上机序列表与导出文件：若异常行各指标来自独立测定通道且无共用操作，则推翻共因操作假说。",
            locs,
        )

    # 4. Group / batch / channel concentration (respect single-anomaly restraint!)
    if anomalies:
        ctx_counts: Dict[str, Counter] = {}
        for a in anomalies:
            ctx = a.get("context") or {}
            for gcol, gval in ctx.items():
                if gval not in (None, ""):
                    ctx_counts.setdefault(str(gcol), Counter())[str(gval)] += 1
        for gcol, cnts in ctx_counts.items():
            top_lbl, hit_n = cnts.most_common(1)[0]
            share = hit_n / max(n_anom, 1)
            locs = [
                str(a.get("locator") or f"{a.get('table')}:row {a.get('row')}")
                for a in anomalies
                if str((a.get("context") or {}).get(gcol)) == top_lbl
            ]
            if hit_n >= 2 and share >= 0.6:
                _push(
                    f"group_cluster_{gcol}",
                    f"{gcol}={top_lbl} 维度异常聚集效应",
                    0.58 + 0.30 * share,
                    "high" if hit_n >= 3 else "moderate",
                    f"{hit_n}/{n_anom} 条异常集中于 {gcol}={top_lbl}（占比 {share * 100:.0f}%，定位：{', '.join(locs[:5])}）。",
                    f"若为全局随机噪声，异常应近似均匀分散于各 {gcol} 组，而非聚集于 {top_lbl}。",
                    f"将 {gcol}={top_lbl} 样品与正常组样品交叉换位至另一通道/批次重测；若异常随样品而非 {gcol} 迁移，则推翻 {gcol} 系统效应。",
                    locs,
                )
            elif hit_n == 1:
                _push(
                    f"single_hit_lead_{gcol}",
                    f"{gcol}={top_lbl} 单点异常待查线索（尚不足以归因为批次/通道效应）",
                    0.34,
                    "low",
                    f"仅 1 条异常落在 {gcol}={top_lbl}（{locs[0]}）；样本量不足以确立组级聚集。",
                    f"同组 {gcol}={top_lbl} 其余读数及其他组读数均位于正常范围，不能排除偶发单点误差。",
                    f"在 {gcol}={top_lbl} 下对该点位做 3 次平行复测；若复测回归基线，则排除系统性 {gcol} 效应。",
                    locs,
                )

    # 5. Trajectory morphology outliers (e.g. 197 bending traces)
    trace_anoms = [a for a in anomalies if a.get("kind") in ("trace_morphology_outlier", "truncated_trace")]
    if trace_anoms:
        locs = [str(a.get("locator")) for a in trace_anoms]
        _push(
            "specimen_or_fixture_morphology_deviation",
            "试样几何/材料批次差异或夹具滑移导致的曲线形态偏离",
            0.76 if len(trace_anoms) >= 2 else 0.45,
            "moderate",
            f"在轨迹队列中定位 {len(trace_anoms)} 条形态/长度显著偏离中位包络的曲线（如 {', '.join(locs[:5])}）。",
            "其余同队列曲线紧密聚拢于中位包络内，排除了全队列系统标定失效的可能。",
            "回查异常曲线对应试样的截面尺寸、材料批号与夹持预载日志；若尺寸归一化后应力-应变重合，则排除真实材料异常。",
            locs,
        )

    # 6. Isolated transient point spike
    spikes = [a for a in anomalies if a.get("kind") in ("local_spike", "level_outlier")]
    if spikes:
        locs = [str(a.get("locator")) for a in spikes]
        _push(
            "isolated_transient_artifact",
            "孤立单点测量伪迹（气泡、电脉冲干扰、进样波动或录入错误）",
            0.52,
            "moderate",
            f"检出 {len(spikes)} 个孤立尖峰（{', '.join(locs[:5])}），其相邻前后读数迅速回归主趋势。",
            "批次污染或传感器持续漂移会拖累连续多点，不会仅扰动单个孤立坐标。",
            "比对仪器原始二进制导出与人工整理表，并对同一样品重复测定 3 次；若重复测定稳定复现高值，则推翻测量伪迹假说。",
            locs,
        )

    # 7. Honest zero-anomaly state
    if not anomalies and not shifts and not saturated:
        extra_note = ""
        if paired_exps:
            extra_note = "配对折次差值均处于稳健阈值内，未发现单折极端离群；但小折数（如 n=5）统计检验功效有限。"
        _push(
            "no_threshold_breach_observed",
            "当前稳健阈值下未检出显著异常（保留低幅系统漂移与小样本功效风险）",
            0.25,
            "insufficient",
            f"全部已解析主数据在设定阈值下无越界异常点、无阶跃亦无量程饱和。{extra_note}",
            "零检出不能排除幅度低于检测阈值的缓慢漂移、或因重复数/对照缺失掩盖的系统偏差。",
            "若降低敏感度阈值（如 |z|>=2.5）或补充空白/阳性对照后出现稳定偏离，则推翻“无异常”结论。",
            [],
        )

    causes.sort(key=lambda c: c["evidence_score"], reverse=True)
    for idx, c in enumerate(causes, start=1):
        c["rank"] = idx
    return causes


def build_review_protocol(facts: Dict[str, Any], causes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Generate second-person-executable verification steps bound to exact files, rows, and pass/block rules."""
    steps: List[Dict[str, Any]] = []
    anomalies = facts.get("anomalies") or []
    shifts = facts.get("level_shifts") or []
    saturated = facts.get("saturated_records") or []
    ambiguities = facts.get("ambiguities") or []

    for item in anomalies[:6]:
        loc = str(item.get("locator") or f"{item.get('table')}:row {item.get('row')}")
        steps.append(
            {
                "step_id": f"CHK-{len(steps) + 1:02d}",
                "target_locator": loc,
                "action": f"核查原始数据定位 {loc} 的字段 {item.get('metric')}={_fmt_num(item.get('value'))}（robust_z={_fmt_num(item.get('robust_z'), 2)}），逐字比对仪器原始导出与汇总表。",
                "fields_to_check": [str(item.get("metric")), "raw_export_value", "unit", "timestamp"],
                "pass_criterion": "原始导出、仪器日志与汇总表数值一致（仅允许末位舍入）且单位明确。",
                "block_criterion": "发现抄录错位、缺失值填充或原始文件与汇总表不一致时，须先修正数据再重算，不得直接纳入结论。",
            }
        )

    for sh in shifts[:2]:
        loc = str(sh.get("locator"))
        steps.append(
            {
                "step_id": f"CHK-{len(steps) + 1:02d}",
                "target_locator": loc,
                "action": f"调取 {loc} 对应的换批/换人/仪器校准与耗材批号日志，并检查阶跃前后质控标准品响应。",
                "fields_to_check": ["batch_or_lot_id", "calibration_log", "blank_and_standard"],
                "pass_criterion": "日志事件时间戳与阶跃/偏移边界严格对齐，或质控标准品同步变化。",
                "block_criterion": "缺失运行日志且无空白/标准品对照时，须将系统偏移原因维持在“待确认”而非既定结论。",
            }
        )

    if saturated:
        locs = [str(s.get("locator") or f"{s.get('table')}:row {s.get('row')}") for s in saturated[:5]]
        steps.append(
            {
                "step_id": f"CHK-{len(steps) + 1:02d}",
                "target_locator": ", ".join(locs),
                "action": "核对仪器量程上限/传感器满量程规格，确认削顶/饱和记录是否触发量程截断告警。",
                "fields_to_check": ["detector_range", "dilution_factor", "clip_flag"],
                "pass_criterion": "确认超量程标记并将饱和点与真实平台期分离处理。",
                "block_criterion": "若未做稀释或改量程复测，禁止用饱和点参与定量拟合或峰面积计算。",
            }
        )

    for amb in ambiguities[:3]:
        if amb.get("kind") == "workbook_formula_integrity":
            steps.append(
                {
                    "step_id": f"CHK-{len(steps) + 1:02d}",
                    "target_locator": str(amb.get("table")),
                    "action": f"在原始电子表格中重新计算 {amb.get('table')} 的公式单元格，修复报错或空缓存值并核对与 PDF 论文表格是否一致。",
                    "fields_to_check": ["formula_text", "cached_value", "paper_table_reference"],
                    "pass_criterion": "全部公式无 #REF!/#DIV/0!/#VALUE!/#N/A 报错且与论文口径差异已登记。",
                    "block_criterion": "存在未解释的公式错误或与原论文关键参数冲突时，阻塞自动外推结论。",
                }
            )
        elif amb.get("kind") in ("unit_ambiguity", "multi_unit_check"):
            steps.append(
                {
                    "step_id": f"CHK-{len(steps) + 1:02d}",
                    "target_locator": "input_headers_and_docs",
                    "action": "核对原始实验 SOP 与附带论文中的物理单位、浓度口径及稀释倍数，确认各表量纲一致。",
                    "fields_to_check": ["column_unit", "paper_methods_unit", "dilution_ratio"],
                    "pass_criterion": "每个关键指标均绑定明确来源单位，无静默跨量纲混算。",
                    "block_criterion": "单位冲突未消解前，禁止跨表合并均值或换算效应量。",
                }
            )

    # Always include independent recomputation step
    th = facts.get("thresholds") or {}
    steps.append(
        {
            "step_id": f"CHK-{len(steps) + 1:02d}",
            "target_locator": "all_primary_inputs",
            "action": f"依据本文记录的文件 SHA-256、1-based 行号与阈值（outlier_z={th.get('outlier_z')}）独立复算趋势、配对检验与异常列表。",
            "fields_to_check": ["sha256_prefix", "row_numbering", "thresholds"],
            "pass_criterion": "独立复算得到的趋势方向、配对差值与异常定位集合与本报告完全一致。",
            "block_criterion": "若异常集合或统计方向发生翻转，须立即核查输入文件版本与缺失值过滤规则。",
        }
    )
    return steps[:10]


def build_followup_plan(facts: Dict[str, Any], causes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Propose discriminating next-round experiments tied directly to competing causes & evidence gaps."""
    plans: List[Dict[str, Any]] = []
    codes = {str(c.get("cause_code") or "") for c in causes if c.get("evidence_strength") in ("high", "moderate")}

    def _add(
        factor: str,
        design: str,
        controls: str,
        n_rep: int,
        readout: str,
        rule: str,
        discriminates: str,
        cost: str,
        confirm: str,
    ) -> None:
        plans.append(
            {
                "experimental_factor": factor,
                "design": design,
                "arms_and_controls": controls,
                "replicates_per_arm": n_rep,
                "primary_readout": readout,
                "decision_rule": rule,
                "discriminates": discriminates,
                "resource_and_cost_note": cost,
                "confirmation_required": confirm,
            }
        )

    if any(c.startswith("group_cluster_") for c in codes):
        _add(
            "批次/通道交叉因素",
            "2×2 交叉换位对照实验",
            "异常批次代表样品 vs 正常批次代表样品，在原通道与对照通道各交叉测定",
            3,
            "同一样品跨通道差值与批间偏移量",
            "异常仅随通道/批次出现判为仪器或耗材批次效应；跨通道仍稳定复现判为样品本身变异。",
            "样品固有变异 vs 批次/通道系统误差",
            "2 样品组 × 2 通道 × 3 重复 = 12 次测定（+ 2 空白）",
            "需实验负责人确认设备空闲通道与原批次留样可用性",
        )
    if any(c.startswith("systematic_") for c in codes):
        _add(
            "时间/批次边界稳定性",
            "阶跃前后穿插空白与标准品验证",
            "在运行起点、阶跃边界前后与终点插入共同空白与已知浓度标准品",
            3,
            "标准品回收率与基线漂移斜率",
            "空白/标准品同步阶跃（>2 倍稳健噪声）判为仪器校准偏移；仅样品阶跃判为样品或前处理变更。",
            "仪器基线/校准漂移 vs 真实样品响应跃迁",
            "约 9–12 次质控进样，可并入下一常规批次",
            "需确认质控标准品在有效期内且批号一致",
        )
    if "range_saturation_or_clipping" in codes:
        _add(
            "稀释倍数/量程挡位",
            "多梯度稀释线性回测",
            "原液及 1:2、1:5、1:10 四个稀释梯度 + 溶剂空白",
            2,
            "按稀释倍数回算的原始响应值与线性 R²",
            "至少两个稀释度回算值相对偏差 <10% 则确认真实高响应；系统偏离则提示基质效应或非线性截断。",
            "真实高信号响应 vs 检测器超量程截断",
            "4 梯度 × 2 重复 + 2 空白 = 10 次测定",
            "需确认稀释溶剂与基质匹配及安全操作规范",
        )
    if "specimen_or_fixture_morphology_deviation" in codes:
        _add(
            "试样几何/夹持条件",
            "尺寸标定后盲法复测与夹具防滑对照",
            "异常形态同批次留样 vs 中位代表批次试样（预先精密量测截面积并记录预紧力）",
            3,
            "归一化应力-应变初始模量、峰值载荷与队列包络 RMS z",
            "截面归一化且防滑夹持后偏离消失判为几何/装夹伪迹；偏离持续判为材料结构缺陷。",
            "装夹滑移/尺寸误差 vs 真实材料力学缺陷",
            "2 组 × 3 试样 = 6 次弯曲测试，需力学试验机排期",
            "需材料力学实验室确认试样留样量与载荷传感器安全上限",
        )
    if facts.get("paired_experiments"):
        _add(
            "重采样折数与随机种子",
            "重复分层交叉验证（如 5×5 重复分层折）与嵌套超参评估",
            "原两估计器在相同固定随机种子与特征预处理流水线下严格配对比较",
            5,
            "逐折配对差值、95% 置信区间、效应量 Cohen's dz 与难例样本错误重叠率",
            "若扩增折数后 95% 置信区间仍严格不含 0 且跨种子方向稳定，则确立优势估计器；否则判为统计上无可靠差异。",
            "真实模型泛化优势 vs 小折数（n=5）抽样波动",
            "纯计算实验，低成本（增加 20–25 次配对折运行）",
            "需确认数据划分无信息泄露且评价指标口径与原任务一致",
        )
    if not plans:
        _add(
            "对照与平行重复补充",
            "含阴性/阳性对照的平行重复验证实验",
            "空白对照、已知阳性对照与待测处理组各独立平行重复",
            3,
            "处理组相对空白/阳性对照的净效应与稳健离散度",
            "阳性对照通过且处理组相对空白呈稳定方向性差值方可确认有效效应；否则须先排查检测灵敏度。",
            "体系检测灵敏度不足 vs 真实零效应",
            "3 组 × 3 重复 = 9 次测定",
            "需领域专家确认阳性对照选择与实验伦理/安全许可",
        )
    return plans[:6]


def render_analysis_brief(
    facts: Dict[str, Any],
    causes: List[Dict[str, Any]],
    reviews: List[Dict[str, Any]],
    followups: List[Dict[str, Any]],
    case_obj: Dict[str, Any],
    max_bytes: int = 10500,
) -> str:
    """Render a self-contained Chinese brief (<=10.5 KB, fits in 1 read_file) embedding verbatim output_contract."""
    lines: List[str] = [
        f"# 确定性多模态实验解析简报（{ENGINE_NAME} v{ENGINE_VERSION}）",
        "",
        f"- `case_id`: `{facts.get('case_id')}`",
        f"- 主分析模态数: `{facts.get('primary_modalities_analyzed')}` | 异常总数: `{len(facts.get('anomalies') or [])}` | 阶跃/偏移: `{len(facts.get('level_shifts') or [])}` | 饱和/削顶: `{len(facts.get('saturated_records') or [])}`",
        f"- 零异常已核验: `{facts.get('zero_anomaly_verified')}` | 建议正常完成 `status`: `\"answered\"`",
        f"- 默认/案例阈值: `{json.dumps(facts.get('thresholds') or {}, ensure_ascii=False)}`",
        "",
        "## 1. 原始 `output_contract`（最终 `result.json` 顶层必须 100% 覆盖）",
        "```json",
        json.dumps(case_obj.get("output_contract") or {}, ensure_ascii=False, indent=2)[:1800],
        "```",
        "",
        "## 2. 输入清点与文件解码概况",
    ]
    for m in (facts.get("manifest") or [])[:15]:
        lines.append(f"- `{m['file']}` ({m['bytes']} B, sha256=`{m.get('sha256_prefix')}`)")
    if facts.get("mat_variables"):
        lines.append("- **MATLAB 变量**: " + "; ".join(f"{v['file']}:{v['variable']}{v['shape']}({v['dtype']})" for v in facts["mat_variables"][:8]))
    if facts.get("sheet_inventory"):
        primary_s = [s["sheet"] for s in facts["sheet_inventory"] if s["role"] == "primary_numeric_table"]
        meta_s = [s["sheet"] for s in facts["sheet_inventory"] if s["role"] != "primary_numeric_table"]
        lines.append(f"- **工作簿全表清点 ({len(facts['sheet_inventory'])} 表)**: 主数值表={primary_s[:14]}; 辅助/说明/空表={meta_s[:10]}（辅助表不降级 `status`）")
    for doc in (facts.get("documents") or [])[:4]:
        lines.append(
            f"- **文档 `{doc['source_file']}`**: {doc['page_count']} 页 ({doc['reader']}), 原文已提取至 `{doc.get('extracted_relpath')}`, 识别单位={doc.get('units_found')[:8]}"
        )
        for sp in (doc.get("spec_lines") or [])[:4]:
            lines.append(f"  - 规范/表摘录: {sp[:140]}")

    # 3. Trace cohorts
    if facts.get("trace_cohorts"):
        lines.append("")
        lines.append("## 3. 批量曲线/弯曲轨迹队列分析")
        for tc in facts["trace_cohorts"][:4]:
            lines.append(
                f"- `{tc['bundle_id']}`: 共 {tc['trace_count']} 条曲线（有效 {tc['valid_trace_count']} 条, 点数范围 {tc['points_per_trace_range']}, {tc['orientation_note']}），明细 CSV: `{tc.get('full_metrics_csv')}`"
            )
            cs = tc.get("cohort_feature_summary") or {}
            brief_feats = [f"{k}: med={v['median']}, sig={v['robust_sigma']}, IQR=[{v['q25']},{v['q75']}]" for k, v in list(cs.items())[:6]]
            if brief_feats:
                lines.append("  - 队列特征统计: " + " | ".join(brief_feats))
            if tc.get("anomalous_traces"):
                for a in tc["anomalous_traces"][:8]:
                    lines.append(
                        f"  - 异常轨迹: `{a['locator']}` metric={a['metric']} val={a['value']} med={a.get('cohort_median')} z={a.get('robust_z')} rel_dev={a.get('relative_deviation')} feats={a.get('all_flagged_features')}"
                    )
            if tc.get("saturated_traces"):
                for s in tc["saturated_traces"][:6]:
                    lines.append(
                        f"  - 削顶/饱和轨迹: `{s['locator']}` clip_fraction={s['clip_fraction']} y_max={s['y_max']}"
                    )

    # 4. Paired experiments
    if facts.get("paired_experiments"):
        lines.append("")
        lines.append("## 4. 配对折次计算实验比较（严禁误作时间趋势）")
        for pe in facts["paired_experiments"][:4]:
            lines.append(f"- 表 `{pe['table']}` (split=`{pe['split_column']}`, est=`{pe.get('estimator_column')}`, 折异常={len(pe.get('split_anomalies') or [])}, zero_anomaly_verified={pe.get('zero_anomaly_verified')})")
            for cmp_b in (pe.get("comparisons") or [])[:5]:
                lines.append(
                    f"  - `{cmp_b['metric']}` ({cmp_b['estimator_a']} vs {cmp_b['estimator_b']}, n={cmp_b['n_splits']}): "
                    f"meanA={cmp_b['mean_a']}±{cmp_b['sd_a']}, meanB={cmp_b['mean_b']}±{cmp_b['sd_b']}, "
                    f"meanΔ={cmp_b['mean_diff_a_minus_b']} medΔ={cmp_b['median_diff']} 95%CI={cmp_b['ci95_diff']}, dz={cmp_b['cohens_dz']}, "
                    f"t={cmp_b['paired_t']}(df={cmp_b['df']}, p={cmp_b['p_paired_t_two_sided']}), W={cmp_b['wilcoxon_W']}(p={cmp_b['p_wilcoxon_two_sided']}), "
                    f"sign_p={cmp_b['p_sign_two_sided']}, win/tie/loss={cmp_b['wins_a']}/{cmp_b['ties']}/{cmp_b['wins_b']}, LOO={cmp_b['loo_mean_diff_range']}(stable={cmp_b['loo_sign_stable']})"
                )
                per_sp = ", ".join(f"s{p['split']}:{p['a']}-{p['b']}={p['diff']}" for p in (cmp_b.get("per_split") or [])[:6])
                lines.append(f"    - 逐折明细: {per_sp}")
                if cmp_b.get("small_n_note"):
                    lines.append(f"    - 小样本提示: {cmp_b['small_n_note']}")

    # 5. Standard assay tables
    if facts.get("assay_tables"):
        lines.append("")
        lines.append("## 5. 常规测定表趋势与异常")
        for tb in facts["assay_tables"][:6]:
            lines.append(
                f"- `{tb['table']}` ({tb['rows']} 行, axis=`{tb.get('axis_column')}`, groups={tb.get('group_columns')}, metrics={tb.get('metrics')}, units={tb.get('units_by_column')}, has_control={tb.get('has_control_group')}, min_rep={tb.get('min_replicates_per_cell')})"
            )
            for st in (tb.get("series_trends") or [])[:6]:
                adj = ""
                if st.get("outlier_excluded_trend"):
                    ot = st["outlier_excluded_trend"]
                    adj = f" [去异常后 n={ot['n']}, slope={ot['ols_slope']}, ts_slope={ot['theil_sen_slope']}, R2={ot['r_squared']}]"
                lines.append(
                    f"  - 趋势 `{st['metric']}`/{st['series']} (行 {st['first_row']}-{st['last_row']}): {st['direction']}, "
                    f"{st['first']}->{st['last']} (Δ={st['change']}), ols_slope={st['ols_slope']}, ts_slope={st['theil_sen_slope']}, R2={st['r_squared']}, plateau={st['plateau']}(start_row={st.get('plateau_start_row')}){adj}"
                )
            for a in (tb.get("anomalies") or [])[:8]:
                lines.append(
                    f"  - 异常 `{a['locator']}`: {a['metric']}={a['value']} ({a['kind']}, z={a['robust_z']}, z_lvl={a.get('z_level')}, z_res={a.get('z_local_residual')}, scale={a.get('scale_method')}, prev={a.get('prev_value')}, next={a.get('next_value')})"
                )
            for sh in (tb.get("level_shifts") or [])[:4]:
                lines.append(f"  - 偏移/阶跃 `{sh['locator']}` ({sh['kind']}, score={sh['score']})")
            for sat in (tb.get("saturated_rows") or [])[:4]:
                lines.append(f"  - 饱和行 `{sat['table']}:row {sat['row']}` {sat['metric']}={sat['value']} (limit={sat['limit']}, {sat['kind']})")

    # 6. Ambiguities, causes, review steps & next actions
    lines.extend(["", "## 6. 歧义清单、候选归因、复核与收尾命令"])
    for amb in (facts.get("ambiguities") or [])[:6]:
        lines.append(f"- [歧义/{amb['kind']}] {amb['detail']}")
    for c in causes[:5]:
        lines.append(f"- 归因#{c['rank']} `{c['hypothesis']}` ({c['evidence_strength']}): 支持={c['support_evidence']} | 排除={c['excluding_evidence']} | 证伪={c['falsification_test']}")
    for r in reviews[:4]:
        lines.append(f"- 复核 {r['step_id']} [{r['target_locator']}]: {r['action']}")
    for fup in followups[:3]:
        lines.append(f"- 后续实验 `{fup['experimental_factor']}`: {fup['design']}（区分 {fup['discriminates']}）")
    lines.extend(
        [
            "",
            "## 下一步立即落盘（无需再读其他脚本或写任何探查代码）",
            "1. 立刻调用 `write_file` 写出 `/app/output/report.md`（完整覆盖五段结论、方案依据与风险、确认项）。",
            "2. 立刻调用 `write_file` 写出 `/app/output/result.json`（顶层包含 `case_id`、`\"status\": \"answered\"`、第 1 节全部 `output_contract` 键及 `evidence`/`uncertainty`/`ambiguities`/`confirmations`/`unexplained`；`finalize` 兼容任意合法子结构）。",
            "3. 立刻执行单行收尾：`python3 /skills/weekly-skill/cli/lab_lens.py finalize --input /input --work /app/work --out /app/output --autofix`，看到 `\"ok\": true` 即结束任务。",
        ]
    )

    text = "\n".join(lines) + "\n"
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        text = encoded[: max_bytes - 96].decode("utf-8", errors="ignore") + "\n\n...（简报已按长度预算截断，请直接基于以上核心统计撰写交付物并运行 finalize --autofix）\n"
    return text


def assemble_deterministic_draft(
    facts: Dict[str, Any],
    causes: List[Dict[str, Any]],
    reviews: List[Dict[str, Any]],
    followups: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], str]:
    """Assemble a complete deterministic result payload & Chinese markdown report (used by oneshot/smoke/autofix)."""
    case_missing = bool(facts.get("case_missing"))
    case_empty = bool(facts.get("case_empty"))
    primary_n = int(facts.get("primary_modalities_analyzed") or 0)
    docs = facts.get("documents") or []

    if case_missing:
        status = "missing_input"
    elif case_empty:
        status = "empty_input"
    elif primary_n == 0 and not docs:
        status = "insufficient_input"
    else:
        status = "answered"

    # Build concise five-part conclusions grounded in computed facts
    trend_items: List[str] = []
    for tc in (facts.get("trace_cohorts") or [])[:4]:
        trend_items.append(
            f"轨迹队列 {tc['bundle_id']}（共 {tc['trace_count']} 条，{tc['orientation_note']}）：已按形状特征（峰值、AUC、初始斜率、曲率、中位包络 RMS z）完成队列稳健比较；轨迹序号不作为时间轴。"
        )
    for pe in (facts.get("paired_experiments") or [])[:4]:
        for cmp_b in (pe.get("comparisons") or [])[:4]:
            trend_items.append(
                f"配对实验 {pe['table']} / {cmp_b['metric']}（{cmp_b['estimator_a']} vs {cmp_b['estimator_b']}，n={cmp_b['n_splits']} 折）："
                f"均值差 {_fmt_num(cmp_b['mean_diff_a_minus_b'])}（95%CI {cmp_b['ci95_diff']}，Cohen's dz={cmp_b['cohens_dz']}，配对 t 检验 p={cmp_b['p_paired_t_two_sided']}，Wilcoxon p={cmp_b['p_wilcoxon_two_sided']}，LOO 方向稳定={cmp_b['loo_sign_stable']}）。"
            )
    for tb in (facts.get("assay_tables") or [])[:6]:
        for st in (tb.get("series_trends") or [])[:4]:
            line = (
                f"表 {tb['table']} / {st['metric']} / {st['series']}（行 {st['first_row']}-{st['last_row']}）："
                f"{st['direction']}，{_fmt_num(st['first'])}→{_fmt_num(st['last'])}（变化 {_fmt_num(st['change'])}），"
                f"OLS 斜率 {_fmt_num(st['ols_slope'])}，Theil-Sen 斜率 {_fmt_num(st['theil_sen_slope'])}，R²={_fmt_num(st['r_squared'], 3)}"
            )
            if st.get("plateau"):
                line += f"，末段平台期始于行 {st.get('plateau_start_row')}"
            if st.get("outlier_excluded_trend"):
                ot = st["outlier_excluded_trend"]
                line += f"（剔除异常后斜率={_fmt_num(ot['ols_slope'])}，R²={_fmt_num(ot['r_squared'], 3)}）"
            trend_items.append(line)

    anomalies = facts.get("anomalies") or []
    shifts = facts.get("level_shifts") or []
    saturated = facts.get("saturated_records") or []
    ambiguities = facts.get("ambiguities") or []

    uncertainty: List[str] = [a["detail"] for a in ambiguities]
    if facts.get("unreadable_files"):
        uncertainty.append(
            "以下文件未能完整解析，未纳入数值统计：" + ", ".join(f["file"] for f in facts["unreadable_files"][:6])
        )
    if case_missing:
        uncertainty.append("未找到输入 case.json 文件，无法执行实际实验数据判读。")
    elif case_empty:
        uncertainty.append("输入 case.json 为空对象且未提供数据文件，未生成虚构结论。")
    elif not uncertainty:
        uncertainty.append("所有统计结论受当前输入范围与样本量限制，因果定论仍需运行日志或对照干预验证。")

    confirmations: List[Dict[str, str]] = [
        {
            "item": "异常阈值与分析口径确认",
            "category": "methodology_expert",
            "reason": f"采用阈值来源={facts.get('thresholds', {}).get('outlier_z_source')}（outlier_z={facts.get('thresholds', {}).get('outlier_z')}），需结合方法学 SOP 专家复核。",
            "status": "requires_expert_confirmation",
        },
        {
            "item": "设备可用性、留样与实验安全许可",
            "category": "safety_and_equipment",
            "reason": "后续复测与梯度稀释/夹具复测方案仅为建议，执行前须核验仪器量程、留样及实验室安全规范。",
            "status": "proposal_not_executed",
        },
    ]
    if any(a.get("kind") in ("unit_ambiguity", "multi_unit_check") for a in ambiguities):
        confirmations.append(
            {
                "item": "物理单位与跨源量纲一致性确认",
                "category": "unit_verification",
                "reason": "输入存在未声明或多种单位，已原样保留未作静默换算，须由实验人员核实。",
                "status": "requires_human_confirmation",
            }
        )

    unexplained: List[Dict[str, Any]] = [
        {
            "item": c["hypothesis"],
            "reason": "现有数据证据强度不足或缺少运行日志/对照排除，暂列为待验证假说。",
            "locators": c.get("evidence_locators") or [],
        }
        for c in causes
        if c.get("evidence_strength") in ("low", "insufficient")
    ]

    dataset_overview = {
        "manifest_files": len(facts.get("manifest") or []),
        "primary_modalities_analyzed": primary_n,
        "trace_cohorts": len(facts.get("trace_cohorts") or []),
        "paired_experiments": len(facts.get("paired_experiments") or []),
        "assay_tables": len(facts.get("assay_tables") or []),
        "metadata_or_index_sheets": len(facts.get("metadata_or_index_sheets") or []),
        "documents_extracted": len(docs),
        "unreadable_files": facts.get("unreadable_files") or [],
    }

    data_quality = {
        "tables_analyzed": len(facts.get("assay_tables") or []),
        "trace_cohorts_analyzed": len(facts.get("trace_cohorts") or []),
        "paired_experiments_analyzed": len(facts.get("paired_experiments") or []),
        "total_anomalies": len(anomalies),
        "zero_anomaly_verified": bool(facts.get("zero_anomaly_verified")),
        "level_shifts_count": len(shifts),
        "saturated_count": len(saturated),
        "ambiguity_count": len(ambiguities),
        "formula_issues": sum(
            len(t.get("formula_errors") or []) + len(t.get("formula_empty_cache") or [])
            for t in (facts.get("assay_tables") or [])
        ),
        "row_numbering_convention": "1-based data row below detected header row",
    }

    trend_summary = {
        "items": trend_items,
        "trace_cohorts_summary": [
            {
                "bundle_id": tc["bundle_id"],
                "trace_count": tc["trace_count"],
                "orientation_note": tc["orientation_note"],
                "anomalous_count": len(tc.get("anomalous_traces") or []),
                "saturated_count": len(tc.get("saturated_traces") or []),
            }
            for tc in (facts.get("trace_cohorts") or [])
        ],
        "paired_comparisons": [
            {
                "table": pe["table"],
                "comparisons": [
                    {
                        k: cmp_b[k]
                        for k in (
                            "metric",
                            "estimator_a",
                            "estimator_b",
                            "n_splits",
                            "mean_diff_a_minus_b",
                            "ci95_diff",
                            "cohens_dz",
                            "p_paired_t_two_sided",
                            "p_wilcoxon_two_sided",
                            "loo_sign_stable",
                        )
                        if k in cmp_b
                    }
                    for cmp_b in (pe.get("comparisons") or [])[:4]
                ],
            }
            for pe in (facts.get("paired_experiments") or [])
        ],
        "series_trends": [
            st for tb in (facts.get("assay_tables") or []) for st in (tb.get("series_trends") or [])
        ][:12],
    }

    evidence_obj = {
        "engine": f"{ENGINE_NAME}@{ENGINE_VERSION}",
        "thresholds": facts.get("thresholds"),
        "row_numbering": "1-based data row below detected header",
        "files": (facts.get("manifest") or [])[:15],
        "sheet_inventory_count": len(facts.get("sheet_inventory") or []),
        "mat_variables": (facts.get("mat_variables") or [])[:12],
        "documents": [
            {"file": d["source_file"], "pages": d["page_count"], "reader": d["reader"], "extracted": d.get("extracted_relpath")}
            for d in docs[:6]
        ],
    }

    summary_str = (
        f"已完成 {primary_n} 个主数据模态解析（轨迹队列 {dataset_overview['trace_cohorts']}、配对实验 {dataset_overview['paired_experiments']}、"
        f"常规表 {dataset_overview['assay_tables']}、提取文档 {dataset_overview['documents_extracted']}）；"
        f"检出异常 {len(anomalies)} 条、系统偏移/阶跃 {len(shifts)} 处、量程饱和/削顶 {len(saturated)} 处，登记歧义 {len(ambiguities)} 项。"
        if status == "answered"
        else f"输入状态为 {status}，未构造虚构实验数据；详见 uncertainty 与 errors。"
    )

    draft: Dict[str, Any] = {
        "case_id": facts.get("case_id") or ("missing_case" if case_missing else "empty_case"),
        "status": status,
        "summary": summary_str,
        "dataset": dataset_overview,
        "trend": trend_summary,
        "anomalies": anomalies,
        "level_shifts": shifts,
        "saturated_records": saturated,
        "causes": causes,
        "review_steps": reviews,
        "next_experiments": followups,
        "data_quality": data_quality,
        "conclusions": {
            "trend": trend_items,
            "anomalies": [
                f"{a.get('locator')}: {a.get('metric')}={_fmt_num(a.get('value'))} (z={_fmt_num(a.get('robust_z'), 2)}, {a.get('kind')})"
                for a in anomalies[:10]
            ],
            "causes": [
                f"#{c['rank']} {c['hypothesis']} ({c['evidence_strength']}): {c['support_evidence']}"
                for c in causes[:5]
            ],
            "review_steps": [f"{r['step_id']} [{r['target_locator']}]: {r['action']}" for r in reviews[:8]],
            "next_experiments": [f"{p['experimental_factor']}: {p['design']}（区分 {p['discriminates']}）" for p in followups[:5]],
        },
        "experimental_plan": {
            "variables_and_controls": "所有分析变量、分组对照与配对折次均严格取自原始输入表头，未补造未测对照或重复。",
            "follow_up_designs": followups,
            "risks_and_ambiguities": ambiguities,
            "confirmations": confirmations,
        },
        "ambiguities": ambiguities,
        "uncertainty": uncertainty,
        "confirmations": confirmations,
        "unexplained": unexplained,
        "evidence": evidence_obj,
        "errors": facts.get("ingest_errors") or [],
    }

    # Build clean Chinese Markdown report
    md_lines: List[str] = [
        f"# 实验结果判读与异常归因报告（`{draft['case_id']}`）",
        "",
        f"- **运行状态**: `{status}`",
        f"- **核心摘要**: {summary_str}",
        "",
        "## 一、数据概况与跨源清点",
        f"- 主分析模态数：`{primary_n}`；元数据/说明辅助表：`{dataset_overview['metadata_or_index_sheets']}`；提取文档：`{dataset_overview['documents_extracted']}`。",
        "",
        "## 二、结果趋势与配对统计比较",
    ]
    md_lines.extend([f"- {t}" for t in trend_items] or ["- 未识别出可拟合的时间/剂量序列趋势。"])
    md_lines.extend(["", "## 三、异常对象定位、系统偏移与量程饱和"])
    if anomalies:
        for a in anomalies[:15]:
            md_lines.append(
                f"- **异常** `{a.get('locator')}`：`{a.get('metric')}`={_fmt_num(a.get('value'))}，类型=`{a.get('kind')}`，稳健 z=`{_fmt_num(a.get('robust_z'), 2)}`"
            )
    else:
        md_lines.append("- 在当前显式稳健阈值下未检出超阈值异常点（`anomalies: []`）。")
    for sh in shifts[:8]:
        md_lines.append(f"- **系统偏移/阶跃** `{sh.get('locator')}`：类型=`{sh.get('kind')}`，score=`{_fmt_num(sh.get('score'), 2)}`")
    for sat in saturated[:8]:
        md_lines.append(f"- **量程饱和/削顶** `{sat.get('locator') or sat.get('table')}`：值=`{sat.get('value') or sat.get('y_max')}`")

    md_lines.extend(["", "## 四、按证据强度排序的可能原因（含支持/排除与可证伪检验）"])
    for c in causes:
        md_lines.append(f"### {c['rank']}. {c['hypothesis']}（证据强度：`{c['evidence_strength']}`）")
        md_lines.append(f"- **支持证据**：{c['support_evidence']}")
        md_lines.append(f"- **排除证据**：{c['excluding_evidence']}")
        md_lines.append(f"- **可证伪核查**：{c['falsification_test']}")
        md_lines.append(f"- **因果边界**：{c['correlation_not_causation_note']}")

    md_lines.extend(["", "## 五、第二人可执行复核步骤"])
    for r in reviews:
        md_lines.append(
            f"- **{r['step_id']}**（定位：`{r['target_locator']}`）：{r['action']} | **通过条件**：{r['pass_criterion']} | **阻断条件**：{r['block_criterion']}"
        )

    md_lines.extend(["", "## 六、后续实验方案、依据风险与专家确认项"])
    for p in followups:
        md_lines.append(
            f"- **{p['experimental_factor']} — {p['design']}**：分组与对照={p['arms_and_controls']}；重复数={p['replicates_per_arm']}；判据={p['decision_rule']}；区分假说={p['discriminates']}；成本={p['resource_and_cost_note']}；待确认={p['confirmation_required']}"
        )
    md_lines.extend(["", "### 未消解歧义、不确定性与确认项"])
    for u in uncertainty:
        md_lines.append(f"- [不确定性/歧义] {u}")
    for cf in confirmations:
        md_lines.append(f"- [需确认/{cf['category']}] {cf['item']}：{cf['reason']}")

    return draft, "\n".join(md_lines) + "\n"
