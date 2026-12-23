"""Read-only CASA inventory helpers and private-output workflow stages.

The public functions in this module are intended to be called by a workflow
runner. CASA imports are deliberately deferred until a stage needs them, so the
module can be imported by a non-CASA Python interpreter.
"""

from __future__ import annotations

from contextlib import contextmanager
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
from typing import Any

from operation_log import call_casa_task


_SCRIPT_DIR = Path(__file__).resolve().parent
_INSPECTOR = None


def _out_dir(out: Path) -> Path:
    """Validate the caller-provided fresh output directory."""
    path = Path(out).expanduser().resolve(strict=True)
    if not path.is_dir():
        raise NotADirectoryError(f"Output path is not a directory: {path}")
    try:
        first_entry = next(path.iterdir())
    except StopIteration:
        return path
    raise FileExistsError(f"Output directory must be empty: {first_entry}")


def _input_path(value: Any, *, kind: str) -> Path:
    if not isinstance(value, (str, os.PathLike)) or not str(value).strip():
        raise ValueError(f"Expected a non-empty {kind} path")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve(strict=True)
    if kind == "Measurement Set" and not path.is_dir():
        raise NotADirectoryError(f"Measurement Set is not a directory: {path}")
    if kind == "listobs report" and not path.is_file():
        raise FileNotFoundError(f"listobs report is not a file: {path}")
    return path


def _ms_paths(params: dict) -> list[Path]:
    if "measurement_sets" in params and "ms" in params:
        raise ValueError("Specify either 'measurement_sets' or 'ms', not both")
    raw = params.get("measurement_sets", params.get("ms"))
    if isinstance(raw, (str, os.PathLike)):
        raw = [raw]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("'measurement_sets' must be a path or a non-empty list of paths")
    paths = []
    for value in raw:
        if not isinstance(value, (str, os.PathLike)) or not str(value).strip():
            raise ValueError("Measurement Set paths must be non-empty strings")
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        paths.append(path.resolve())
    if len(set(paths)) != len(paths):
        raise ValueError("Measurement Set paths must be unique")
    return paths


def _load_inspector():
    global _INSPECTOR
    if _INSPECTOR is not None:
        return _INSPECTOR
    script = _SCRIPT_DIR / "inspect_ms.py"
    spec = importlib.util.spec_from_file_location("_casa_workflow_inspect_ms", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load the inspect_ms helper at {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _INSPECTOR = module
    return module


def _casa_tools():
    try:
        from casatools import msmetadata, table, version_string
    except ImportError as exc:
        raise RuntimeError(
            "This stage requires a Python environment that provides CASA 6 casatools"
        ) from exc
    return table, msmetadata, version_string


def _casa_tasks():
    try:
        import casatasks
    except ImportError as exc:
        raise RuntimeError(
            "This stage requires a Python environment that provides CASA 6 casatasks"
        ) from exc
    casalog = getattr(casatasks, "casalog", None)
    if casalog is None:
        raise RuntimeError("CASA casatasks does not expose its log sink")
    return casatasks, casalog


@contextmanager
def _task_environment(out: Path, casalog):
    """Keep CASA task logs and relative side effects inside the stage directory."""
    setter = getattr(casalog, "setlogfile", None)
    getter = getattr(casalog, "logfile", None)
    if not callable(setter) or not callable(getter):
        raise RuntimeError("CASA log sink cannot be redirected to the stage output")
    previous_cwd = Path.cwd()
    previous_logfile = getter()
    log_path = out / "casa.log"
    try:
        setter(str(log_path))
        os.chdir(out)
        yield log_path
    finally:
        os.chdir(previous_cwd)
        setter(previous_logfile)


@contextmanager
def _open_table(table_factory, path: Path):
    handle = table_factory()
    if not handle.open(str(path), nomodify=True):
        raise RuntimeError(f"Could not open {path}")
    try:
        yield handle
    finally:
        handle.close()


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _version_text(version_string) -> str:
    try:
        return str(version_string())
    except Exception as exc:  # version helper differs in some CASA builds
        return f"unknown ({type(exc).__name__}: {exc})"


def inspect_ms(params: dict, out: Path) -> dict:
    """Write an MS inventory JSON artifact using the existing inspect_ms helper."""
    out = _out_dir(out)
    paths = _ms_paths(params)
    table, msmetadata, version_string = _casa_tools()
    helper = _load_inspector()
    inventories = []
    errors = []
    for candidate in paths:
        try:
            path = _input_path(candidate, kind="Measurement Set")
            inventories.append(helper.inspect_ms(path, table, msmetadata))
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append({"path": str(candidate), "message": str(exc)})
    artifact = out / "inspect-ms.json"
    payload = {
        "stage": "inspect-ms",
        "casatools_version": _version_text(version_string),
        "measurement_sets": inventories,
        "errors": errors,
        "artifacts": {"inventory_json": str(artifact)},
    }
    _write_json(artifact, payload)
    if errors:
        raise RuntimeError(
            f"inspect-ms completed with {len(errors)} error(s); "
            f"partial results are in {artifact}"
        )
    return payload


def listobs(params: dict, out: Path) -> dict:
    """Run CASA listobs once per input MS."""
    out = _out_dir(out)
    paths = [_input_path(path, kind="Measurement Set") for path in _ms_paths(params)]
    verbose = params.get("verbose", True)
    if not isinstance(verbose, bool):
        raise ValueError("'verbose' must be a boolean")
    casatasks, casalog = _casa_tasks()
    reports = []
    with _task_environment(out, casalog):
        for index, ms in enumerate(paths, start=1):
            name = "listobs.listobs" if len(paths) == 1 else f"{index:03d}-{ms.name}.listobs"
            report = out / name
            call_casa_task("listobs", casatasks.listobs, vis=str(ms), listfile=str(report), verbose=verbose)
            if not report.is_file() or report.stat().st_size == 0:
                raise RuntimeError(f"CASA listobs did not create a non-empty report at {report}")
            reports.append({"ms": str(ms), "report": str(report)})
    payload = {
        "stage": "listobs",
        "verbose": verbose,
        "reports": reports,
        "artifacts": {"listobs_reports": [item["report"] for item in reports]},
    }
    if len(paths) == 1:
        payload["ms"] = reports[0]["ms"]
        payload["artifacts"]["listobs_report"] = reports[0]["report"]
    if (out / "casa.log").is_file():
        payload["artifacts"]["casa_log"] = str(out / "casa.log")
    artifact = out / "listobs-result.json"
    payload["artifacts"]["result_json"] = str(artifact)
    _write_json(artifact, payload)
    return payload


def _report_paths(params: dict) -> list[Path]:
    raw = params.get("reports")
    if isinstance(raw, (str, os.PathLike)):
        raw = [raw]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("'reports' must be a path or a non-empty list of report paths")
    paths = [_input_path(value, kind="listobs report") for value in raw]
    if len(set(paths)) != len(paths):
        raise ValueError("listobs report paths must be unique")
    return paths


def _run_sections_awk(paths: list[Path], out: Path) -> str:
    awk = shutil.which("awk")
    if awk is None:
        raise RuntimeError("The listobs-summary stage requires awk on PATH")
    script = _SCRIPT_DIR / "listobs_sections.awk"
    if not script.is_file():
        raise FileNotFoundError(f"Missing listobs section extractor: {script}")
    completed = subprocess.run(
        [awk, "-f", str(script), *(str(path) for path in paths)],
        cwd=str(out),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "awk failed while extracting listobs sections: "
            + (completed.stderr.strip() or f"exit status {completed.returncode}")
        )
    return completed.stdout


def listobs_summary(params: dict, out: Path) -> dict:
    """Extract the Fields and Spectral Windows sections from listobs reports."""
    out = _out_dir(out)
    reports = _report_paths(params)
    outputs = []
    failures = []
    for report in reports:
        sections = _run_sections_awk([report], out)
        section_counts = {"Fields": 0, "Spectral Windows": 0}
        for line in sections.splitlines():
            for title in section_counts:
                if re.match(rf"^\s*{re.escape(title)}\s*:", line):
                    section_counts[title] += 1
        missing = [title for title, count in section_counts.items() if count != 1]
        if missing:
            failures.append({"report": str(report), "missing_or_repeated_sections": missing})
        else:
            outputs.append(sections)
    if failures:
        raise RuntimeError(
            "Each listobs report must contain both requested sections; "
            f"failures: {failures}"
        )
    sections = "\n".join(outputs)
    section_file = out / "listobs-sections.txt"
    section_file.write_text(sections, encoding="utf-8")
    payload = {
        "stage": "listobs-summary",
        "reports": [str(path) for path in reports],
        "artifacts": {"sections_text": str(section_file)},
    }
    artifact = out / "listobs-summary.json"
    payload["artifacts"]["summary_json"] = str(artifact)
    _write_json(artifact, payload)
    return payload


def _integer_list(value: Any, key: str) -> list[int]:
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError(f"'{key}' must be a non-empty list of integer IDs")
    result = []
    for entry in value:
        if isinstance(entry, bool) or not isinstance(entry, int) or entry < 0:
            raise ValueError(f"'{key}' entries must be non-negative integers")
        result.append(int(entry))
    if len(set(result)) != len(result):
        raise ValueError(f"'{key}' entries must be unique")
    return result


def _finite_float_list(value: Any, label: str) -> list[float]:
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, (list, tuple)):
        flattened = []
        for item in value:
            flattened.extend(_finite_float_list(item, label))
        return flattened
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} contains a non-numeric value") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} contains a non-finite value")
    return [number]


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[dict]:
    ordered = sorted((min(low, high), max(low, high)) for low, high in intervals)
    merged: list[list[float]] = []
    for low, high in ordered:
        if merged:
            last = merged[-1]
            # CASA 6.5 supports Python 3.8, which has no math.ulp().
            precision_scale = max(abs(last[1]), abs(low), 1.0)
            tolerance = 8 * sys.float_info.epsilon * precision_scale
            if low <= last[1] + tolerance:
                last[1] = max(last[1], high)
                continue
        merged.append([low, high])
    return [{"low_hz": low, "high_hz": high} for low, high in merged]


def _interval_intersections(left: list[dict], right: list[dict]) -> list[dict]:
    overlaps = []
    for a in left:
        for b in right:
            low = max(a["low_hz"], b["low_hz"])
            high = min(a["high_hz"], b["high_hz"])
            if high > low:
                overlaps.append((low, high))
    return _merge_intervals(overlaps)


def _selected_spw_data(path: Path, selection: dict, table, msmetadata) -> dict:
    field_id = selection.get("field_id")
    if isinstance(field_id, bool) or not isinstance(field_id, int) or field_id < 0:
        raise ValueError("Each compare_spw input requires a non-negative integer field_id")
    spw_ids = _integer_list(selection.get("spw_ids"), "spw_ids")
    helper = _load_inspector()
    inventory = helper.inspect_ms(path, table, msmetadata)
    fields = {field["id"]: field for field in inventory["fields"]}
    if field_id not in fields:
        raise ValueError(f"Field {field_id} is outside the field table in {path}")
    observed = set(fields[field_id]["spw_ids"])
    absent = [spw_id for spw_id in spw_ids if spw_id not in observed]
    if absent:
        raise ValueError(
            f"SPW IDs {absent} are not reported for field {field_id} in {path}"
        )

    windows: list[dict] = []
    with _open_table(table, path / "SPECTRAL_WINDOW") as table_handle:
        row_count = table_handle.nrows()
        for spw_id in spw_ids:
            if spw_id >= row_count:
                raise ValueError(f"SPW {spw_id} is outside the SPW table in {path}")
            centers = _finite_float_list(
                table_handle.getcell("CHAN_FREQ", spw_id),
                f"CHAN_FREQ for SPW {spw_id}",
            )
            widths = _finite_float_list(
                table_handle.getcell("CHAN_WIDTH", spw_id),
                f"CHAN_WIDTH for SPW {spw_id}",
            )
            if not centers or len(widths) != len(centers):
                raise ValueError(f"Invalid channel frequency/width arrays for SPW {spw_id}")
            channel_intervals = []
            for center, width in zip(centers, widths):
                width = abs(width)
                if width <= 0:
                    raise ValueError(f"SPW {spw_id} has a zero-width channel")
                channel_intervals.append((center - width / 2.0, center + width / 2.0))
            windows.append({
                "id": spw_id,
                "name": str(table_handle.getcell("NAME", spw_id)),
                "frequency_reference_code": int(
                    table_handle.getcell("MEAS_FREQ_REF", spw_id)
                ),
                "channel_count": len(centers),
                "median_signed_channel_spacing_hz": (
                    statistics.median(
                        right - left for left, right in zip(centers, centers[1:])
                    )
                    if len(centers) > 1 else None
                ),
                "intervals_hz": _merge_intervals(channel_intervals),
            })
    all_refs = {window["frequency_reference_code"] for window in windows}
    return {
        "ms": str(path),
        "field_id": field_id,
        "field_name": fields[field_id]["name"],
        "spw_ids": spw_ids,
        "windows": windows,
        "frequency_reference_codes": sorted(all_refs),
        "intervals_hz": _merge_intervals(
            [
                (interval["low_hz"], interval["high_hz"])
                for window in windows
                for interval in window["intervals_hz"]
            ]
        ),
    }


def compare_spw(params: dict, out: Path) -> dict:
    """Compare selected SPW channel-bin intervals without implicit frame conversion."""
    out = _out_dir(out)
    raw_inputs = params.get("inputs")
    if not isinstance(raw_inputs, (list, tuple)) or len(raw_inputs) < 2:
        raise ValueError("'inputs' must contain at least two selected MS entries")
    selections = []
    for entry in raw_inputs:
        if not isinstance(entry, dict) or "ms" not in entry:
            raise ValueError("Each compare_spw input must contain ms, field_id, and spw_ids")
        selections.append((_input_path(entry["ms"], kind="Measurement Set"), entry))
    table, msmetadata, _version_string = _casa_tools()
    resolved = [
        _selected_spw_data(path, selection, table, msmetadata)
        for path, selection in selections
    ]
    reference_codes = sorted({
        code
        for selection in resolved
        for code in selection["frequency_reference_codes"]
    })
    if len(reference_codes) != 1:
        raise ValueError(
            "Selected SPWs use different native frequency reference codes "
            f"{reference_codes}; transform them to an explicitly chosen common frame first"
        )
    comparisons = []
    for left_index in range(len(resolved)):
        for right_index in range(left_index + 1, len(resolved)):
            left = resolved[left_index]
            right = resolved[right_index]
            overlap_union = _interval_intersections(
                left["intervals_hz"], right["intervals_hz"]
            )
            overlap_bandwidth = sum(
                interval["high_hz"] - interval["low_hz"]
                for interval in overlap_union
            )
            left_bandwidth = sum(
                interval["high_hz"] - interval["low_hz"]
                for interval in left["intervals_hz"]
            )
            right_bandwidth = sum(
                interval["high_hz"] - interval["low_hz"]
                for interval in right["intervals_hz"]
            )
            window_pairs = []
            for left_window in left["windows"]:
                for right_window in right["windows"]:
                    pair_intervals = _interval_intersections(
                        left_window["intervals_hz"],
                        right_window["intervals_hz"],
                    )
                    pair_overlap = sum(
                        interval["high_hz"] - interval["low_hz"]
                        for interval in pair_intervals
                    )
                    left_window_bandwidth = sum(
                        interval["high_hz"] - interval["low_hz"]
                        for interval in left_window["intervals_hz"]
                    )
                    right_window_bandwidth = sum(
                        interval["high_hz"] - interval["low_hz"]
                        for interval in right_window["intervals_hz"]
                    )
                    window_pairs.append({
                        "left_spw_id": left_window["id"],
                        "right_spw_id": right_window["id"],
                        "overlap_intervals_hz": pair_intervals,
                        "overlap_bandwidth_hz": pair_overlap,
                        "left_overlap_fraction": (
                            pair_overlap / left_window_bandwidth
                            if left_window_bandwidth else 0.0
                        ),
                        "right_overlap_fraction": (
                            pair_overlap / right_window_bandwidth
                            if right_window_bandwidth else 0.0
                        ),
                    })
            comparisons.append({
                "left_input_index": left_index,
                "right_input_index": right_index,
                "overlap_intervals_hz": overlap_union,
                "overlap_bandwidth_hz": overlap_bandwidth,
                "left_overlap_fraction": (
                    overlap_bandwidth / left_bandwidth if left_bandwidth else 0.0
                ),
                "right_overlap_fraction": (
                    overlap_bandwidth / right_bandwidth if right_bandwidth else 0.0
                ),
                "spw_pairs": window_pairs,
            })
    payload = {
        "stage": "compare-spw",
        "frequency_reference_code": reference_codes[0],
        "frequency_frame_semantics": (
            "Native channel-grid coordinates from each MS; no epoch, direction, "
            "or frame conversion is applied. In particular, TOPO grids from "
            "different dates are compared as stored."
        ),
        "interval_definition": "Each channel uses CHAN_FREQ +/- abs(CHAN_WIDTH)/2; touching channel bins are merged.",
        "selected_inputs": resolved,
        "pairwise_comparisons": comparisons,
    }
    artifact = out / "compare-spw.json"
    _write_json(artifact, payload)
    return {**payload, "artifacts": {"comparison_json": str(artifact)}}


def _validate_prepare_selection(entry: dict, table, msmetadata) -> dict:
    if "ms" not in entry:
        raise ValueError("Each prepare_ms input requires an 'ms' path")
    ms = _input_path(entry["ms"], kind="Measurement Set")
    field_ids = _integer_list(entry.get("field_ids"), "field_ids")
    spw_ids = _integer_list(entry.get("spw_ids"), "spw_ids")
    helper = _load_inspector()
    inventory = helper.inspect_ms(ms, table, msmetadata)
    fields = {field["id"]: field for field in inventory["fields"]}
    unknown_fields = [field_id for field_id in field_ids if field_id not in fields]
    if unknown_fields:
        raise ValueError(f"Field IDs {unknown_fields} are outside the field table in {ms}")
    observed_union = set()
    selected_fields = []
    for field_id in field_ids:
        observed = set(fields[field_id]["spw_ids"])
        field_spws = observed.intersection(spw_ids)
        if not field_spws:
            raise ValueError(
                f"Selected field {field_id} has none of the selected SPWs {spw_ids}"
            )
        observed_union.update(observed)
        selected_fields.append({"id": field_id, "name": fields[field_id]["name"]})
    absent_spws = [spw_id for spw_id in spw_ids if spw_id not in observed_union]
    if absent_spws:
        raise ValueError(f"SPW IDs {absent_spws} are not observed in the selected fields")
    return {
        "ms": ms,
        "field_ids": field_ids,
        "spw_ids": spw_ids,
        "selected_fields": selected_fields,
    }


def prepare_ms(params: dict, out: Path) -> dict:
    """Split explicit selections and optionally concatenate them into a private MS."""
    out = _out_dir(out)
    if "ms" in params and "inputs" in params:
        raise ValueError("Specify either the single-MS parameters or 'inputs', not both")
    if "inputs" in params:
        raw_inputs = params["inputs"]
        if not isinstance(raw_inputs, (list, tuple)) or not raw_inputs:
            raise ValueError("'inputs' must be a non-empty list of selected MS entries")
    elif "ms" in params:
        raw_inputs = [{
            "ms": params["ms"],
            "field_ids": params.get("field_ids"),
            "spw_ids": params.get("spw_ids"),
        }]
    else:
        raise ValueError("'ms' or 'inputs' is required")
    if not all(isinstance(entry, dict) for entry in raw_inputs):
        raise ValueError("Each prepare_ms input must be an object")

    concatenate = params.get("concat", False)
    if not isinstance(concatenate, bool):
        raise ValueError("'concat' must be a boolean")
    if len(raw_inputs) > 1 and not concatenate:
        raise ValueError("Multiple prepare_ms inputs require 'concat': true")
    if concatenate and len(raw_inputs) < 2:
        raise ValueError("'concat': true requires at least two selected MS inputs")

    datacolumn = params.get("datacolumn")
    if not isinstance(datacolumn, str) or datacolumn.lower() not in {
        "data", "corrected", "model", "float_data", "lag_data"
    }:
        raise ValueError(
            "'datacolumn' must be one of data, corrected, model, float_data, or lag_data"
        )
    datacolumn = datacolumn.lower()
    keepflags = params.get("keepflags", True)
    if not isinstance(keepflags, bool):
        raise ValueError("'keepflags' must be a boolean")

    table, msmetadata, _version_string = _casa_tools()
    selected_inputs = [
        _validate_prepare_selection(entry, table, msmetadata)
        for entry in raw_inputs
    ]
    input_paths = [selection["ms"] for selection in selected_inputs]
    if len(set(input_paths)) != len(input_paths):
        raise ValueError("prepare_ms input MS paths must be unique")

    output_ms = out / "prepared.ms"
    work_dir = out / "_prepare_inputs"
    casatasks, casalog = _casa_tasks()
    with _task_environment(out, casalog):
        if concatenate:
            work_dir.mkdir()
            split_outputs = []
            for index, selection in enumerate(selected_inputs):
                split_ms = work_dir / f"input-{index:03d}.ms"
                call_casa_task(
                    "split", casatasks.split,
                    vis=str(selection["ms"]),
                    outputvis=str(split_ms),
                    field=",".join(str(value) for value in selection["field_ids"]),
                    spw=",".join(str(value) for value in selection["spw_ids"]),
                    datacolumn=datacolumn,
                    keepflags=keepflags,
                )
                if not split_ms.is_dir():
                    raise RuntimeError(f"CASA split did not create {split_ms}")
                split_outputs.append(str(split_ms))
            call_casa_task("concat", casatasks.concat, vis=split_outputs, concatvis=str(output_ms))
            shutil.rmtree(work_dir)
        else:
            selection = selected_inputs[0]
            call_casa_task(
                "split", casatasks.split,
                vis=str(selection["ms"]),
                outputvis=str(output_ms),
                field=",".join(str(value) for value in selection["field_ids"]),
                spw=",".join(str(value) for value in selection["spw_ids"]),
                datacolumn=datacolumn,
                keepflags=keepflags,
            )
    if not output_ms.is_dir():
        raise RuntimeError(f"CASA split/concat did not create the prepared MS at {output_ms}")
    helper = _load_inspector()
    output_inventory = helper.inspect_ms(output_ms, table, msmetadata)
    if output_inventory["row_count"] <= 0:
        raise RuntimeError("CASA split/concat created an MS with no rows")
    payload = {
        "stage": "prepare-ms",
        "inputs": [
            {
                "ms": str(selection["ms"]),
                "field_ids": selection["field_ids"],
                "selected_fields": selection["selected_fields"],
                "spw_ids": selection["spw_ids"],
            }
            for selection in selected_inputs
        ],
        "datacolumn": datacolumn,
        "keepflags": keepflags,
        "concat": concatenate,
        "output_measurement_set": str(output_ms),
        "output_inventory": output_inventory,
        "artifacts": {"prepared_ms": str(output_ms)},
    }
    if (out / "casa.log").is_file():
        payload["artifacts"]["casa_log"] = str(out / "casa.log")
    artifact = out / "prepare-ms-result.json"
    payload["artifacts"]["result_json"] = str(artifact)
    _write_json(artifact, payload)
    return payload
