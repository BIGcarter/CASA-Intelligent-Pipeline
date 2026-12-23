# Channel review and flagging tasks

`scripts/workflow_channels.py` exposes `plot_spectra(params, out)`,
`validate_linefree(params, out)` and `flag_line(params, out)`. Pass a parameter
dictionary and a pre-created empty directory separate from the input MS.
Each writes artifacts there and returns a JSON-safe dictionary. CASA imports
are lazy. CLI equivalents take JSON files.

```sh
python scripts/workflow_channels.py plot-spectra plot-params.json run/plots
python scripts/workflow_channels.py validate-linefree validate-params.json run/linefree
python scripts/workflow_channels.py flag-line flag-params.json run/flagged-copy
```

## `plot-spectra`

**Required parameters and options**

```json
{
  "ms": "/data/calibrated.ms",
  "field_spw": [
    {"field_id": 0, "spw_id": 3},
    {"field_id": 1, "spw_id": 3}
  ],
  "data_column": "CORRECTED_DATA",
  "scan": "",
  "correlation": "",
  "antenna": "",
  "timerange": "",
  "uvrange": "",
  "avgtime": "30s",
  "plotrange": [0, 255, 0, 1.2],
  "export_text": false,
  "plot_timeout_seconds": 180
}
```

Use `field_spw` pairs or the Cartesian product of `field_ids` and `spw_ids`.
Supported columns are `DATA`, `CORRECTED_DATA`, `MODEL_DATA` and `FLOAT_DATA`.
`avgtime` allows time averaging. Channel averaging stays off for a zero-based
native-channel x-axis. Optional `plotrange` uses `[xmin, xmax, ymin, ymax]`
in channels and amplitude. `export_text: true` exports all plotted sample
values, beyond the interactive Locate subset.

Each CASA `plotms` call runs under `sys.executable` in a child process with
`plot_timeout_seconds` limiting each call. Logs capture stdout/stderr under `out`. Outputs include per-export
logs, a PNG and JSON sidecar per field/SPW, and `plot_spectra.json`.
Pass its `identity` (resolved MS path, row count, visibility column, selected
fields and phase centers, selected SPW channel-grid hashes) in the reviewed
selection to `validate-linefree`.

## `validate-linefree`

**Required parameters and options**

```json
{
  "ms": "/data/calibrated.ms",
  "data_column": "CORRECTED_DATA",
  "expected_field_spw": [
    {"field_id": 0, "spw_id": 3},
    {"field_id": 1, "spw_id": 3}
  ],
  "line_free_selection": {
    "identity": {"copy the identity object from plot_spectra.json": "..."},
    "windows": [
      {
        "field_id": 0,
        "spw_id": 3,
        "ranges": [[0, 39], [180, 255]],
        "decision": "accepted",
        "evidence": ["plots/field-0000_spw-0003.png"]
      },
      {
        "field_id": 1,
        "spw_id": 3,
        "ranges": [[0, 39], [180, 255]],
        "decision": "accepted",
        "evidence": ["plots/field-0001_spw-0003.png"]
      }
    ]
  },
  "thresholds": {
    "min_channels": 30,
    "min_usable_fraction": 0.5,
    "min_channel_usable_fraction": 0.1,
    "min_span_fraction": 0.5
  },
  "fitorder": 0
}
```

`expected_field_spw` must exactly match reviewed pairs. Each window requires
`decision` set to `accepted`, evidence references and one or more sorted,
non-overlapping, inclusive zero-based `[start, end]` ranges. Missing or
unresolved windows stop validation. Identity must exactly match current MS
path, row count, field names and phase centers, selected SPW grid hashes,
correlations and visibility column. Redo plots and decisions after split,
concatenation, regridding or any other input change.

For a trusted external mask without plots, omit `identity` only with
`"bind_identity": true` and a nonempty `"mask_provenance"` string identifying
the source and confirming native field/SPW grid mapping. After path, channel
bounds, flags, data and threshold checks, validation binds accepted ranges to
the current MS (`identity_bound: true`). Keep provenance in the run record
because validation cannot independently prove the source grid.

Validation checks native bounds and selected visibility cells, excluding
flagged, row-flagged or non-finite samples from usable counts.

- `usable_fraction` measures usable cells among all selected cells.
- `minimum_selected_channel_usable_fraction` is the lowest usable fraction across selected channels.
- `span_fraction` divides inclusive low-to-high channel span by SPW channel count.

All thresholds are required. Use 0–1 except for positive integer `min_channels`.
Integer `fitorder` must satisfy 0 ≤ order < selected channel count. Threshold
failure writes a validation report and raises.

Success writes `per_window` metrics and CASA 6.6+ `fitspec` keyed by field
then SPW in `validate_linefree.json`.

```json
{
  "0": {"3": {"chan": "0~39;180~255", "fitorder": 0}},
  "1": {"3": {"chan": "0~39;180~255", "fitorder": 0}}
}
```

Pass `fitspec` with exact field/SPW coverage to continuum subtraction.
`continuum_spw_by_field` maps field IDs to compact CASA SPW/channel strings
for continuum imaging. Downstream `line_free_selection` includes MS path,
bound identity, accepted windows with `nchan`, `fitorder` and `fitspec`.

## `flag-line`

Default is dry-run. Set `dry_run` to `false` to flag explicit line ranges
on a private copy. Never run `flagdata` on the supplied MS.

```json
{
  "ms": "/data/calibrated.ms",
  "data_column": "CORRECTED_DATA",
  "identity": {"copy the identity object from plot_spectra.json": "..."},
  "line_ranges": [
    {"field_id": 0, "spw_id": 3, "ranges": [[40, 179]]}
  ],
  "dry_run": true,
  "working_copy_name": "line-excluded.ms"
}
```

Use inclusive native-channel ranges. Required `identity` must match selected
fields and SPWs in the current MS. Apply rejects source-tree symlinks to
prevent linked writes, copies the entire MS under `out`, runs CASA `flagdata`
there and verifies every requested cell is flagged. Results record planned
selections, copy path and before/after flag counts.

## Result contract

Success returns `task`, `status`, parameters, output references and
`result_file` path. Plot and validation include CASA version and MS identity.
`flag_line` reports
`input_mutation: "none; apply mode targets only a private output copy"`.

Failures (invalid selection, CASA failure, identity mismatch or threshold
failure) raise to the runner. With enough context, tasks write a JSON error
or validation report under `out`.
