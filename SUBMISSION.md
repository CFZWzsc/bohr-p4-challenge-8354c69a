# LabTraceAudit — Wave-4 (R0034) Split-Turn Submission Summary

## Problem Addressed

Laboratory evaluation bundles routinely mix heterogeneous exports: wide or long curve files, multi-sheet workbooks combining raw measurements with sparse legend tabs, paired cross-validation splits, instrument calibration logs, MATLAB archives, and reference PDFs. Single-pass automation risks either missing domain reasoning depth or losing quantitative accuracy across long traces, while ungrounded prose risks hallucinating numbers, hiding unit omissions, or claiming causality from correlation.

## Paradigm-1 Split-Turn Architecture

`LabTraceAudit` refactors the audit pipeline into a clean-room **Paradigm-1 Split-Turn LLM** workflow inside `scripts/lab_audit_core/` driven by `scripts/run_skill.py` (top-level `try/except -> exit 0`):

1. **`readers.py`**: Pure-Python-fallback ingestion of `.csv`/`.tsv`/`.txt` (wide, long, headerless), `.xlsx`/`.xlsm` (`openpyxl` or ZIP/XML fallback), `.mat` (header probe fallback), `.pdf` (`fitz`/`pypdf` fallback), and `.m`/`.log`/`.md` notes producing line-numbered `L<n>` calibration clues and ceiling declarations. Normalizes entity aliases and isolates `judge`/`rubric` auxiliary files.
2. **`metrics.py`**: Exact deterministic profiling for 3-point consecutive flat-top clipping, neighbor reversal spikes, cross-sectional per-timepoint `mod_z` spikes (e.g., `R2_B03`), global scaling shifts, dropouts, with/without flagged-series CV sensitivity, calibration OLS/LOO `R^2`, and paired-CV statistics (exact scientific `p`, flagged-fold sensitivity, Wilcoxon `n=5` minimum attainable `p=0.0625` caveat, `degenerate_variance_caveat`, and `iqr_vs_mod_z_conflicts`).
3. **`emitter.py`**:
   - **Turn-1 (`extract`)**: Emits differentiated deterministic CSVs (`trace-metrics-summary.csv` vs. `signal-metrics-catalog.csv`), `detected-anomalies-table.csv`, `workbook-and-splits-inventory.json`, and bounded `<= 6 KB` chunks under `/app/work/lab_v4_*.json` marked `status: "partial"` (no terminal `result.json` emitted on Turn-1).
   - **Turn-2**: Agent reads the bounded JSON chunks via `read_file`.
   - **Turn-3A/3B**: Agent writes compact structured mechanism synthesis (`/app/work/lab_v4_synthesis.json`, `<= 10.5 KB`) and deep troubleshooting prose (`/app/output/analysis-interpretation-report.md`, `<= 10.5 KB`).
   - **Turn-4 (`finalize`)**: Non-destructively merges deterministic math with LLM synthesis, verifies quotes verbatim and numeric references against ground truth (`quote-audit.json`), upgrades status to `"success"` with zero `"partial"` residue, enforces `result.json` within `100..20,500 B`, scrubs host paths, and prints `{"ok": true, "signal": "DONE_STOP_NOW"}`.

## Verification

- Clean-room synthetic demo (`examples/catalysis_kinetic_demo/`) exercises clipping, transient spike (`R2_B03`), scaling shift (`R2_B04`), paired 5-split CV sensitivity, and `L<n>` calibration log clues.
- Built-in `--selftest` executes the full 4-turn mock pipeline (Turn-1 `partial` chunks `<= 6 KB`, mock Turn-3A/3B synthesis with deliberate `partial` injection, Turn-4 merge/scrub/`DONE_STOP_NOW`, verbatim quote audit, CSV differentiation, zero host-path leaks, and graceful missing/empty input handling).
