# CASA workflow CLI

Run `scripts/casa_workflow.py` with compatible CASA Python. Standalone tasks take a JSON parameter object (e.g. `{"ms":"target.ms"}` in `inspect.json`) and a fresh run directory. For standalone `flag-line`, `--dry-run` forces preview. Applying requires `"dry_run":false` in JSON.

| Tasks | Parameters and results |
| --- | --- |
| `inspect-ms`, `listobs`, `listobs-summary`, `compare-spw`, `prepare-ms` | [Input and preparation tasks](cli-inputs.md) |
| `plot-spectra`, `validate-linefree`, `flag-line` | [Channel tasks](cli-channels.md) |
| `selfcal-round`, `image-continuum`, `subtract-continuum`, `image-cube`, `export-products`, `qa` | [Science and delivery tasks](cli-science.md) |

List stages in execution order in a JSON plan. Give each stage an `id`, `task`, `params` object and specific `reason`. Use `{"from":"earlier-id","key":"result_key.0"}` wherever the earlier value fits. Dotted keys traverse objects. Numeric components index arrays. Resolve paths relative to the parameter file or plan. Output paths are absolute.

Agent executions share the [operation log](#operation-log). Here `work` is the absolute workflow directory.

```sh
runner=scripts/casa_workflow.py
log="$work/operations.jsonl"
"$casa_python" "$runner" inspect-ms --params inspect.json --run-dir runs/inspect \
  --operation-log "$log" --reason "Identify target fields and SPWs before imaging"
"$casa_python" "$runner" run --plan plan.json --run-dir runs/target --operation-log "$log"
"$casa_python" "$runner" status --run-dir runs/target
"$casa_python" "$runner" resume --run-dir runs/target --operation-log "$log"
```

`run.json` tracks stage attempts, each with its own directory and associated stage/CASA logs. Failure stops the plan. `resume` retries interrupted or failed stages and reuses completed attempts only for matching task, resolved parameters, recorded inputs, runtime and output signatures. Extend or revise via `resume --plan revised.json`, keeping IDs for reuse. Each attempt records workflow source hashes and, when available, the skill Git commit and dirty flag under `runtime.git`. Bulk signatures use size and modification time, ignoring directory timestamps and `table.lock`. Read failures during fingerprinting stop reuse. Keep external input provenance for stronger verification when needed.

When windows require agent review, stop the first plan at `plot-spectra`. Run `validate-linefree` later with evidence-backed ranges. Use its `line_free_selection` for `subtract-continuum` and `continuum_spw_by_field` for per-field imaging. For differing mosaic windows, find a common valid selection or prepare separate selected inputs before joint imaging.

Include `flag-line` only for a flagged solve copy. Use line-preserving inputs for continuum subtraction and line imaging. Review self-cal trials before scientific adoption.

## Operation log

Pass the same absolute `--operation-log` path to one append-only `operations.jsonl` in the workflow directory for every agent execution, including fresh trials. Legacy callers can omit it. Retain log and referenced run directories with products.

Each JSON line contains increasing integer `step`, UTC `timestamp`, `action`, `reason` and `outcome` (`succeeded`, `failed` or `interrupted`). The CLI logs each CASA call with exact parameters as it finishes, then the stage attempt with resolved parameters and product-check outcome. Both share absolute `attempt` directory and `stage_id`. See `run.json` for successes and failures. After forced termination, check it and process logs for in-flight work, confirm outcomes and append an interruption entry.

Use `--reason` for standalone operations or to override plan reasons on retries sharing one rationale. Cite the observation or QA motivating each parameter change.

- **Same directory** — Keep stage ID and update `reason` with `resume --plan revised.json`, or use `resume --reason "…"` without revision. Resume links to the latest local attempt. Reused completed stages generate no execution entry.
- **Fresh directory** — Link to the stage's latest prior attempt via standalone `--previous-run-dir` or per-rerun-stage `previous_run_dir` in a new plan. Keep the stage ID. Point to the prior `run.json` directory, using an absolute or plan-relative path in plans.

Reruns also log `previous_attempt` and `parameter_changes`. Each change records a JSON Pointer and `before` and `after` values, e.g. `{"path":"/threshold","before":"8mJy","after":"6mJy"}`. Omit the missing side for additions/removals. `[]` means unchanged. `null` means prior parameters unavailable.

Outside the CLI, use `record-operation` for each event, including failures with errors.

- **Script creation/edit** — Append immediately after editing and checking. Include script path and brief change summary.
- **CASA call** — Record each task action, exact parameters, reason, observed outcome and available log or product paths.
- **Rerun** — Also include `previous_attempt` (attempt directory or earlier operation step) and `parameter_changes` as above.

```json
{"action":"write make_quicklook.py","reason":"Preview continuum with off-source RMS contours","outcome":"succeeded","script":"make_quicklook.py","summary":"Overlay RMS contours on PB-corrected FITS"}
```

```sh
"$casa_python" "$runner" record-operation --operation-log "$log" --event event.json
```
