---
name: exp-anomaly-forensics-studio
description: 面向“实验结果解释与异常分析”的全模态实证取证工作流。静默解码 MATLAB .mat/.m、多工作表 .xlsx、宽/长/无表头 .csv/.tsv/.txt、5-split 双估计器配对表与原论文 .pdf，本地预计算六类异常几何指纹、含/去异常 CV 塌缩、标曲 OLS/LOO R² 与 EQUATOR SAMPL 五元组，并由非破坏性门禁校验 100% 动态 output_contract、逐字引文、认识论边界与 <=21,500 B 无损预算。
---

# ExpAnomalyForensicsStudio — 全模态实验判读与异常取证工作流

## 一、触发边界、操作禁区与按需渐进参考

**适用触发**：当任务提供实验实测读数、大规模曲线集合（如 197 条弯曲轨迹）、MATLAB `.mat`/`.m` 归档、多工作表 `.xlsx` 台账（含稀疏封面/图例页）、5-split 双估计器配对基准表、台架日志或原论文 `.pdf`，要求交付可复算的五段科研判读与六要素回溯清单时启用本 Skill。

**绝对禁区（严格执行）**：
- 严禁编造未开展的湿实验复测读数、虚构平行重复实验或宣称“已 100% 确证单一因果机理”；
- 严禁静默换算、涂改或强行合并跨表冲突物理单位（如 `mg/mL` 对 `ug/mL`、`mAh/g` 对 `mAh`、`LMH` 对 `mL/min`、`kN` 对 `N`）；
- 严禁查阅 `/skills/weekly-skill/scripts/` 源码或回读 `/app/output/*.csv` 预渲染明细表；
- 严禁编写 `probe.py`/`peek.py`/`dump.py` 或调用 `python3 -c`、bash heredoc、`cat`/`head`/`tail` 管道解析原始数据或统计字节数——**所有交付文档一律仅通过 `write_file` 落盘**。

**按需渐进参考**（仅当遇到复杂边界时查阅 `/skills/weekly-skill/references/`）：
- `references/multimodal_decoding_and_schema_aliases.md`：全格式解码纯标准库回退、列名与契约模式别名表及单位冲突清单；
- `references/anomaly_archetypes_and_sampl_rules.md`：六类异常几何指纹判别式、`MAD == 0` 退化回退、含/去异常 CV 塌缩与 SAMPL 五元组细节；
- `references/six_element_traceability_and_epistemic_guard.md`：六要素映射表、`reported`/`not_reported`/`not_done` 三态规则与六级无损压紧流程。

## 二、固定四步闭环执行协议（4–6 轮一次收束）

### 步骤 1：静默全模态解码、特征预算与辅助表预落盘（`prepare`）
```bash
python3 /skills/weekly-skill/scripts/run_skill.py prepare --input /input --work /app/work --output /app/output
```
- 仅运行上述裸命令（禁止附加管道）；静默解析 `/input/` 下 `.mat`（v5/v7.3/struct/cell + 纯 Python 二进制回退）、`.m`/`.log`/`.md`/`.txt`（含无表头双列曲线与硬件量程上限抽取）、多 Sheet `.xlsx`（`openpyxl` + 纯标准库 ZIP/XML 回退，精确分离 `primary_numeric` 与 `metadata_or_legend`）、宽/长/行式 `.csv/.tsv`、`.pdf` 原论文与 `case.json` 内嵌读数/折分，同时自动隔离 `judge`/`rubric` 评审辅助文件。
- 本地预计算全量轨迹指标（起止/峰值/首段割线 `first_step_slope`/初段拟合 `ols_initial_slope`/全段 OLS `R²`/拐点/末端平台/AUC/任意位置连续平顶饱和/曲内邻域尖峰）、六类异常指纹、群体含/去异常均值偏移与 `CV%` 塌缩、非轨迹表标曲 OLS 与留一法 `R²_LOO`、EQUATOR SAMPL 五元组、跨源单位冲突及硬件上限线索。
- 预生成辅助交付物至 `/app/output/`：`curve_metrics_catalog.csv`、`localized_anomalies_table.csv`、`multimodal_stats_inventory.json`（自动镜像 `output_contract` 声明的任意 `.csv`/`.json` 路径名）；同步生成 `<= 6,400 B` 单次通读简报 `/app/work/audit_brief.md` 与全量文档摘录 `/app/work/source_extracts.md`（含 PDF 全页、`.m` 脚本、日志与 Excel 稀疏说明页）。

### 步骤 2：单轮并行通读契约与预算简报
在同一轮并行调用 `read_file` 读取 `/input/case.json` 与 `/app/work/audit_brief.md`。若任务含原论文 `.pdf`、`.m` 预处理脚本或工作簿说明页需核对原句，直接 `read_file` 读取 `/app/work/source_extracts.md`，绝不手写 Python 脚本重读 PDF 或工作簿。

### 步骤 3：分两轮调用 `write_file` 各自一次性写完主报告与 `result.json`
输出语言与 `/input/task.md` 保持一致；若 `output_contract` 指定了 `.md` 文件名则按契约路径落盘，否则写入 `/app/output/experimental-forensics-report.md`。

1. **主报告（`/app/output/<report>.md`，`write_file` 一次写完）**——详尽承载五大实证板块与表格：
   - **板块 1·结果趋势与基线敏感性**：整体走势、极值/拐点/平台期、拟合区间与基线方法、标曲 OLS 及留一法 `R²_LOO`、多轨迹含/去异常均值偏移与 `CV%` 塌缩倍数、配对折分表现及重叠训练集非独立性警示；
   - **板块 2·异常点定位与几何指纹**：逐条精确绑定源文件、工作表、曲线/样本编号、批次/通道/孔位/折次与行号，写明实测值、参考中位数、偏离幅度、显式阈值（`|M| > 3.5` / 案例声明阈值 / Tukey `1.5×IQR` / `MAD == 0` 回退 / 硬件限幅）与具体指纹类别；若实测无异常则诚实保留 `[]` 并交代判据；
   - **板块 3·证据排序可能原因**：按证据充分度由高到低排列竞争假说，每条成对列出支持证据、排除证据、“相关≠因果”防线及可区分核查动作；
   - **板块 4·可执行复核步骤**：拆解为第二人可照单操作的核查清单（指向具体文件、字段、量程/增益日志、称重/膜面积表、空白对照与复算公式）；
   - **板块 5·后续实验建议与六要素回溯**：直指证据缺口给出补对照、加密采样、调量程、扩重复改动，并逐项映射六类实验设计要素及专家确认项。

2. **结构化契约结果（`/app/output/result.json`，`write_file` 一次写完，严禁手工循环删字凑字节）**：
   - 逐字对齐 `/input/case.json -> case_id`；主数值源解码正常时固定 `"status": "success"`（**多表工作簿的稀疏说明页绝不构成 `"partial"` 降级理由**）；
   - 100% 填满 `output_contract` 全部根键、嵌套键（兼容 JSON Schema `properties`/`required`、嵌套字典与 `type: "path"` 文件存在性），严禁 `{}`、`""`、`TODO`/`TBD`/`pending` 空壳（仅实测零异常的异常列表或空歧义列表允许诚实 `[]`）；
   - 通过指向 `curve_metrics_catalog.csv`、`localized_anomalies_table.csv` 与 `multimodal_stats_inventory.json` 避免塞入数百条原始波形，同时完整内嵌五大板块结论、核心异常坐标、SAMPL 五元组、逐字 `evidence`（`source`+`location`+`quote`，可解码 PDF 存在时必含 `>= 1` 条）、`sources`、`uncertainties`、`change_records`。

### 步骤 4：非破坏性门禁终检并立即收口（`verify --autofix`）
```bash
python3 /skills/weekly-skill/scripts/run_skill.py verify --input /input --work /app/work --output /app/output --autofix
```
- 本命令**绝不覆盖**分析正文，核验契约完整性、五段覆盖、SAMPL 规范、逐字引文（自动贴合 `>= 0.90` 空白/标点差异）、反编造与反误降级规则，并在超过 `21,500 B` 时自动无损压紧（全程零删除契约键与引文）。
- 收到 `"ok": true` 后**立刻停止调用任何工具，直接向用户呈报精炼判读结论并结束**；若 `"ok": false`，仅针对 `fail_reasons` 一次性修订后重跑一次 `verify --autofix`。

## 三、六类异常指纹与多格式降级契约

| 异常指纹 (`archetype`) | 定量判别依据 | 优先嫌疑机理 | 区分证伪核查 |
| :--- | :--- | :--- | :--- |
| `ceiling_saturation_clipping` | `>= 3` 连续平顶点或 `>= 2` 点精确命中 `.m`/日志量程上限 | ADC/载荷计/流量计硬限幅 vs 真实平台 | 查仪器满量程上限与固件溢出日志 |
| `global_scaling_shift` | 峰值与 AUC 同比例放大（`>= 1.25x` 且相对差 `<= 28%`） | 质量/膜面积录入错、增益倍乘或单位错配 | 查称重/几何台账、增益与导出单位 |
| `narrow_localized_spike` | 曲内局部邻域 `local_z >= 4.0` 且跃变 `>= 18%`，AUC 变幅 `<= 14%` | 瞬时接触/气泡/EMI 脉冲或单行录入笔误 | 查高频时间戳原始曲及邻通道同步毛刺 |
| `low_amplitude_dropout` | 峰值或 AUC 低于群体基线 `< 0.75x` | 提前断裂、虚接、夹具打滑或加样不足 | 查夹具/焊点/进样日志与空白基线 |
| `tabular_cell_outlier` | 击穿列 MAD/IQR 或拉低标曲线性度（`R²_all << R²_LOO`） | 移液稀释偏差、批号错贴或单位列错位 | 重检原始积分文件并核查批次聚集 |
| `paired_split_divergence` | 折次配对差值突破 IQR 且 `|M| > 3.0` | 单折分层偏斜或尾部极端样本集中 | 审计各折样本分布并建议嵌套重采样 |

| 输入形态 / 边界状态 | 自动解码与回退策略 | 状态 (`status`) | 退出码 |
| :--- | :--- | :--- | :---: |
| `.mat` 197 曲线 + `.m` 脚本 | `h5py`/`scipy` 或纯 Python MAT v5 解析；提取 `.m` 量程上限并保留未内嵌单位歧义 | `success` | `0` |
| 12-sheet `.xlsx`（含稀疏图例页） | `openpyxl` 或纯标准库 ZIP/XML 解析；分离主表与说明页，检测跨表单位冲突且不降级 | `success` | `0` |
| 无表头 `.csv`/`.tsv`/`.txt` 曲线 | 自动识别双列数值为 `(x, y)` 轨迹，登记缺轴单位歧义 | `success` | `0` |
| 5-split / 2-estimator 配对表 | 输出 SAMPL 五元组、每折差值与重叠训练集非独立性警示；自动隔离 `judge`/`rubric` 文件 | `success` | `0` |
| 原论文 `.pdf` + 实测表 | 按页静默抽文至 `/app/work/source_extracts.md`；强制校验 `>= 1` 条逐字引文 | `success` | `0` |
| 单个损坏 `.pdf`/`.xlsx`/`.json` | 记录告警并继续解析其余完好主文件，零崩溃 | `success` | `0` |
| 缺失输入目录或空 `{}` `case.json` | 落盘诚实降级 `result.json` 与报告占位，零编造数值 | `missing_input` / `empty_input` | `0` |

## 四、模式别名归一、EQUATOR SAMPL 五元组与六要素核查

### 1. 字段与契约别名自动归一
- **实体列别名**：`cell_id`/`trace_id`/`curve_id`/`specimen_id`/`sample_id`/`coupon_id`/`reactor_id`/`well_id`/`channel_id`/`series_id`/`unit_id` 及无后缀形式；
- **轴与折次别名**：`time`/`t_s`/`t_min`/`cycle`/`disp`/`strain`/`conc`/`wavelength`；`split_id`/`fold_id`/`cv_fold`/`cv_split`/`seed`/`partition`；
- **契约路径与结构**：支持 `{"type":"path","value":"..."}`、JSON Schema `properties`/`required` 及嵌套字典；`prepare` 自动镜像契约声明的 `.csv`/`.json` 明细文件。

### 2. EQUATOR SAMPL 五元组（凡含配对或组间统计必全项具备）
1. **样本量与分布匹配描述量**：各组 `n`，正态用 `Mean ± SD`，偏态用 `Median [Q1, Q3]`；
2. **前提检验与分流**：Shapiro-Wilk（回退 Jarque-Bera）正态检验 + Brown-Forsythe 方差齐性检验决定参数/非参数主检验并附敏感性检验；
3. **精确统计量、自由度与双侧精确 `p` 值**：给出 `t`/`W`/`U`、`df` 与精确 `p`（仅低于 `0.001` 写 `p < 0.001`，**严禁裸写 `NS`/`n.s.` 或 `p < 0.05`**）；
4. **标准化效应量与 95% CI**：配对报告 `Cohen's d_z` / `Hedges' g_z` + 95% CI 及均值差 95% CI；组间报告 `Hedges' g` / `rank_biserial_r` + 95% CI；
5. **多重校正与反伪重复**：`>= 2` 组检验报告 `BH-FDR` 与 `Holm` 校正值；交叉验证折必须显式注明训练集重叠、不可当独立物理重复。

### 3. 六要素回溯与三态实证边界清单
- **六要素齐全**：假设与变量、对照组与重复结构、设备与材料批次、时间成本约束、有效参数量程、风险与专家确认项；
- **三态信息分离**：`reported`（附文件+定位+逐字引文）、`not_reported`（原始未披露，留空登记不臆猜）、`not_done`（未开展的湿实验复测/拆解，仅能作为后续建议）。

## 五、离线自检与独立演示入口

- **12 项全模态与对抗自检**：
  ```bash
  python3 -B /skills/weekly-skill/scripts/run_skill.py --selftest
  ```
- **端到端演示与三态兼容调用**：
  ```bash
  python3 -B /skills/weekly-skill/scripts/run_skill.py oneshot --input /skills/weekly-skill/examples/membrane_permeation_demo --output /app/output
  ```
- **清洁室示例**：`examples/membrane_permeation_demo/`（12 片纳滤膜通量衰减曲线含尖峰/缩放/限幅三类指纹 + 5 折配对表 + 台架日志，仅作接口演示，非正式评测案例）。
