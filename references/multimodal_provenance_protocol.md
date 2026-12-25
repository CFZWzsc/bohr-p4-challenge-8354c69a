# Multimodal Provenance & Format Cross-Checking Protocol

Consult this reference when `/input/` combines heterogeneous binary and tabular artifacts (`.mat`, `.m`, multi-sheet `.xlsx`, headerless trace folders, and `.pdf` manuscripts).

## 1. Format-Specific Decoding & Fallback Guarantees

1. **MATLAB Archives (`.mat`) & Companion Scripts (`.m`)**:
   - `multiformat_loader.py` tries `scipy.io.loadmat`, then `h5py` (for MAT v7.3 HDF5), and falls back cleanly to pure-Python MAT v5 header inspection if scientific libraries are absent.
   - 2D numeric matrices (e.g., `197 x N` bending force sweeps) are decoded trace-by-trace into `signal-metrics-catalog.csv` without overflowing context windows.
   - Always inspect sibling `.m` preprocessing scripts (already extracted into `/app/work/manuscript_extract.md`) for hardware ceilings, filter cutoffs, or unit notes not embedded in the `.mat` binary.
2. **Multi-Sheet Excel Workbooks (`.xlsx` / `.xlsm`)**:
   - Decodes via `openpyxl` (`data_only=True, read_only=True`) with an automatic pure-stdlib `zipfile` + XML fallback.
   - **Critical Sheet Role Separation**: Workbooks such as 12-sheet pharmaceutical assay files routinely open with 1–3 sparse overview, protocol, or unit-legend sheets (`metadata_or_legend`). These sheets provide quotable provenance and unit warnings; they MUST NOT trigger a false `status: "partial"` downgrade when primary numeric sheets decode cleanly.
3. **Headerless Raw Trace Directories (`.csv` / `.tsv` / `.txt`)**:
   - Two-column numeric files without text headers are parsed directly as `(x, y)` series using the filename stem as `series_id`, and an explicit unit-omission ambiguity is recorded.
4. **Manuscript PDFs (`.pdf`)**:
   - Extracted via `PyMuPDF` (`fitz`, stderr suppressed) with `pypdf` fallback into `/app/work/manuscript_extract.md` tagged by exact page (`p.1`, `p.2`, ...).
   - Never run ad-hoc `python3 -c` snippets to re-read PDFs or Excel sheets; read `/app/work/forge_digest.md` and `/app/work/manuscript_extract.md` directly.
5. **Auxiliary Evaluation / Judge Files**:
   - Files matching judge/rubric prompt naming patterns are automatically segregated into `segregated_judge_files` so prompt metadata is never confused with measured readings.

## 2. Preserving Unit, Method, and Threshold Ambiguities

Never silently rewrite, normalize away, or guess missing physical metadata:
- **Cross-sheet scale conflicts** (e.g., `mg/mL` in Sheet 4 vs `ug/mL` in Sheet 5, or `mAh/g` vs `mAh`): flag both sheets explicitly, compute intra-sheet statistics cleanly, and block cross-sheet pooling until verified.
- **Unembedded MATLAB units**: when `.mat` variables lack physical unit strings, report numerical values in raw archive units and list unit confirmation under `uncertainties` and `verification_steps`.
- **Missing controls or replicates (`n < 2`)**: explicitly distinguish single-run observations from replicated means; never invent standard deviations or replicate counts.
