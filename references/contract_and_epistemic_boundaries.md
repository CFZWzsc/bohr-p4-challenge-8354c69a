# Output Contract Binding, 22 KB Budget & Epistemic Honesty Boundaries

Consult this reference when finalizing `/app/output/experiment-interpretation-report.md` and `/app/output/result.json`.

## 1. Dynamic `output_contract` & Six-Element Traceability

1. **Exact `case_id` & `status`**:
   - Mirror `/input/case.json -> case_id` character-for-character.
   - Set `"status": "success"` whenever primary experimental inputs decoded cleanly. Reserve `"partial"` strictly for genuinely unreadable or missing primary measurements (never for sparse workbook legend tabs). Use `"missing_input"` or `"empty_input"` on degraded runs.
2. **100% Contract Key Fulfillment**:
   - Populate EVERY root key and EVERY required nested key declared in `/input/case.json -> output_contract`.
   - Zero empty `{}` / `[]` / `""` or placeholder tokens (`TODO`, `TBD`, `pending`).
   - Every `{"type": "path", "value": "<filename>"}` entry must point to a real non-empty file inside `/app/output/`.
3. **Five-Pillar + Six-Element Mapping**:
   - Cover all five rubric sections: (1) Result Trends & Baseline/Fit, (2) Localized Anomalies & Explicit Thresholds, (3) Evidence-Ranked Alternative Causes (supporting evidence + excluding evidence + correlation != causation), (4) Executable Second-Person Verification Steps, (5) Follow-up Experimental Recommendations.
   - Trace conclusions back to the six experimental-design elements: hypotheses & variables, control groups, instruments & material batches, time/cost constraints, parameter ranges, and risks/anomalies plus items requiring expert confirmation.

## 2. `result.json <= 22 KB` (`22,528 B`) Budget Discipline

- Put exhaustive narrative prose, multi-sheet commentary, and detailed six-element tables inside `/app/output/experiment-interpretation-report.md`.
- Keep `/app/output/result.json` dense, structured, and strictly `<= 22,528` bytes:
  - Reference `signal-metrics-catalog.csv` and `anomaly-localization-log.csv` for full row-level dumps instead of pasting hundreds of raw trace arrays into JSON.
  - Keep top localized anomalies, sensitivity metrics, ranked hypotheses, concise verification actions, and verbatim source quotes crisp.
  - Never iterate with manual rewrite loops to shave bytes; run `audit --autofix` once so the deterministic tiered compactor trims verbose strings safely without dropping any `output_contract` key.

## 3. Verbatim Grounding & Hard Epistemic Red Lines

- **Verbatim quotes**: Every `quote` in `evidence` must appear verbatim in `/input/` source documents (exact `source` + `location`). When a primary `.pdf` manuscript is present, include at least one verified verbatim quote.
- **Zero fabricated wet-lab evidence**: NEVER claim that new wet-lab re-runs, physical replicate assays, or follow-up experiments were already executed or yielded confirmatory measurements. Phrase all follow-up tests strictly as recommendations (`recommended`, `proposed`, `pending`).
- **Zero unproven single-cause certainty**: NEVER assert a 100% proven sole causal mechanism from observational readings alone; always present competing alternative hypotheses and specify the exact discriminating log audit or control test that separates them.
