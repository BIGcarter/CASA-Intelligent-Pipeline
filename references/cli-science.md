# Science-stage CLI contract

`scripts/workflow_science.py` implements the science stages. Import it from the
active CASA Python environment. CASA packages load only when needed. Each
function has signature `stage(params: dict, out: pathlib.Path) -> dict`, with
`out` already existing and empty. Results contain only JSON-safe values.
Precondition, CASA task, or artifact-check failures raise an exception for the
runner to mark the stage failed.

Functions accept CASA task keyword arguments directly unless a stage documents
a nested mapping. Wrappers add exact task selections, output paths, and checks,
and record them in each result.

## `image_continuum`

Required `params` keys

- `vis` takes one MS path or a non-empty list of paths.
- Set `field` and `spw` explicitly. Neither defaults to all.
- Choose a `datacolumn` present in every MS from `data`, `corrected`, `model`,
  `float_data` or `lag_data`.

Other keys pass to `casatasks.tclean`. The wrapper sets `specmode='mfs'`, puts
the output prefix under `out`, and enforces `savemodel='none'` to prevent writes
to an input MS. `name` sets the single-component output prefix (default
`continuum`). For `deconvolver='mtmfs'` or `nterms > 1`, it checks
`.image.tt0` and `.psf.tt0`. Otherwise it checks `.image` and `.psf`. Both must open as
CASA images with finite statistics.

## `image_cube`

Uses the same `vis`, `field`, `spw`, and `datacolumn` keys and direct `tclean`
keyword pass-through. It also requires explicit `start`, `width`, and positive
`nchan`. It sets `specmode='cube'` and enforces `savemodel='none'`. The image must
have the requested channel count on CASA's fourth axis. The cube and PSF must
open with finite statistics. Supply applicable task values such as `restfreq`,
`outframe`, `veltype`, `cell`, `imsize`, `weighting`, `deconvolver`, and
stopping criteria explicitly.

## `selfcal_round`

Supply `vis`, explicit boolean `accept` and required `gaincal` arguments
`field`, `spw`, `solint` and `refant`. Add `calmode`, `gaintype`, `combine`
or other solve parameters as needed. Defaults are phase-only `calmode="p"`
and `minsnr=3.0` as a starting solution S/N cut. Review actual coverage and
record reasons for changes. The wrapper copies the input to
`out/private.ms` before solving. Require nonzero `MODEL_DATA` or supply
a CASA `model_image` for `ft` to load into that private copy.

- False returns the solve copy and calibration table without applying solutions.
- True requires `apply_vis`, copied to `out/applied.ms` before `applycal`.
  Only this round's table serves as `gaintable`. Nest other keywords in
  `applycal`. Override solve selections with `apply_field` and `apply_spw`
  for the target as needed. With `combine` containing `spw`, supply
  `applycal.spwmap` explicitly, indexed by target SPW ID. For example,
  `[0,0,2,2]` maps target IDs 0–3 to solution IDs 0 and 2 in pairs. Verify
  actual groups against observation metadata. Every selected target must
  map to an SPW with at least one unflagged solution. Check time, antenna and
  field coverage separately.

The historical `accept` parameter authorizes trial application only. A successful
application returns `trial_applied` (formerly `accepted_applied`). Compare the
trial image with the last accepted image before recording a decision. Never
promote a rejected trial model. The runner compares `flagdata` summaries on
the apply selection and saves `apply_flags.json`. By default, an increase in flagged
fraction is recorded and the trial proceeds to imaging. Evaluate changes in
coverage alongside image noise, flux and residuals. Only set `max_flag_increase`
when a project requires a hard limit on the absolute increase in fraction
([0, 1]). Exceeding that explicit limit stops the trial with `data_loss`.
Inspect per-SPW losses separately since the net fraction can hide them.

Both copies stay separate from supplied MSs. Optional `max_flagged_fraction`
sets a hard solution-table flag fraction limit. Results record `acceptance_note`.

## `subtract_continuum`

Required keys

- `vis` identifies the single MS reviewed for line-free windows.
- Set `datacolumn` explicitly (`data`, `corrected`, `model`, `float_data` or
  `lag_data`). It must match both MS and selection identity.
- Pass the validator's accepted `line_free_selection` including `ms`, `identity`,
  `fitorder`, `fitspec`, `windows` and `validation_report`. Keep the original successful report on disk. Rerun validation after changes to flags or visibility values.
- List every fit/subtraction pair in non-empty `required_field_spws` as
  `[field_id, spw_id]` or `{ "field_id": ..., "spw_id": ... }`.

Against the live MS, the wrapper verifies selected field names, SPW channel
counts, native frequency-reference codes, channel-grid SHA-256 fingerprints,
current source column, and field/SPW availability. Each required pair needs an
accepted window whose inclusive native-channel ranges are within current SPW
bounds. The selection may contain other reviewed pairs.
`required_field_spws` chooses the subset. The wrapper rebuilds its nested CASA
`fitspec` and compares it with the validator's compiled `fitspec`.

To avoid CASA's all-channel fallback for an omitted fit, pairs are grouped by
identical SPW sets. Each call selects exactly one field group and SPW set, so
every selected field/SPW combination has an explicit `fitspec` entry. A
non-rectangular pair set creates separate output MSs (for example,
`continuum_subtracted_group1.ms`). A rectangle creates one. Each output must
be readable, non-empty, and contain `DATA`, the current CASA column for
subtracted visibilities. `name` changes the output basename. Other supported
`uvcontsub` arguments, such as `scan`, `intent`, `fitmethod`, or `fitmode`
where accepted by the installed CASA version, pass through directly.

## `export_products`

`products` (or `images`) is a non-empty list of CASA image paths or objects
with an `image` path and optional `fits` basename. Default FITS names strip
trailing `.image` (or `.image.tt0`) and append `.fits`. Optional `exportfits`
is a nested dictionary of CASA `exportfits` keywords.

Optional `pbcor` is a nested `impbcor` keyword mapping with `pbimage` and
optional values such as `cutoff` and `mode`. Supply it globally or per product.
The corrected CASA image and FITS file go under `out`. The FITS file is checked
for dimensions, spatial WCS, finite sampled pixels, and beam metadata when
`require_beam=True`. Beam metadata may be in the primary header or a valid FITS
`BEAMS` binary-table extension. For wideband MT-MFS products needing spectral-index correction, choose the appropriate wideband PB task and export its
products explicitly. `impbcor` here applies one PB image.

## `qa`

`products` is a non-empty path list. `expected_type` may be `auto`, `fits`,
`casa-image`, or `measurement-set`. `auto` identifies FITS by suffix and CASA
products by table layout. FITS checks cover spatial WCS, dimensions, requested
beam metadata, and finite sampled data. CASA images are opened and checked for
shape and finite min/max/RMS. MSs are opened and checked for rows, columns,
`FIELD`, and `SPECTRAL_WINDOW`. `require_beam=True` makes beam metadata
mandatory. Optional `minimum_channels` sets the minimum spectral-axis length
for image products. QA writes no product files but requires its own empty `out`
directory for the uniform stage contract.
