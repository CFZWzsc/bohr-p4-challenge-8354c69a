# 多模态格式解码、字段别名归一与降级回退规范

当 `/input/` 包含异构二进制曲线归档、跨多工作表分析台账或非标准列名时，按本规范核对字段解析与降级策略。

## 一、多模态文件解码与纯标准库回退矩阵

| 文件形态 | 优先解析路径 | 离线纯标准库回退 | 关键防误判规则 |
| :--- | :--- | :--- | :--- |
| `.mat`（MATLAB v5 / v7.3） | `h5py`（v7.3 HDF5）→ `scipy.io.loadmat`（支持 2D 数值矩阵、struct `_fieldnames`、cell 数组与 1D 轴向量） | 内置 `PureMatV5Decoder`（支持 zlib 压缩 `miCOMPRESSED` 与未压缩列优先 `miMATRIX`） | 自动推断行/列轨迹方向；若变量名无物理单位，自动登记单位待确认歧义，严禁凭空猜测单位 |
| `.m` / `.log` / `.md` / `.txt` | UTF-8-SIG 全文解析并写入 `/app/work/source_extracts.md` | 纯标准库逐行扫描 | `.txt` 若前 8 行呈双列纯数值自动按无表头原始曲线解码；`.m`/`.log` 自动抽取硬件量程上限线索（如 `load_cell_ceiling`、`adc_cap`、`flowmeter_cap`） |
| `.xlsx` / `.xlsm`（含 12-sheet 工作簿） | `openpyxl`（`data_only=True, read_only=True`） | 内置 `OpenXmlWorkbookReader`（`zipfile` + `ElementTree` 解析 `sharedStrings`、`workbook.xml`） | 严格区分 `primary_numeric`（主数值表）与 `metadata_or_legend`（封面/目录/单位图例/方法备注稀疏页）及 `empty_sheet`；**稀疏说明页绝不触发 `partial` 误降级**，其文本自动汇入原文引证池与 `/app/work/source_extracts.md` |
| `.csv` / `.tsv` | UTF-8-SIG / Latin-1 自动探测 `,` / `\t` / `;` 分隔符 | 纯标准库 `csv.reader` | 兼容无表头双列曲线、长表多轨迹（实体+轴+信号）、宽表列轨迹（单调轴+多信号列）、宽表行轨迹（样本+`t_0..t_k`）、长/宽 5-split 配对表及分组对比表 |
| `.pdf`（原始研究论文） | `PyMuPDF (fitz)`（静默屏蔽 stderr）→ `pdfplumber` → `pypdf` | 纯标准库 PDF `stream` + `Tj` 文本提取 | 按页写入 `/app/work/source_extracts.md` 并附带 `p.N` 页码定位；可解码 PDF 存在时强制要求 `result.json` 至少包含 1 条逐字引文 |
| `.json`（含 `case.json` 内嵌数据） | `json.loads` 读取顶层对象/记录列表 | 语法损坏时记录告警并平稳继续 | 自动识别 `case.json` 内的 `thresholds`、`readings`/`measurements`/`observations`/`data`/`rows`/`records` 与 `splits`/`cv_splits`/`folds`/`paired_results`/`benchmark_splits` |
| 评审辅助文件（`judge*`/`rubric*`/`grader*`） | 匹配文件名正则后自动隔离 | 移入 `segregated_judge_files` | 严禁混入实验读数、异常统计、歧义列表或原文引证池 |

## 二、表格字段与 `output_contract` 模式别名归一表

### 1. 数据表列角色别名识别
- **折次/拆分列（配对检验）**：`split`, `split_id`, `fold`, `fold_id`, `cv_fold`, `cv_split`, `cv`, `seed`, `partition`, `repeat`, `rep`, `iter`
- **模型/估计器列（长表配对）**：`model`, `estimator`, `method`, `algorithm`, `classifier`, `regressor`, `pipeline`（含 `_id`/`_name` 后缀）
- **实体/轨迹编号列**：`cell`, `trace`, `curve`, `specimen`, `sample`, `reactor`, `coupon`, `membrane`, `well`, `channel`, `sensor`, `lane`, `run`, `trial`, `series`, `unit`, `entity`（全部兼容 `_id`/`_name`/`_code`/`_no`/`_num` 后缀）及裸 `id`
- **批次/分组标签列**：`batch`, `lot`, `rack`, `arm`, `treatment`, `condition`, `cohort`, `formulation`, `group`, `class`, `category`, `species`, `status`（兼容 `_id`/`_name`/`_code` 后缀）
- **自变量/横轴列**：`time`, `t`, `t_s`, `t_min`, `t_hr`, `sec`, `min`, `hour`, `day`, `cycle`, `step`, `disp`, `displacement`, `deflection`, `strain`, `stroke`, `extension`, `rt`, `retention`, `wavelength`, `freq`, `conc`, `concentration`, `index`, `idx`, `x`
- **行式宽表序列列**：`t_0..t_N`, `pt_k`, `step_k`, `cyc_k`, `s_k`, `x_k` 等连续数值序列列（自动提取横轴数值坐标）

### 2. 运行时 `output_contract` 动态结构兼容规则
- **路径型交付物**：`{"type": "path", "value": "<filename>"}` 同时兼容对象写法与相对文件名字符串；`prepare` 阶段自动将预渲染明细表镜像到契约指定的 `.csv`/`.json` 文件名，报告则按契约声明的 `.md` 文件名写入。
- **JSON Schema 对象**：识别 `{"type": "object", "properties": {...}, "required": [...]}` 与 `{"type": "array"}` / `{"type": "string"}`，自动跳过 `type`/`description`/`required`/`items`/`enum`/`default`/`value`/`properties` 等元数据键，仅校验真实业务字段。
- **嵌套字典模板**：如 `{"overall_direction": "string", "baseline_method": "string"}` 或 `{"trend_summary": "string", "threshold_method": "string"}`，所有子键必须以真实量化结果非空填充，严禁 `{}`、`""`、`TODO`、`TBD`、`pending` 占位。
- **诚实空列表例外**：仅当实测确无异常且键名属异常/警告/未开展/歧义类时允许保留 `[]`；其余契约列表必须非空。

## 三、跨表单位冲突与损坏输入处置

- **强制保留的典型跨源单位冲突**：`mg/mL` 对 `ug/mL`、`mAh/g` 对 `mAh`、`kN` 对 `N`、`MPa` 对 `kPa`/`Pa`、`LMH` 对 `mL/min`、`mM` 对 `uM`/`umol/L`。发现冲突时阻断跨表直接合并，保留各自表内统计并在 `uncertainties` 与复核步骤中明确标注。
- **损坏与缺失回退**：单个 `.pdf`/`.xlsx`/`.json` 损坏时记录 `warnings` 并继续解析其余完好主文件（`rc=0`）；输入目录缺失或 `case.json` 为 `{}` 且无数据文件时输出诚实 `missing_input` / `empty_input` 产物并退出 `0`，零编造数值。
