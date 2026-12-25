# Anomaly Diagnostic Playbook — Trajectory, Tabular & Paired Split Forensics

Use this guide when deeper quantitative disambiguation is required beyond `/app/work/forge_digest.md`.

## 1. Robust Dispersion & Threshold Policy

- **Default univariate gate**: Median Absolute Deviation (MAD) modified Z-score
  `mod_z = 0.6745 * (x - median) / MAD` with cutoff `|mod_z| > 3.5`, paired with Tukey fences `[Q1 - 1.5*IQR, Q3 + 1.5*IQR]`.
- **Zero-MAD fallback**: When `MAD == 0` (e.g., identical quantized repeats), rely on IQR fences and explicit flatline checks rather than dividing by zero or hallucinating normal scatter.
- **Case override precedence**: If `/input/case.json` or `/input/task.md` specifies explicit domain thresholds (such as USP 80% dissolution at 45 min or custom `outlier_z`), report BOTH the case-declared threshold and the robust statistical gate.

## 2. Outlier Archetype Fingerprinting (Never Lumped as Generic "Outlier")

Always differentiate the geometric signature of each anomaly before ranking cause hypotheses:

| Archetype | Quantitative Fingerprint | Primary Instrumental / Procedural Suspect | Falsifying Check |
|---|---|---|---|
| `ceiling_saturation_clipping` | >= 3 consecutive points pinned at `y_peak` or matching a declared hardware ceiling (`load_cell_max`, voltage clamp); AUC may appear artificially wide or elevated | ADC range cap, load-cell ceiling, detector saturation | Check instrument range setting / cutoff log; true physical yield shows smooth curvature and non-zero micro-noise |
| `global_scaling_shift` | Both `y_peak` and trapezoidal `AUC` shift by nearly the same multiplier (`peak_ratio ≈ auc_ratio`, typically > 1.25x) while curve shape matches peers | Active-mass/geometry entry mistake, gain setting mismatch, mg/mL vs ug/mL scale mix-up | Inspect sample weight/dimension sheet and gain factor in raw export |
| `narrow_localized_spike` | Sharp single-point jump (`local_neighbor_z >= 4.0`) with negligible AUC shift (`|AUC_ratio - 1| <= 0.12`) | Transient contact glitch, EMI burst, bubble/debris, single-cell transcription typo | Audit high-frequency timestamped raw trace and adjacent channels at the same timestamp |
| `low_amplitude_dropout` | Depressed `y_peak` and `AUC` (`peak_ratio < 0.75`) | Premature fracture, poor electrical contact, incomplete dosing | Inspect fixture slip log, cell tab weld, or blank check |
| `tabular_cell_outlier` | Single row/sheet reading breaks column MAD/IQR or degrades calibration OLS `R²` (`R²_all << R²_leave_one_out`) | Pipetting/dilution error, mis-labeled lot/channel, wrong unit column | Re-integrate raw chromatogram/absorbance file and check batch clustering |

## 3. With-Outlier vs Without-Outlier Sensitivity

For multi-curve populations (e.g., 197 bending runs or multi-cell cycling panels), report population `mean`, `SD`, and `CV%` **both including and excluding flagged trajectories**:
- A tiny mean shift (< 2%) paired with a large CV collapse (> 5x) proves that cohort variance is driven by a handful of localized anomalies rather than broad sample heterogeneity.
- Always retain flagged runs in the audit record; never silently delete data points.

## 4. Paired Multi-Split Computational Experiments (Anti-Pseudo-Replication Rule)

When evaluating 2+ estimators across `k` cross-validation or resampling splits (e.g., 5-split Iris or SOH CV benchmarks):
- Report per-split paired deltas `delta_i = B_i - A_i`, mean difference, SD, Cohen's `d_z`, 95% Student-t CI, paired t-test, and Wilcoxon signed-rank p-value (when `scipy` is available).
- **Mandatory methodological warning**: Overlapping training folds across CV splits violate sample independence. State clearly that split-level CIs reflect resampling sensitivity, not independent biological or physical replicates; prohibit claiming universal superiority when the 95% CI spans zero or `n` is small.
