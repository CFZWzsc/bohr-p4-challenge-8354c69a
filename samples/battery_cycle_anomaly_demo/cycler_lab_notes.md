# Coin-Cell Cycler Lab Notes (Demo Provenance Log)

- Instrument: 16-channel constant-current battery cycler operating between 2.80 V and 4.30 V at 25 degC.
- Hardware ceiling note: Channel firmware applies an emergency adc_cap = 205.0 when current-integrator overflow occurs on Batch_C rack slots; consecutive pinned readings indicate firmware clamping rather than genuine capacity recovery.
- Unit ambiguity note: Export headers record specific capacity in mAh/g, whereas manual weighing logs for Batch_C list raw cell capacity in mAh without confirmed active cathode mass verification.
- Experimental scope: No post-hoc wet-lab re-cycling or teardown replicates have been run for flagged cells CELL_B03, CELL_C02, or CELL_C04.
- Cross-validation note: The 5-fold SOH estimator benchmark shares overlapping training cells across folds and should not be treated as five independent physical batches.
