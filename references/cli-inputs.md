# CASA workflow input stages

`scripts/workflow_inputs.py` provides workflow-runner entry points with the
signature `function(params: dict, out: Path)`. Pass JSON-compatible parameters
and a unique, already-created, empty output directory. Functions resolve
relative input paths from the process working directory, keep generated
artifacts under `out`, return JSON-safe dictionaries, and raise on failure.
They never select targets implicitly.

CASA imports are lazy. `inspect_ms` and `compare_spw` need CASA 6 `casatools`.
`listobs` and `prepare_ms` also need CASA 6 `casatasks`. `listobs-summary`
requires only `awk` on `PATH` and runs without CASA.

## `inspect_ms`

Inventory Measurement Sets using `scripts/inspect_ms.py`.

```json
{"measurement_sets": ["/data/one.ms", "other.ms"]}
```

`measurement_sets` is a non-empty path list. For one path, `ms` also works. The result
includes the CASA version, per-MS field/intent/SPW metadata, an `errors` list,
and the `inspect-ms.json` path. On any input failure, the stage saves readable
results there before raising.

## `listobs`

Run CASA `listobs` for one or more MSs, saving each report under the output directory.

```json
{"ms": "/data/one.ms", "verbose": true}
```

Supply one `ms` path or a `measurement_sets` list. `verbose` defaults to
`true`. Each `reports` entry retains its MS path and report. Pass
`artifacts.listobs_reports` to `listobs-summary`. For one MS,
`artifacts.listobs_report` also points to its report.

## `listobs_summary`

Extract the `Fields` and `Spectral Windows` sections from existing listobs
reports with `scripts/listobs_sections.awk`.

```json
{"reports": ["/run/a/listobs.listobs", "b.listobs"]}
```

`reports` is a non-empty list of report paths. One path is also accepted. The
result points to `listobs-sections.txt` and `listobs-summary.json`.

## `compare_spw`

Compare exact channel-bin frequency intervals for selected field/SPW pairs.
Each input identifies a field and one or more SPWs. IDs are local to that MS.

```json
{
  "inputs": [
    {"ms": "/data/one.ms", "field_id": 2, "spw_ids": [0, 1]},
    {"ms": "/data/two.ms", "field_id": 0, "spw_ids": [3]}
  ]
}
```

At least two inputs are required. Each channel interval is
`CHAN_FREQ +/- abs(CHAN_WIDTH)/2`. Adjacent or touching bins merge. The
`compare-spw.json` result contains selected input metadata, each SPW's
intervals, pairwise overlaps, overlap bandwidths and fractions of each
selected bandwidth, plus median signed channel spacing. All selected SPWs must share
the same native `MEAS_FREQ_REF` code. Otherwise, the function raises an error
naming the codes. For mismatches, first regrid or transform to a caller-chosen
common frame. Overlaps use the native stored channel grids, with no epoch
or direction correction. Thus, same-frame TOPO grids from different dates are
compared as stored.

## `prepare_ms`

Use CASA `split` to create a private MS of caller-selected fields and SPWs.
This stage never edits the input MS.

```json
{
  "ms": "/data/one.ms",
  "field_ids": [2],
  "spw_ids": [0, 1],
  "datacolumn": "corrected",
  "keepflags": true
}
```

`ms`, non-empty `field_ids`, non-empty `spw_ids`, and `datacolumn` are required.
`datacolumn` is `data`, `corrected`, `model`, `float_data`, or `lag_data`.
Optional boolean `keepflags` defaults to `true`. Each selected field must have
a selected SPW, and every selected SPW must occur in the selected fields. The
result includes the input selection, output inventory, and paths to
`prepared.ms`, `prepare-ms-result.json`, and, if created by CASA, redirected
`casa.log`.

Multiple inputs require `concat: true` and local field/SPW IDs per entry in `inputs`.

```json
{
  "inputs": [
    {"ms": "/data/one.ms", "field_ids": [2], "spw_ids": [0, 1]},
    {"ms": "/data/two.ms", "field_ids": [0], "spw_ids": [3]}
  ],
  "datacolumn": "corrected",
  "concat": true
}
```

Each input is split to a temporary MS under `out`, then CASA `concat` writes
`prepared.ms`. Temporary splits are removed after successful concatenation.

## Result shape

Each result has a `stage` name and an `artifacts` object with paths under the
supplied output directory. Stages with a JSON result artifact also return its
data directly. Results retain input MS/report paths for provenance. Stages
never write to those inputs.
