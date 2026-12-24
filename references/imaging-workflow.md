# Imaging workflow

Choose the branches required by the requested products:

```text
inspect -> select / optionally assemble
        -> plotms review and range validation, when needed
        -> optional self-calibration
        -> requested products
           continuum clean -> PB treatment / export -> QA
           optional continuum subtraction -> cube clean -> PB treatment / export -> QA
```

The continuum image and line cubes can run independently after shared inputs are ready. Before line imaging with self-cal solutions, verify they were applied to a line-preserving copy and each cube uses the intended column.

## Selection and optional assembly

- Match fields by ID, source identity, phase center and observation intent. Resolve all target pointings for mosaics. Inspect channel count, spectral frame and frequency coverage per selected field/SPW. Verify imported masks use the same spectral grids.
- `tclean` accepts multiple visibility files. Use them when selections and downstream tasks are compatible. If a task requires one MS, assemble with `concat` as appropriate. Check calibration provenance, array/polarization compatibility, phase centers, weights and flux consistency. After `split`, `concat`, regridding or any operation that may change field/SPW IDs or channels, inspect output mappings. Track associations by input identity and metadata, with explicit output IDs.
- For interferometer + single-dish projects, identify TP inputs separately. Consider `feather` (image-domain) or `sdintimaging` (joint imaging) when supported by the installed CASA version. Before combining, check matching brightness units, flux scale, spectral grid/frame, coverage, single-dish beam and PB convention. Record the method and overlap checks. [CASA image combination](https://casadocs.readthedocs.io/en/stable/notebooks/image_combination.html)

## Dirty diagnostic and science choices

- Use `tclean(niter=0)` to assess PSF, beam, PB and noise. Set `cell` to sample the expected beam, `imsize` to cover the field/mosaic, and choose a gridder for pointing geometry, field size and telescope. Tune weighting, taper, deconvolver and mask for angular resolution and emission morphology. Record diagnostic noise regions and use unit-consistent RMS for thresholds.
- **Continuum:** when emission is present, select usable line-free channels and honor existing flags. Use a project channel mask only if its provenance and coordinate mapping match. Otherwise review [visibility spectra with plotms](line-free-plotms.md). Track usable fraction and frequency span per SPW. For wide fractional bandwidth, consider multi-term synthesis and confirm which Taylor terms or spectral-index maps the user needs exported.
- **Spectral line:** select coverage of the rest frequency and requested velocity range, or use the supplied SPW/channel definition. For each output cube, set and record applicable `outframe`, `restfreq` and `veltype`, plus `start`, `width` and `nchan`. Validate gridded coverage and choose a channel width compatible with native resolution. Decide whether channel comparisons need a common beam.
- **Self-calibration:** use the phase-only loop below when a suitable continuum model and per-solution S/N are available.

## Phase-only self-calibration and evaluation

1. **Establish the baseline.** Run continuum `tclean` on selected line-free data. Retain the MS, model and image as round 0. Record peak, off-source RMS, peak/off-source RMS (image dynamic range by this definition) and integrated flux in a fixed aperture. Before solving, assess S/N sufficiency per proposed gain solution.
2. **Solve and apply a trial.** Start with `gaincal(calmode='p', solint='inf')` and an explicit reference antenna. Record `combine` and actual solve coverage. Solve with the current accepted image model. Apply the candidate with `applycal` to a private trial copy. Track input column and applied tables. For incremental rounds, promote the last accepted corrected data to DATA on a fresh solve/apply copy and apply only the new table. The runner permits one table per round. When combining SPWs, verify the explicit mapping and review flag changes before re-imaging.
3. **Re-image and compare.** Run `tclean` on trial-corrected data. Against the last accepted round, compare image S/N, dynamic range, peak, integrated flux, residual structure and RMS using the same visibility selection, imaging weights, evaluation regions and a comparable beam. Record solution-table S/N distribution and valid-solution fraction per antenna/SPW. Compare phase versus time before/after `applycal` on matched samples. For resolved or offset emission, inspect model-relative phase and account for flag-coverage changes.
4. **Accept, continue, or roll back.** If image S/N drops beyond measurement tolerance, reject and stop, retaining the last accepted MS, model, image and calibration chain. Retain round 0 if the first trial is rejected. Reject or pause for review if solution coverage, phase diagnostics or image fidelity are unacceptable. For meaningful improvement that passes checks, record acceptance and use that image as the next model. Try a shorter-`solint` phase-only round only when phase variation and expected solution S/N support it. Set comparison tolerances before trials. Stop when improvement is marginal.
5. **Promote the accepted calibration.** Apply only the accepted calibration chain to a line-preserving working copy when needed for cube imaging. Verify field/SPW mapping and downstream column. Keep rejected trials for review.

Run this as an agent-reviewed, explicitly staged loop. The current `selfcal-round` runner performs one solve/trial apply. Pass `accept: true` only with a private trial destination when testing candidates. Applied status records application to that trial copy. Record scientific acceptance after re-imaging and comparison, then extend the plan if another round is justified.

## Continuum subtraction

Use `uvcontsub` when the requested line product needs visibility-domain subtraction and suitable fit channels exist. Define the fit with the input MS's actual field/SPW IDs and native-channel line-free ranges. Explicitly include every imaged SPW. Check bounds, flags, frequency span and usable-channel fraction. Choose polynomial order from continuum/span evidence. Record incomplete fits or exclusions in the plan before running.

In CASA 6.6.1, `uvcontsub` writes subtracted visibilities to output `DATA`. SPWs omitted from dictionary `fitspec` may use all channels with the global fit order. Check installed version, output columns and fit statistics. Before cleaning, inspect post-subtraction spectra for residual continuum and line contamination. [CASA 6.6.1 uvcontsub](https://casadocs.readthedocs.io/en/v6.6.1/api/tt/casatasks.manipulation.uvcontsub.html)

## Runner and QA

- Use a fresh output prefix per independent execution. Reuse a CLEAN prefix only for intentional continuation with matching visibility inputs, spectral/spatial grid and other state-defining parameters. Record each change such as a new stopping threshold. Use the documented MPI launcher when the installed task and allocation support parallel imaging.
- Check each process result and its products. Verify MS readability, expected target data, selected IDs and usable columns. Check images for finite data in the usable footprint, expected dimensions, WCS, beam and unit. Inspect residuals/masks for sidelobes, unintended mask growth or flux truncation. For cubes, check channelwise noise or outlier channels and expected spectral coverage.
- Apply PB treatment appropriate to image type and task. Verify correction and valid footprint together. Measure noise in a documented region, distinguishing corrected-map noise from pre-correction diagnostic noise. Export requested products with `exportfits`. Verify on-disk FITS coordinates, axes, units and beam metadata. [CASA tclean](https://casadocs.readthedocs.io/en/stable/api/tt/casatasks.imaging.tclean.html)
- Record at least `stage`, `status`, `inputs`, `parameters`, `outputs`, `log`, `casa_version` and `qa` per stage. Identify inputs defensibly (e.g., verified immutable delivery/version plus MS metadata inventory). Record operator overrides and external detector versions. Planned or failed stages cannot supply validated downstream outputs.
