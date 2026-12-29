---
name: exp-anomaly-sampl-auditor
description: 实验数据趋势判读、稳健异常定位与SAMPL统计五元组核验工具，支持MATLAB矩阵、多工作表Excel、折分对比表格及原论文PDF离线解析，产出可追溯五段式分析报告与契约合规的紧凑result.json。
---

# 实验信号审计与 SAMPL 异常归因操作手册

## 一、路径契约与状态判定表

| 关键路径 / 字段 | 职责与硬性边界 |
| :--- | :--- |
| `/input/case.json` | 案例标识 `case_id`、材料清单与 `output_contract` 唯一权威源 |
| `/app/work/signal_audit_brief.md` | 预计算曲线特征、异常坐标、SAMPL 统计表与原文摘录简报 |
| `/app/work/source_papers_text.md` | PDF 原论文按页清洗后的完整文本，供按需核对引文与方法细节 |
| `/app/output/result.json` | 覆盖 `output_contract` 全部根键与子键，无损压紧 `<= 21,500 B` |
| `/app/output/<report>.md` | 详尽五段式中文判读报告（若契约指定文件名则以契约为准） |

**诚实状态规则**：
- `success`：主实验数值材料已成功解码并完成五段判读；**多表工作簿中的目录页、说明页、稀疏元数据表绝不构成降级理由，禁止据此误标 `partial`**。
- `partial`：仅当核心观测文件损坏、缺失关键对照组或存在无法绕过的主数据缺口时使用，且必须写明阻塞范围。
- `missing_input` / `empty_input`：输入路径不存在或 `case.json` 为空 `{}` 时平稳落盘并退出 `0`。
- **三态信息分离**：对缺失项严格区分 `reported`（含文件、位置与逐字引文）、`not_reported`（原始资料未披露，数值留空并登记）与 `not_done`（实验本身未开展），绝不凭标签补造未测数值、虚构平行重复或编造湿实验复测结果。

## 二、两步闭环执行流程

### 第一步：离线画像与特征预计算（`profile`）
```bash
python3 /skills/weekly-skill/scripts/run_skill.py profile --input /input --work /app/work --output /app/output
```
执行说明：
1. 脚本静默解析 `/input` 下的 `.mat`（MATLAB v5/v7.3）、多页 `.xlsx`（自动区分主数值表与稀疏说明页）、宽表/长表/无表头 `.csv/.tsv` 及 `.pdf` 论文；stdout 仅返回紧凑 JSON 摘要（`<= 2 KB`）。
2. 自动产出辅助明细表（`signal_curve_metrics.csv` 明确区分首段割线 `first_step_slope` 与前窗拟合 `ols_initial_slope`、`localized_anomalies.csv` 按实体归并去重、`sampl_statistics_summary.json`，并自动镜像契约声明的 CSV 文件名）以及 `/app/work/signal_audit_brief.md` 与 `/app/work/source_papers_text.md`。
3. 随后并行读取 `/input/case.json` 与 `/app/work/signal_audit_brief.md`（若涉及论文细节再读 `/app/work/source_papers_text.md`），切勿自行编写临时脚本重复解析原始文件。

### 第二步：撰写交付物并执行非破坏性门禁审计（`verify`）
依据简报数据一次性写完报告 Markdown 与 `/app/output/result.json`，再运行：
```bash
python3 /skills/weekly-skill/scripts/run_skill.py verify --input /input --work /app/work --output /app/output --autofix
```
- 门禁**绝不覆盖**已撰写的分析结论，仅核查契约键完整度、五段内容覆盖、SAMPL 规范、原文引文接地及字节预算（超 `21,500 B` 时自动无损压缩，保留全部引文、坐标、判定与契约键）。
- 返回 `"ok": true` 后立即收束并向用户呈报精炼结论；若存在 `fail_reasons`，仅针对报错条目一次性修订并复验。

## 三、五段实证内容与 M7 SAMPL 五元组要求

1. **结果趋势**：给出整体走向、极值/峰值点、拐点、平台期及偏离幅度，明确拟合区间、基线对照与单位换算边界。
2. **异常点定位**：逐条绑定样本/曲线编号/批次/通道/孔位/折次与时间点，写明实测值、参考中位数或对照值、偏离幅度及判定准则（修正 Z 分数 `|M| > 3.5`、Tukey `1.5×IQR` 栅栏或量程饱和）；若实测确无异常，诚实保留空列表 `[]` 并交代阈值依据。
3. **可能原因排序**：按证据充分度由高到低列出候选机理，每条须成对给出支持证据与排除证据，并显式警示“统计相关不等同于因果定论”。
4. **可执行复核步骤**：拆解为第二位研究者可直接照做的核查清单（精确到文件名、工作表、列名、设备日志、批号复算或空白对照回检）。
5. **后续实验建议**：直指当前证据缺口，说明需补充的阴/阳性对照、加密采样区间、参数梯度或扩大平行重复数，并标明需专家确认项与安全/成本约束。

**SAMPL 统计五元组规范**：
- ① 每组样本量 `n` 及适配分布的描述量（通过正态前提用 `Mean ± SD`，偏态用 `Median [IQR]`）；
- ② 正态性检验（Shapiro-Wilk 或偏度/峰度回退）与方差齐性检验（Levene/Brown-Forsythe）决定参数检验（Welch/配对 t）或非参数检验（Mann-Whitney/Wilcoxon）；
- ③ 精确检验统计量 + 精确自由度 `df` + **精确双侧 p 值**（禁止裸写 `NS`、`n.s.` 或 `p < 0.05`，仅低于 `0.001` 时写 `p < 0.001`）；
- ④ 标准化效应量（Cohen's `d` / Hedges' `g` / `d_z`）附 95% 置信区间；
- ⑤ 多重比较校正（Benjamini-Hochberg FDR 或 Holm-Bonferroni），并在文中如实保留原始单位、方法与阈值歧义。

## 四、六类实验要素回溯与交付护栏

- **要素全回指**：每条核心判读须显式挂钩原始假设与变量、对照组设置、设备与材料批次、时间与成本约束、有效参数量程及风险异常边界，不得脱离源文件凭空推断。
- **引文与契约守恒**：`evidence` 中的 `quote` 须逐字取自原始数据表/单元格备注、实验记录或 `/app/work/source_papers_text.md`；`result.json` 须完整保留契约全部根键、嵌套键及顶层溯源键（`sources`、`uncertainties`、`change_records`），除实测确无异常的列表外严禁空 `{}`/`[]`，严禁编造湿实验复测值或将未经确认的建议写成既定事实。
- **离线回退与字节安全**：缺失或空输入时脚本自动平稳产出诚实状态清单；`result.json` 由 `verify --autofix` 保障无损压缩至 `<= 21,500 B`（多表海量统计自动保留核心对比并指向 `sampl_statistics_summary.json`，全部引文、坐标、判定与契约键零丢失）。
