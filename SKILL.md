---
name: experimental-anomaly-attribution-lens
description: 当科研任务提供实验读数表、多工作表工作簿、弯曲或时序原始轨迹（含 MATLAB 文件）、多折交叉验证配对实验结果、设备日志或附带原论文 PDF，并要求给出可复核的结果趋势、异常对象定位、因果候选排序、可执行复核清单与后续实验方案时触发；禁止虚构未测数据或把相关性写成因果。
---

# 实验结果判读与异常归因工作流

本技能采用「确定性多模态解析计算 -> 科学归因综写 -> 非阻断契约守卫」标准五轮工作流，使每条结论回溯至具体文件、工作表/变量名、1-based 行号与显式阈值。

## 标准五步执行清单（严格按序完成，禁止遍历 `/skills/weekly-skill` 或阅读脚本源码）

### 第 1 步：运行确定性解析与统计（首轮唯一动作，绝不预写 `result.json`）

```bash
python3 /skills/weekly-skill/cli/lab_lens.py inspect --input /input --work /app/work --out /app/output
```

该命令自动解码 `/input` 全部文件（`.mat` / 全工作表 `.xlsx` / `.pdf` / `.csv` / `.tsv` / `.json` / 日志）并完成稳健统计，仅写入 `/app/work/analysis_brief.md`、`/app/work/extracted_docs/*.md` 与轨迹明细表，绝不提前写入空 `/app/output/result.json`。

### 第 2 步：读取分析简报（禁止写 `python3 -c` 或探查脚本）

- 调用 `read_file` 读取 `/app/work/analysis_brief.md`（已包含全部精确统计量、异常定位、配对检验与逐字 `output_contract`）。
- 若输入含原论文 PDF，再按简报页码索引调用 `read_file` 查阅 `/app/work/extracted_docs/*.md` 相关段落。
- 无需检查 `/skills/weekly-skill/` 目录或 `.py` 源代码；仅在遇到特殊口径疑难时按需查阅：
  - 三类多模态判读细则：[references/modality_protocols.md](references/modality_protocols.md)
  - 稳健统计与因果证据排序：[references/statistical_rubric.md](references/statistical_rubric.md)
  - 复核清单与自检模板：[references/audit_checklist.md](references/audit_checklist.md)
  - 默认参数配置：[references/thresholds.json](references/thresholds.json)

### 第 3 步：直接用 `write_file` 写出完整中文报告 `/app/output/report.md`

若 `output_contract` 另有指定路径文件则一并写出。报告须完整覆盖：
1. **结果趋势与配对统计**：拟合区间、斜率/$R^2$、平台期、去异常前后对照；轨迹队列形态特征与中位包络；交叉验证按折配对差值、95% CI、配对 $t$/Wilcoxon 检验（严禁把折次当时间序列）。
2. **异常点、系统偏移与量程饱和**：绑定表名/工作表/1-based 行号/轨迹 ID、批次/通道、稳健 $z$ 与相邻值；阈值下确无异常时如实声明零异常。
3. **因果候选排序**：按证据强度排序，逐条含支持证据、排除证据、可证伪核查与“相关≠因果”提示；单异常不得判为批次效应。
4. **第二人可执行复核步骤**：具名文件、行号、核查字段、通过条件与阻断条件。
5. **后续实验方案、依据风险与确认项**：变量/对照/重复/判据/可区分的两种原因/成本，保留单位/方法/阈值歧义，将安全/伦理/设备/专家确认项单列。

### 第 4 步：直接用 `write_file` 写出 `/app/output/result.json`

包含与输入一致的 `case_id`、`"status": "answered"`（主数据完成时**绝不**因辅助说明表、单位歧义或零异常写 `"partial"`）、`output_contract` 全部顶层键（零异常保留诚实空数组 `[]`），以及 `evidence`、`uncertainty`、`ambiguities`、`confirmations`、`unexplained`。

### 第 5 步：执行非阻断契约补全与体积守卫后立即结束

```bash
python3 /skills/weekly-skill/cli/lab_lens.py finalize --input /input --work /app/work --out /app/output --autofix
```

该命令兼容任意合法 JSON 子结构，自动核验全部 `output_contract` 键与路径文件、保留诚实空数组 `[]`、剥离宿主路径并将 `result.json` 无损控制在 `<= 22,528` 字节以内，始终以退出码 0 结束。看到 `"ok": true` 后直接汇总回复用户，不要再额外调用工具。

## 异常输入退化与离线自检

| 输入异常情形 | 处置动作 | `status` 取值 |
|-|-|-|
| `case.json` 缺失或损坏 | 输出结构化说明并记录错误，退出码 0 | `missing_input` |
| `case.json` 为空 `{}` 且无数据 | 列出缺失输入项，不虚构数据 | `empty_input` |
| 无可解析数值指标 | 输出清点报告与无法解析清单 | `insufficient_input` |
| 含辅助说明表或零异常但主数据完整 | 正常完成主判读并保留诚实空数组 `[]` | `answered` |

包内 `samples/cantilever_flex_demo/` 为完全合成的微悬臂梁弯曲轨迹与五折配对对照演示（非正式评测案例），离线验证命令：

```bash
python3 /skills/weekly-skill/cli/lab_lens.py selftest
python3 /skills/weekly-skill/scripts/run_skill_safe.py --case /skills/weekly-skill/samples/cantilever_flex_demo/case.json --output /app/output/result.json
```
