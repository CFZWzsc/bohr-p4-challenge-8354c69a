# Illustrative Demo Task — Coin-Cell Cycling Trajectory & Paired SOH Estimator Audit

*(Synthetic demonstration case for interface verification; does not represent formal benchmark data.)*

## Objective
Interpret the provided 12-cell lithium-ion cycling dataset (`cell_capacity_cycles.csv`), 5-fold state-of-health (SOH) regression comparison (`soh_estimator_cv_splits.csv`), and laboratory cycler log (`cycler_lab_notes.md`). Deliver an auditable five-part interpretation covering:

1. **Result Trends & Baseline Sensitivity**: Quantify capacity fade trends across cycles 1–15, compare cohort peak/CV sensitivity with and without flagged cells, and summarize paired `ridge_mae_pct` vs `gbr_mae_pct` differences with explicit resampling non-independence notes.
2. **Localized Anomalies & Thresholds**: Pinpoint exact cell IDs, cycle indices, batch tags, and CV folds that breach `|mod_z| > 3.5`, Tukey IQR, or flat-top saturation rules, distinguishing spike, scaling, and clipping fingerprints.
3. **Evidence-Ranked Alternative Cause Hypotheses**: Rank competing instrumental and sample-prep hypotheses with supporting evidence, excluding evidence, and correlation-vs-causation warnings.
4. **Executable Verification Steps**: Provide second-person log and raw-export checks tied to exact IDs and files.
5. **Follow-up Experimental Recommendations & Retained Ambiguities**: Recommend next-round controls/replicates and retain all documented unit ambiguities (`mAh/g` vs `mAh`) without fabricating wet-lab re-tests.
