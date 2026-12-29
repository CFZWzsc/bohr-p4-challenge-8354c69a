# Bench Log & Instrument Notes (Photocatalysis Run K-2026-04)

- Spectrophotometer optical upper range limit: 4.500 AU (ADC detector saturation clips any absorbance >= 4.500 AU).
- Channel CH4 in Batch B2 (`CAT_B2_CH4`) was flagged by the operator for suspected cuvette optical path misalignment or undiluted stock injection prior to illumination.
- Batch B3 calcination log: furnace zone-2 thermocouple showed transient drift (+18 C) during ramp, though channels CH1, CH3, CH4, CH5, and CH6 in Batch B3 remained consistent with Batches B1 and B2; only `CAT_B3_CH2` exhibited low initial absorbance (0.92) and rapid floor collapse.
- Unit ambiguity note: reactor feed stock sheet specifies nominal concentration in `mM`, whereas the online autosampler header exports uncalibrated absorbance (`AU`) without an explicit molar extinction coefficient (`epsilon`) calibration table; conversion to `umol/L` is not reported.
- Verification status: blank dark-control stability curves and post-run ICP-MS leaching checks were not performed (`not_done`) during this batch run, and detector baseline drift standard deviation is not reported (`not_reported`).
