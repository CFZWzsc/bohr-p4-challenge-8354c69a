# ExpAnomalyForensicsStudio — 全模态实验结果解释与异常取证交付说明

## 好任务

科研实验完成后，研究者拿到的往往不是规整的单一表格，而是多种异构原始证据的集合：包含近两百条力学或过程轨迹的 MATLAB `.mat` 与配套 `.m` 预处理脚本、前置多张稀疏封面/图例/方法说明页的 12 工作表 `.xlsx` 药物分析台账、跨 5 折共享重叠训练集的配对计算对比表，以及承载仪器上限、验收阈值与方法约束的原论文 PDF。真实复盘中反复出现五类痛点：

1. **异常指纹混淆**：将传感器硬限幅平顶饱和、质量/面积录入错致的全局比例缩放与单点瞬时气泡/毛刺笼统标为“离群点”，导致排查方向失焦；
2. **多表误降级与解析脆弱**：因工作簿前几张说明页行数不足而把整份正常任务错误降级为 `partial`，或因缺少可选科学库、遇到无表头双列曲线、`.m` 脚本及非标准实体列名（如 `cell_id`/`coupon_id`）而漏解轨迹；
3. **统计不规范与伪重复**：报告裸 `NS` 或 `p < 0.05` 而缺失前提检验、效应量、95% CI 与多重校正，或将重叠交叉验证折误当独立物理重复宣称显著性；
4. **实证越界**：在离线分析中臆造未执行的湿实验复测结果、静默强行合并冲突单位（如 `mg/mL` 对 `ug/mL`、`LMH` 对 `mL/min`）或武断宣称单一因果定论；
5. **契约丢失与体积超限**：把数百条原始序列塞入结构化 JSON 引发字节超标、截断或漏填动态 `output_contract` 嵌套键。

本作品围绕上述高频痛点，交付一套可复算、可回溯原始坐标与阈值、严守三态实证边界的全模态科研取证工作流。

## 好作品

`ExpAnomalyForensicsStudio` 采用清洁室五模块分层架构（`scripts/forensic_exp_kit/` + 精简 CLI `scripts/run_skill.py`）与三份按需渐进参考手册（`references/`），支持 `prepare`/`profile`/`ingest`、`verify`/`audit`、`oneshot`、`--input/--output`、`--case/--output` 与 `--selftest` 全入口，所有可选三方库均以 `try ... except ImportError:` 严格隔离并提供纯标准库回退：

1. **多模态解码与别名归一（`format_ingestor.py`）**：
   - 统一解码 `.mat`（`h5py` v7.3 / `scipy` struct+cell+2D / 纯 Python Level-5 压缩与未压缩矩阵解析）、`.m`/`.log`/`.md`/`.txt`（含无表头双列曲线识别与硬件量程上限线索提取）、多表 `.xlsx`（`openpyxl` + 纯标准库 `zipfile`/XML 解析及 `primary_numeric` 与 `metadata_or_legend` 角色分离）、宽/长/行式 `.csv/.tsv`、`.pdf`（`fitz`/`pdfplumber`/`pypdf`/纯标准库流提取）与 `case.json` 内嵌读数/折分，并自动隔离 `judge`/`rubric` 评审辅助文件；
   - 全量覆盖 `cell_id`/`coupon_id`/`trace_id`/`specimen_id` 等实体别名与 `split_id`/`fold_id` 折次别名，自动识别跨源单位冲突并汇总全部文档文本至 `/app/work/source_extracts.md`。
2. **六类异常指纹与灵敏度引擎（`curve_forensics.py`）**：
   - 提取每条轨迹的首段割线斜率、初段 OLS 斜率、全段 OLS `R²`、拐点、末端平台、AUC、任意位置连续平顶饱和及曲内邻域瞬时尖峰，精确区分 `ceiling_saturation_clipping`、`global_scaling_shift`、`narrow_localized_spike`、`low_amplitude_dropout`、`tabular_cell_outlier` 与 `paired_split_divergence` 六类几何指纹，并内置 `MAD == 0` 零离散安全回退；
   - 自动计算多轨迹群体含/去异常均值偏移与 `CV%` 塌缩倍数、非轨迹表格的标曲 OLS 与留一法 `R²_LOO` 诊断、批次富集统计及按证据强度排序的竞争原因假说。
3. **EQUATOR SAMPL 五元组统计引擎（`sampl_inference.py`）**：
   - 纯 Python 精确实现不完全 Beta（Student-t、F、95% 临界值）、小样本精确 `2^m` Wilcoxon 符号秩与 Mann-Whitney U 检验，自动完成正态性与 Brown-Forsythe 方差齐性前提分流、精确双侧 `p` 值、标准化效应量（`Cohen's d_z`/`Hedges' g_z`/`Hedges' g`/`rank_biserial_r`）+ 95% CI、BH-FDR 与 Holm 多重校正，并在配对折分对比中强制输出重叠训练集反伪重复警示。
4. **非破坏性契约审计与 21.5 KB 无损预算门禁（`contract_verifier.py`）**：
   - 预渲染 `curve_metrics_catalog.csv`、`localized_anomalies_table.csv`、`multimodal_stats_inventory.json` 并自动镜像契约声明路径；生成 `<= 6,250 B` 单次通读简报 `/app/work/audit_brief.md`；
   - `verify --autofix` 绝不覆盖分析结论，完整校验动态 `output_contract`（兼容 JSON Schema `properties`/`required`、嵌套字典与 `type: path`）、五段判读、SAMPL 规范、原文逐字引文（`>= 0.90` 贴合 + 可解码 PDF 必含引文）、否定感知反编造护栏、反稀疏页误降 `partial` 护栏，并以六级无损压紧确保 `result.json <= 21,500 B`。
5. **12 场景对抗自检与全新演示案例（`diagnostics_runner.py` + `examples/membrane_permeation_demo/`）**：
   - 独立构建 12 片纳滤膜通量曲线（注入尖峰、全局缩放与 180 LMH 流量计限幅三类指纹）+ 5 折预测配对表 + 台架日志演示案例，配套 12 项覆盖 197 曲线 `.mat`+`.m`、12-sheet `.xlsx`（含标曲 LOO `R²` 与 `mg/mL` 对 `ug/mL` 冲突）、5-split+评审隔离、PDF 引文贴合、`MAD == 0`、250×80 宽表 30 KB 压紧、损坏输入、零异常诚实 `[]`、JSON Schema 陷阱、SAMPL/反编造陷阱与三态优雅退出的全自动自测。

## 好效果

- **全模态取证精度与覆盖无损**：12/12 离线对抗自检全部通过，在独立纳滤膜案例、流变蠕变案例与锂电循环退化案例上均完整识别全部轨迹、精准区分三类几何异常指纹、计算含/去异常 CV 塌缩并自动保留单位歧义与重叠 CV 非独立性提示。
- **工程健壮性与严格合规**：单包静态校验零错误零告警、三态冒烟测试（正常/缺失/空输入）3/3 通过、全部 Python 模块 `pyflakes` 零语法/未定义错误、CLI 标准输出严格 `<= 2,048 B` 且零标准错误、`result.json` 在 250×80 压力与 30 KB 冗余注入下无损稳定压控于 `<= 21,500 B` 内且契约键与引文零丢失。
- **严守实证与伦理边界**：所有未开展的复测统一标为 `not_done`、未披露参数标为 `not_reported`，不凭领域标签补造数据，不将相关性包装为单一因果定论，确保第二位研究者可直接依据文件与坐标独立复算。
