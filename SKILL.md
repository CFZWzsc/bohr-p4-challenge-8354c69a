---
name: signal-anomaly-forge
description: Clean-room multimodal experimental result interpretation and anomaly investigation skill. Decodes CSV/TSV, JSON, multi-sheet XLSX, MATLAB .mat/.m archives, and manuscript PDFs with ImportError-safe fallbacks, computes robust MAD/IQR outlier archetypes, with/without-outlier CV sensitivity, and paired multi-split statistics, and delivers a five-section report plus a <=22 KB contract-bound result.json verified by a non-destructive audit gate.
---

# SignalAnomalyForge — Multimodal Experimental Interpretation & Anomaly Forensics

## 1. Trigger & Non-Trigger Boundaries

**Invoke this skill when** an experimental evaluation task provides measured readings, raw curve populations, MATLAB `.mat`/`.m` bundles, multi-sheet `.xlsx` assay workbooks, paired cross-validation estimator tables, instrument logs, or primary manuscript PDFs, and asks for:
1. Quantitative trend analysis (direction, peaks, inflections, plateaus, OLS linearity, leave-one-out `R²`, and with/without-outlier cohort sensitivity);
2. Exact anomaly localization across files, sheets, curves, rows, batches, channels, or splits with explicit statistical or domain thresholds;
3. Evidence-ranked alternative cause hypotheses listing supporting evidence, excluding/falsifying evidence, and correlation-vs-causation guards;
4. Second-person executable verification actions and targeted next-round experimental recommendations.

**Do NOT invoke this skill to**:
- Fabricate unperformed wet-lab re-tests, synthetic replicate measurements, or unproven single-cause conclusions;
- Silently convert or overwrite conflicting physical units across mismatched sheets (e.g., `mg/mL` vs. `ug/mL`, `mAh/g` vs. `mAh`);
- Mutate raw experimental inputs or replace unrelated slide-deck, figure-vectorization, or literature-survey tasks.

## 2. Progressive Disclosure References (Load On Demand Only)

Read these focused guides under `/skills/weekly-skill/references/` only if a case presents edge-case ambiguities:
- `references/anomaly_diagnostic_playbook.md`: Geometric outlier archetypes, MAD/IQR fallback when `MAD == 0`, with/without CV sensitivity, and CV split non-independence rules.
- `references/multimodal_provenance_protocol.md`: Decoding policies for 197+ curve `.mat` archives, 12-sheet `.xlsx` workbooks with sparse legend sheets, headerless trace folders, and PDF manuscripts.
- `references/contract_and_epistemic_boundaries.md`: Dynamic `output_contract` fulfillment, `<= 22 KB` (`22,528 B`) budget discipline, six-element traceability, and verbatim quote / anti-fabrication checks.

## 3. Fixed 4-Step Execution Workflow (STRICT: Zero `python3 -c` / Zero Helper Scripts)

Follow these four steps in strict sequence and finish in 4–6 turns total. **FORBIDDEN actions**:
- Do **NOT** write scratch Python scripts (`peek.py`, `verify.py`, `probe.py`) or run `python3 -c` snippets;
- Do **NOT** append shell pipes (`| tail`, `| head`, `&& cat`) to commands (run the exact bare CLI commands below);
- Do **NOT** read `/skills/weekly-skill/signal_anomaly_forge/` source code, raw `/input/*.csv`, or `/app/output/*.csv` after `ingest` — every cohort baseline, flagged trajectory profile, paired statistic, anomaly coordinate, and verbatim quote is already precomputed inside `/app/work/forge_digest.md`.

### Step 1 — Ingest Multimodal Data & Pre-Render Catalogs (`ingest`)
```bash
python3 /skills/weekly-skill/bin/anomaly_forge_cli.py ingest --input /input --work /app/work --output /app/output
```
- Decodes **CSV, TSV, JSON, XLSX/XLSM, MAT, `.m`, PDF, MD, LOG, and TXT** silently (all optional libraries — `numpy`, `scipy`, `openpyxl`, `fitz`, `pypdf`, `h5py` — are strictly guarded by `try ... except ImportError:` with pure-Python fallbacks including ZIP+XML `.xlsx` and MAT v5 binary header readers).
- Segregates auxiliary evaluation/judge files from measured readings and separates **primary numeric tables** from **sparse metadata/legend tabs** so legend tabs never trigger a false `"partial"` status downgrade.
- Computes per-curve metrics (peak, initial/OLS slope, `R²`, trapezoidal AUC, terminal plateau, flat-top ceiling saturation, local neighbor spike score), cohort with/without-outlier CV collapse, calibration leave-one-out `R²`, paired multi-split tests (Student-t, Wilcoxon, 95% CI, Cohen's `d_z`), and cross-source unit/ceiling ambiguities.
- Pre-renders `/app/output/signal-metrics-catalog.csv`, `/app/output/anomaly-localization-log.csv`, and `/app/output/multimodal-provenance-index.json`, plus `/app/work/forge_digest.md` (`<= 6.2 KB`) and `/app/work/manuscript_extract.md` (when PDFs/docs/scripts exist).

### Step 2 — Parallel Read of Contract & Precomputed Digest
In one turn, call `read_file` in parallel on:
- `/input/case.json` (exact `case_id` and complete `output_contract` schema);
- `/app/work/forge_digest.md` (all precomputed population statistics, sheet roles, paired split results, localized anomaly coordinates, ambiguities, and copy-ready verbatim quotes).
- If a primary `.pdf` manuscript or `.m` preprocessing script is present and further verification is required, call `read_file` directly on `/app/work/manuscript_extract.md`.

### Step 3 — Author Full Interpretation Report & Contract-Bound `result.json` (Once Each)
Match the primary language of `/input/task.md` (Chinese if `task.md` is Chinese; English if English). If `output_contract` declares a custom `.md` filename, write that exact path; otherwise write `/app/output/experiment-interpretation-report.md`.

1. **Markdown Interpretation Report (`/app/output/experiment-interpretation-report.md`)** — write ONCE with full analytical depth:
   - **Pillar 1 — Result Trends & Baseline Sensitivity**: Overall trajectory direction, peaks/inflections/plateaus, fitting method, calibration OLS `R²` (plus leave-one-out `R²` when applicable), cohort mean/CV shift with vs. without outliers, and paired split deltas with explicit overlapping-training-set non-independence notes.
   - **Pillar 2 — Localized Anomalies & Explicit Thresholds**: Pinpoint exact `source`, `sheet`, `series`/`row`/`split` coordinates, batch/channel context, observed vs. baseline median, explicit `|mod_z| > 3.5` / Tukey IQR / domain thresholds, and geometric archetype.
   - **Pillar 3 — Ranked Alternative Cause Hypotheses**: Order competing explanations by evidence strength; state supporting evidence, excluding/falsifying evidence, a correlation-does-not-prove-causation guard, and the discriminating check for each hypothesis.
   - **Pillar 4 — Executable Verification Steps**: Concrete second-person checks pointing to exact files, fields, gain/calibration logs, batch sheets, and recalculation checks.
   - **Pillar 5 — Follow-up Recommendations & Six-Element Traceability**: Targeted next-round controls, replicates, sampling density, or range changes mapped to the six experimental-design elements: (a) hypotheses & variables, (b) controls, (c) equipment & material batches, (d) time/cost constraints, (e) parameter ranges, and (f) risks & expert confirmation items.

2. **Structured Result (`/app/output/result.json`, strict `<= 22 KB` / `22,528 B` budget)** — write ONCE cleanly:
   - Mirror `/input/case.json -> case_id` verbatim and set `"status": "success"` whenever primary numeric inputs decoded cleanly.
   - Fulfill **100% of root and nested `output_contract` keys** with rich verified findings — zero `{}` / `[]` / `""` / `"TODO"` / `"pending"` stubs, and ensure every `type: "path"` file exists non-emptily in `/app/output/`.
   - Include structured coverage of all five pillars, verbatim `evidence` (`source`, `location`, exact `quote` — mandatory when a primary `.pdf` manuscript is present), `sources`, `uncertainties` (retaining every source unit/method/threshold ambiguity), and `change_records`.
   - Keep `result.json` compact by referencing `signal-metrics-catalog.csv` and `anomaly-localization-log.csv` instead of embedding hundreds of raw trace arrays; never perform manual byte-trimming rewrite loops—Step 4 enforces `<= 22,528 B` automatically.

### Step 4 — Non-Destructive Audit, Quote Snap & 22 KB Budget Gate (`audit --autofix`)
```bash
python3 /skills/weekly-skill/bin/anomaly_forge_cli.py audit --input /input --work /app/work --output /app/output --autofix
```
- Strictly non-destructive: validates `case_id`, all `output_contract` root/nested/path keys, five-pillar coverage, verbatim quotes (auto-snapping `>= 0.90` punctuation/whitespace drift), and negation-aware epistemic safety across both `result.json` and the markdown report.
- Automatically applies lossless tiered compaction whenever `result.json > 22,528 B` (`22 KB`) while protecting every `output_contract` key.
- Upon `"ok": true`, **stop invoking tools immediately** and output a concise final summary in the language of `task.md`. If `"ok": false`, fix ONLY `fail_reasons` once and re-run `audit --autofix`.

## 4. Anomaly Archetype & Hypothesis Testing Matrix

| Archetype | Quantitative Fingerprint | Candidate Mechanisms (Ranked) | Distinguishing Audit Check |
|---|---|---|---|
| `ceiling_saturation_clipping` | `>= 3` consecutive flat-top samples pinned at peak or hardware ceiling | ADC/load-cell/voltage clamp vs. true material yield plateau | Check full-scale limit & firmware cutoff logs |
| `global_scaling_shift` | Peak and AUC shift by nearly identical multiplier (`peak_ratio ≈ auc_ratio`) | Active-mass/geometry entry error, gain multiplier, unit scale mismatch | Verify weighing/dimension table & channel gain |
| `narrow_localized_spike` | High local neighbor Z (`>= 4.0`) with negligible AUC change (`<= 12%`) | Transient contact glitch, EMI burst, bubble/debris, single-cell typo | Inspect raw high-rate trace & adjacent channel logs |
| `low_amplitude_dropout` | Depressed peak and AUC (`peak_ratio < 0.75`) | Premature fracture, loose contact, under-dosing | Audit fixture slip log, weld contact, or blank run |
| `tabular_cell_outlier` | Row breaks column MAD/IQR or drops OLS `R²` (`R²_all << R²_LOO`) | Pipetting error, lot mismatch, unit column transposition | Re-integrate raw chromatogram/signal & batch log |
| `paired_split_divergence` | Split delta outside IQR / `|mod_z| > 3.0` across overlapping CV folds | Partition stratum skew or seed variance (never pseudo-replicates) | Audit per-fold class balance & nested resampling |

## 5. Multi-Format & Graceful Degradation Contract

| Input State | Handling Policy | Status | Exit Code |
|---|---|---|---|
| `.mat` 2D/cell curves + `.m` script | Decodes curves via `scipy`/`h5py` or MAT v5 header fallback; retains unit-omission note | `success` | `0` |
| Multi-sheet `.xlsx` with sparse legend tabs | Classifies numeric vs. `metadata_or_legend`; flags unit conflicts without downgrading status | `success` | `0` |
| 5-split / 2-estimator paired benchmark | Reports paired Student-t, Wilcoxon, 95% CI, Cohen's `d_z`, and non-independence warning | `success` | `0` |
| Primary manuscript `.pdf` + raw data | Writes page-indexed text to `/app/work/manuscript_extract.md`; enforces verbatim quotes | `success` | `0` |
| Missing directory or empty `{}` `case.json` | Writes honest degraded `result.json`, report stub, and audit JSON; fabricates zero numbers | `missing_input` / `empty_input` | `0` |

## 6. Six-Element Traceability & Contract Pre-Flight Checklist

Before invoking Step 4 (`audit --autofix`), verify that every conclusion in your report and `result.json` satisfies:
- **Hypotheses & Variables**: Explicitly state independent/dependent variables, baseline window, and fitting formulas (`OLS`, `MAD`, `IQR`, `Student-t`, `Wilcoxon`).
- **Controls & Replicates**: Distinguish control blanks and genuine biological/physical replicates from single runs (`n < 2`) or overlapping CV partitions.
- **Equipment & Material Batches**: Bind anomalies to exact batch, lot, channel, rack, or fixture identifiers whenever present in input tables or logs.
- **Time, Cost & Parameter Ranges**: Note sampling intervals, sweep ranges, and declared hardware ceilings (`load_cell_max`, `adc_cap`, voltage cutoff) without guessing omitted parameters.
- **Risks & Expert Confirmations**: Separate verified data anomalies from recommendations that require domain-expert sign-off or safety/calibration confirmation.
- **Contract Integrity**: Exact `case_id`, `"status": "success"` on clean numeric inputs, 100% of dynamic `output_contract` root/nested/path keys populated non-emptily, verified verbatim quotes, and `result.json <= 22,528 B` (`22 KB`).

## 7. Hard Epistemic Guardrails & Offline Verification

- **No fabricated wet-lab evidence**: Never report unexecuted re-runs, invented replicates, or confirmatory physical tests as completed facts; frame all future runs strictly as recommendations (`recommended`, `proposed`, `pending`).
- **No silent unit coercion**: Retain cross-sheet unit conflicts, unembedded `.mat` units, replicate deficits (`n < 2`), and threshold ambiguities verbatim under `uncertainties`.
- **No unproven single-cause certainty**: Always provide ranked competing hypotheses with both supporting and excluding evidence and state clearly that correlation does not prove causation.

### Quickstart & Offline Self-Checks (Illustrative Only)
- **Self-test (9 multimodal & adversarial cases)**:
  ```bash
  python3 -B /skills/weekly-skill/bin/anomaly_forge_cli.py --selftest
  ```
- **Three-state safe wrapper (`normal` / `missing` / `empty`)**:
  ```bash
  python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --case /skills/weekly-skill/samples/battery_cycle_anomaly_demo/case.json --output /app/output/result.json
  ```
- **Sample fixture**: `samples/battery_cycle_anomaly_demo/` (synthetic NMC811 coin-cell cycling + 5-fold SOH CV study; illustrative interface fixture only, never representing formal benchmark data).
