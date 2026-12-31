# Demo Task: Catalytic Conversion Kinetics Anomaly Audit

Interpret the synthetic batch-reactor conversion traces (`reactor_yield_traces.csv`), paired 5-split surrogate benchmark (`cv_benchmark_splits.csv`), and instrument note (`bench_calibration_log.md`).

Deliver:
1. Overall kinetic trends, baseline fitting method, and with/without-outlier cohort CV sensitivity.
2. Exact anomaly localization (series id, row/time coordinate, observed value, reference median, explicit threshold, and anomaly class).
3. Evidence-ranked cause hypotheses with supporting evidence, falsifying evidence, and correlation-vs-causation caveats.
4. Second-person executable verification checks tied to raw logs and batch sheets.
5. Follow-up experiment recommendations without fabricating unexecuted lab runs.
