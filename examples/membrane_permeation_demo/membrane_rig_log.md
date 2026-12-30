# Nanofiltration Cross-Flow Rig Log (Synthetic Demo Provenance)

- Operating conditions: 4-cell parallel cross-flow filtration skid at 8.0 bar TMP and 25 degC using 1000 ppm Na2SO4 feed.
- Flowmeter ceiling note: Inline Coriolis flowmeter applies a firmware flowmeter_cap = 180.0 LMH on Cell_P4; consecutive flat readings pinned at 180.0 indicate sensor overflow clamping rather than physical membrane breakthrough.
- Active-area metadata warning: Exported flux headers report LMH (L/(m2*h)), whereas manual permeate balance logs for Lot_3 record raw volumetric flow in mL/min without confirmed active membrane area verification (nominal 24.0 cm2 vs 12.5 cm2 O-ring insert).
- Epistemic scope: Post-hoc SEM cross-section teardown and dye-integrity re-tests on MEM_L2_P3, MEM_L3_P1, and MEM_L3_P4 were not performed (`not_done`); feed pressure transducer drift SD is not reported (`not_reported`).
- Resampling note: The 5-fold flux predictor comparison shares overlapping training coupons across folds and must not be treated as five independent physical filtration campaigns.
