# Illustrative Task: Photocatalytic Degradation Kinetics & Paired Estimator Audit

Note: This synthetic dataset is an illustrative demonstration fixture and not an official evaluation case.

## Objective
Interpret 18 reactor absorbance-time traces (`kinetic_traces.csv`, 3 catalyst calcination batches x 6 optical channels, sampled every 10 min from 0 to 110 min) together with a 5-split paired computational benchmark (`paired_cv_splits.csv`) comparing two apparent rate-constant predictors (`Mechanistic_ODE_Ridge` vs `Gradient_Boost_Kinetic`) and instrument bench notes (`lab_notes.md`).

## Required Deliverables
1. Summarize kinetic decay trends, inflection points, plateau windows, and baseline deviations.
2. Localize abnormal channels/batches using robust MAD (`|M| > 3.5`), Tukey IQR fences, and detector saturation checks.
3. Rank candidate root causes with supporting vs excluding evidence and explicit correlation-vs-causation cautions.
4. Provide actionable verification steps and next-round experimental controls without fabricating unperformed wet re-runs.
5. Report complete SAMPL 5-tuple statistics for the 5-split paired estimator comparison and retain all source unit/threshold ambiguities.
