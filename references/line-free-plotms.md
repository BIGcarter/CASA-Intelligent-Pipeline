# Line-free channel review from visibilities

For a new line-free mask, start with an all-baseline `plot-spectra` run. It measures projected baseline coverage in kλ before plotting. Inspect `baseline_distribution.json` before choosing shorter baseline cuts. A supplied mask is usable after checking provenance, selection and channel grid. The final line cube remains a requested downstream science product.

## Export the evidence

- For each relevant MS/field/SPW, inspect projected baseline-length distribution, `sqrt(U² + V²)`, for selected cross-correlations. Record ranges and usable sample counts in candidate ranges, honoring flags/weights. Review arrays or configurations separately when several contribute.
- For each MS/field/SPW used to derive windows, export a native-channel `plotms` amplitude scatter and per-channel weighted-mean amplitude spectrum. Start with all baselines. If a line is unclear, progressively lower the `uvrange` upper limit. Choose cutoffs from measured coverage while retaining enough usable samples. Compare disjoint baseline ranges when useful to establish feature presence.
- Match MS, field, SPW, data column, scan, correlation and baseline selections between views. For each channel, average usable cross-correlation amplitudes for the weighted spectrum and report weights. Plot one amplitude trace per baseline panel. Omit real/imaginary components. Zoom candidate channels to set boundaries.
- Preserve native channel indexing by disabling channel averaging in boundary plots. In a sidecar, record MS identity, visibility column, fields, SPW, scans, correlation products, baseline selection, averaging and CASA version.
- Use `showgui=False` with a supported plotting runtime. Validate PNG generation in the actual batch environment. If endpoints are hard to read reliably, export targeted Locate text data or an enlarged native-channel plot. Include field/SPW and native-channel information.

## Select, validate and apply

The agent reviews both views together. Use the scatter for sample spread, sparse coverage and outliers. Use the weighted spectrum for candidate peaks, wings and surrounding baseline. Features may be clearer in the weighted view. Confirm the scatter and usable sample coverage support the interpretation. For each MS/field/SPW, record candidate line ranges, wider guard bands if any, and accepted line-free ranges as inclusive, zero-based native channels, referencing both plots. Mark each selection accepted or uncertain. If evidence is ambiguous or sparse, request a targeted view and keep affected downstream stages pending until confidence is adequate.

A deterministic validator should check MS/grid identity, bounds, ordering, overlap, flagged/unsupported channels, usable count and fractional coverage, and span across the SPW. Apply imaging-plan thresholds. Compile accepted windows into the consuming task's exact selection, including per-field/SPW `fitspec` for `uvcontsub`. Recheck identity after split, concatenation or regridding. Explicitly handle an absent window before fitting or flagging.

For continuum imaging, pass the accepted selection to the imaging task. For continuum subtraction, use it as the fit domain and retain requested line channels. If self-cal requires line exclusion, use a selected continuum solve input or a working copy with explicit flagging. Keep the line-preserving dataset for applying accepted calibration and later line imaging.

[CASA plotms task](https://casadocs.readthedocs.io/en/stable/api/tt/casaplotms.plotms.html)
