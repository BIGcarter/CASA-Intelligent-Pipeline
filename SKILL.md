---
name: casa-interferometric-imaging
description: Identify observed science targets in one or more CASA Measurement Sets, or plan, run, resume, and quality-check interferometric imaging. Use for ALMA, VLA, and other CASA-compatible MS data when reviewing observed fields or producing continuum maps, spectral-line cubes, or primary-beam-corrected FITS.
---

# CASA interferometric imaging

Inventory calibrated or uncalibrated Measurement Sets (MS). Start imaging from calibrated data. Establish calibration provenance from delivery notes, logs or the user, then verify the visibility column. Route raw ASDM calibration to the applicable observatory pipeline. For accompanying total-power images, follow the [combination branch](references/imaging-workflow.md#selection-and-optional-assembly).

## Load references on demand

Read only what the current stage requires. Reuse up-to-date instructions already in context and defer later references until needed.

- For target inventory, start with this file. For imaging plans and execution, load the imaging workflow. Read the visibility-spectrum review before deriving line-free windows.
- Before execution, read the CLI and operation log rules. Use the CLI task index to load only relevant input, channel or science sections, including shared requirements and checks.
- Run scripts directly. Read source only to verify implementation details or debug failures.

## Select the work

- **Inventory targets** when given MS paths and asked which sources were observed. Follow the inventory and report instructions below. Stay read-only and stop after inventory. Identify targets by per-field intent. Report unclassified observed fields for missing or unfamiliar intents. Group repeated names, retaining each MS path and local field ID. Verify physical source or mosaic grouping against coordinates and project context as needed.
- **Plan** for suitability, settings or execution design. Inspect inputs and give a dependency plan covering fields, SPWs, columns, product parameters and unresolved science choices. Stop before imaging.
- **Run** requested products. Inspect, plan and execute required CASA tasks, including assembly, line-free selection, self-calibration and continuum subtraction as applicable.
- **Resume** the recorded run. Reuse only stage-verified outputs with matching inputs and configuration. Rebuild affected descendants after changes, preserving other valid products including independent line cubes.
- **Review** existing data or products against available logs, tables and images. Report evidence and checks needing more data.

## Inspect and plan

1. Identify product, fields or mosaic pointings, polarization and angular/spectral resolution needs. For named transitions, verify rest frequency, relevant frame and velocity convention against project definitions or a suitable line catalog. If plausible choices change the product, report evidence and resolve before the affected stage.
2. Inventory every supplied MS from this skill directory with `<CASA Python> scripts/inspect_ms.py input.ms [other.ms ...]`. JSON includes column presence and native channel centers. Unreadable paths yield nonzero exit with per-path errors and available results. Field `spw_ids` span intents. Select by intent for imaging.
3. As needed, use CASA `listobs` and read-only table/metadata queries to check scans, intents, phase centers, correlations, flags, weights and actual coverage. Interpret columns from provenance and evaluate overlap in the output frame. Follow the report rules below.
4. Load [Imaging workflow](references/imaging-workflow.md) for task selection, checks and execution. Verify explicit project profile assumptions against the MS before applying the profile.
5. Derive settings from data and science goals. For new line-free windows, check projected baselines and jointly review native-channel `plotms` amplitude scatter and weighted mean amplitude spectra before imaging. If full coverage leaves ranges uncertain, compare progressively shorter baselines. Record decisions per [visibility-spectrum review](references/line-free-plotms.md). After spectral selection, use PSF, PB and noise diagnostics to configure CLEAN. Record material assumptions, units and exact CASA parameters.

For any existing or newly generated CASA `listobs(listfile=...)` report, read only `Fields` and `Spectral Windows` with `awk -f scripts/listobs_sections.awk report.listobs [other.listobs ...]`. Inventory by field name and ID. Resolve ambiguous roles via MS intents. Compare coverage provisionally by frame, frequency and bandwidth, keeping SPW IDs local to each report. For exact overlap or cross-frame comparisons, use MS tools to verify target SPW channel grids in a common frame. Confirm array identity from project or MS metadata as needed.

## Execute and verify

Use the [CASA workflow CLI](references/cli.md) in a run directory separate from supplied datasets. Choose commands by product and verify parameters against installed CASA. Run input-mutating tasks only on verified private working copies. Review stage records and QA before advancing past science decisions such as line-free selection or self-cal adoption.

Use the [channel defaults](references/cli-channels.md#validate-linefree) and [self-calibration safeguards](references/cli-science.md#selfcal_round) as starting points. Record reasons for overrides. Keep the successful validation report with its selection. A trial application still needs image comparison and an explicit science decision.

Share one append-only `operations.jsonl` in the workflow work directory across all runs and trials. Follow the [operation log procedure](references/cli.md#operation-log) for every CASA task call, script creation/edit and parameter rerun. Log reason and observed outcome before proceeding. For reruns include prior attempt, exact changes and motivating evidence.

For each product record the data column, field/SPW selection, units, beam, RMS with measurement region, and primary-beam (PB) policy. For cubes add rest frequency, output frame, channel spacing, valid coverage and any continuum subtraction method. Validate on-disk CASA images or FITS headers. Hand off the operation log path and distinguish completed, blocked and unverified stages.
