"""CASA science-product stages for the interferometric-imaging workflow.

The functions in this module are intended to be called from a CASA Python
process. CASA modules are imported only by the stage that needs them so this
file can also be imported by ordinary Python tooling.
"""

from __future__ import annotations

import json
import hashlib
import math
import re
import shutil
import struct
from pathlib import Path
from typing import Any

from operation_log import call_casa_task


_INTERNAL_KEYS = {
    "vis",
    "out",
    "name",
    "imagename",
    "outputvis",
    "products",
    "images",
    "fits",
    "accept",
    "acceptance_note",
    "apply_vis",
    "apply_field",
    "apply_spw",
    "applycal",
    "model_image",
    "line_free_selection",
    "required_field_spws",
    "max_flagged_fraction",
    "expected_type",
    "require_beam",
    "minimum_channels",
    "exportfits",
    "pbcor",
}


def _empty_output_dir(out: Path) -> Path:
    """Require the runner-provided output directory to exist and be empty."""
    supplied = Path(out).expanduser()
    if supplied.is_symlink():
        raise ValueError(f"Output directory must not be a symlink: {supplied}")
    path = supplied.resolve()
    if not path.is_dir():
        raise NotADirectoryError(f"Output directory does not exist: {path}")
    if any(path.iterdir()):
        raise FileExistsError(f"Output directory must be empty: {path}")
    return path


def _reject_path_overlap(out: Path, inputs: list[Path]) -> None:
    for source in inputs:
        if out == source or out in source.parents or source in out.parents:
            raise ValueError(f"Output directory and input path must be separate: {out} / {source}")


def _input_path(value: Any, label: str = "vis") -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError(f"{label} must be a non-empty path")
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise FileNotFoundError(f"{label} directory does not exist: {path}")
    return path


def _vis_paths(value: Any) -> list[Path]:
    raw = value if isinstance(value, (list, tuple)) else [value]
    if not raw:
        raise ValueError("vis must contain at least one Measurement Set")
    paths = [_input_path(item) for item in raw]
    if len(set(paths)) != len(paths):
        raise ValueError("vis contains duplicate Measurement Set paths")
    return paths


def _task_kwargs(params: dict, excluded: set[str] | None = None) -> dict:
    excluded = set(_INTERNAL_KEYS if excluded is None else excluded)
    return {key: value for key, value in params.items() if key not in excluded}


def _safe_leaf(value: Any, default: str) -> str:
    text = str(value or default)
    if Path(text).name != text or text in {".", ".."}:
        raise ValueError(f"Output name must be a single path component: {text!r}")
    if not text:
        raise ValueError("Output name cannot be empty")
    return text


def _as_json(value: Any) -> Any:
    """Convert CASA/numpy-like task return values into strict JSON values."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _as_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_as_json(item) for item in value]
    if hasattr(value, "tolist"):
        return _as_json(value.tolist())
    if hasattr(value, "item"):
        return _as_json(value.item())
    return str(value)


def _require_casa_tasks():
    try:
        import casatasks
    except ImportError as exc:
        raise RuntimeError(
            "This stage must run in a CASA Python environment providing casatasks"
        ) from exc
    return casatasks


def _require_casa_tools():
    try:
        import casatools
    except ImportError as exc:
        raise RuntimeError(
            "This stage must run in a CASA Python environment providing casatools"
        ) from exc
    return casatools


def _open_table(table_factory, path: Path):
    table = table_factory()
    if not table.open(str(path), nomodify=True):
        table.close()
        raise RuntimeError(f"Could not open CASA table: {path}")
    return table


def _table_summary(path: Path, require_data: bool = False, require_column: str | None = None) -> dict:
    casatools = _require_casa_tools()
    table = _open_table(casatools.table, path)
    try:
        columns = sorted(str(name) for name in table.colnames())
        rows = int(table.nrows())
        if rows < 1:
            raise RuntimeError(f"CASA table has no rows: {path}")
        if require_data and "DATA" not in columns:
            raise RuntimeError(f"Output Measurement Set has no DATA column: {path}")
        if require_column and require_column.upper() not in columns:
            raise RuntimeError(f"Measurement Set has no {require_column.upper()} column: {path}")
        summary = {"path": str(path), "rows": rows, "columns": columns}
        if "FLAG" in columns:
            flags = table.getcol("FLAG", startrow=0, nrow=1)
            size = int(flags.size) if hasattr(flags, "size") else 0
            summary["first_row_flag_fraction"] = (
                float(flags.sum()) / size if size else None
            )
        return summary
    finally:
        table.close()


def _scalar_stats(stats: dict) -> dict:
    result = {}
    for key in ("min", "max", "rms", "mean", "npts"):
        if key not in stats:
            continue
        value = _as_json(stats[key])
        if isinstance(value, list):
            flat = []
            for item in value:
                if isinstance(item, list):
                    flat.extend(item)
                else:
                    flat.append(item)
            finite = [item for item in flat if isinstance(item, (float, int)) and math.isfinite(item)]
            result[key] = finite[0] if len(finite) == 1 else finite
        else:
            result[key] = value
    return result


def _image_summary(path: Path, require_beam: bool = False) -> dict:
    casatools = _require_casa_tools()
    image = casatools.image()
    if not image.open(str(path)):
        image.done()
        raise RuntimeError(f"Could not open CASA image: {path}")
    try:
        shape = [int(value) for value in image.shape()]
        if not shape or any(value < 1 for value in shape):
            raise RuntimeError(f"CASA image has an invalid shape: {path}")
        image_info = image.summary()
        stats = image.statistics()
        compact = _scalar_stats(stats)
        for key in ("min", "max", "rms"):
            value = compact.get(key)
            if isinstance(value, list):
                if not value or not all(math.isfinite(float(item)) for item in value):
                    raise RuntimeError(f"Image {key} is empty or non-finite: {path}")
            elif value is None or not math.isfinite(float(value)):
                raise RuntimeError(f"Image {key} is missing or non-finite: {path}")
        unit = str(image.brightnessunit())
        beam = _as_json(image.restoringbeam())
        has_beam = bool(beam)
        if require_beam and not has_beam:
            raise RuntimeError(f"Image has no restoring beam: {path}")
        axisnames = image_info.get("axisnames", []) if isinstance(image_info, dict) else []
        spectral_axis = next((
            index for index, name in enumerate(axisnames)
            if any(token in str(name).lower() for token in ("frequency", "spectral", "velocity", "wavelength", "vrad", "vopt"))
        ), None)
        return {
            "path": str(path),
            "shape": shape,
            "spectral_axis_length": shape[spectral_axis] if spectral_axis is not None and spectral_axis < len(shape) else None,
            "axis_names": _as_json(axisnames),
            "brightness_unit": unit,
            "restoring_beam": beam,
            "statistics": compact,
        }
    finally:
        image.close()
        image.done()


def _check_selection(params: dict, *, cube: bool) -> None:
    for key in ("field", "spw"):
        if not str(params.get(key, "")).strip():
            raise ValueError(f"{key} must be explicit for science imaging")
    datacolumn = str(params.get("datacolumn", "")).lower()
    if datacolumn not in {"data", "corrected", "model", "float_data", "lag_data"}:
        raise ValueError("datacolumn must explicitly name an available CASA column")
    required_column = _column_name(datacolumn)
    for path in _vis_paths(params.get("vis")):
        _table_summary(path, require_column=required_column)
    specmode = str(params.get("specmode", "cube" if cube else "mfs")).lower()
    expected = "cube" if cube else "mfs"
    if specmode != expected:
        raise ValueError(f"{expected} imaging requires specmode={expected!r}")
    if cube:
        missing = [key for key in ("start", "width", "nchan") if key not in params]
        if missing:
            raise ValueError(f"Cube imaging requires explicit {', '.join(missing)}")
        if int(params["nchan"]) < 1:
            raise ValueError("nchan must be positive")


def _column_name(value: str) -> str:
    return {
        "data": "DATA",
        "corrected": "CORRECTED_DATA",
        "model": "MODEL_DATA",
        "float_data": "FLOAT_DATA",
        "lag_data": "LAG_DATA",
    }[str(value).lower()]


def _tclean_products(prefix: Path, kwargs: dict) -> tuple[Path, Path]:
    mtmfs = str(kwargs.get("deconvolver", "hogbom")).lower() == "mtmfs" or int(kwargs.get("nterms", 1)) > 1
    suffix = ".tt0" if mtmfs else ""
    return Path(str(prefix) + ".image" + suffix), Path(str(prefix) + ".psf" + suffix)


def image_continuum(params: dict, out: Path) -> dict:
    """Run `tclean` in MFS mode and verify its principal CASA image products."""
    out = _empty_output_dir(out)
    inputs = _vis_paths(params.get("vis"))
    _reject_path_overlap(out, inputs)
    _check_selection(params, cube=False)
    task = _require_casa_tasks().tclean
    prefix = out / _safe_leaf(params.get("name", params.get("imagename")), "continuum")
    kwargs = _task_kwargs(params, excluded=_INTERNAL_KEYS | {"specmode"})
    if str(kwargs.get("savemodel", "none")).lower() != "none":
        raise ValueError("tclean savemodel must be 'none' so the input MS stays unchanged")
    kwargs["savemodel"] = "none"
    kwargs.update({"vis": [str(path) for path in inputs], "imagename": str(prefix), "specmode": "mfs"})
    result = call_casa_task("tclean", task, **kwargs)
    image_path, psf_path = _tclean_products(prefix, kwargs)
    if not image_path.is_dir():
        raise RuntimeError(f"tclean did not create its image product: {image_path}")
    if not psf_path.is_dir():
        raise RuntimeError(f"tclean did not create its PSF product: {psf_path}")
    image_summary = _image_summary(image_path)
    psf_summary = _image_summary(psf_path)
    return {
        "stage": "image-continuum",
        "status": "completed",
        "inputs": [str(path) for path in inputs],
        "parameters": _as_json(kwargs),
        "outputs": [str(image_path), str(psf_path)],
        "qa": {"image": image_summary, "psf": psf_summary},
        "task_result": _as_json(result),
    }


def image_cube(params: dict, out: Path) -> dict:
    """Run a spectrally explicit `tclean` cube and check image dimensions."""
    out = _empty_output_dir(out)
    inputs = _vis_paths(params.get("vis"))
    _reject_path_overlap(out, inputs)
    _check_selection(params, cube=True)
    task = _require_casa_tasks().tclean
    prefix = out / _safe_leaf(params.get("name", params.get("imagename")), "cube")
    kwargs = _task_kwargs(params, excluded=_INTERNAL_KEYS)
    if str(kwargs.get("savemodel", "none")).lower() != "none":
        raise ValueError("tclean savemodel must be 'none' so the input MS stays unchanged")
    kwargs["savemodel"] = "none"
    kwargs.update({"vis": [str(path) for path in inputs], "imagename": str(prefix), "specmode": "cube"})
    result = call_casa_task("tclean", task, **kwargs)
    image_path, psf_path = _tclean_products(prefix, kwargs)
    if not image_path.is_dir():
        raise RuntimeError(f"tclean did not create its cube image: {image_path}")
    if not psf_path.is_dir():
        raise RuntimeError(f"tclean did not create its cube PSF: {psf_path}")
    image_summary = _image_summary(image_path)
    psf_summary = _image_summary(psf_path)
    nchan = int(params["nchan"])
    if len(image_summary["shape"]) < 4 or image_summary["shape"][3] != nchan:
        raise RuntimeError(
            f"Cube spectral axis has {image_summary['shape'][3] if len(image_summary['shape']) > 3 else 0} "
            f"channels, expected {nchan}"
        )
    return {
        "stage": "image-cube",
        "status": "completed",
        "inputs": [str(path) for path in inputs],
        "parameters": _as_json(kwargs),
        "outputs": [str(image_path), str(psf_path)],
        "qa": {"image": image_summary, "psf": psf_summary, "expected_channels": nchan},
        "task_result": _as_json(result),
    }


def _pair_list(value: Any) -> list[tuple[int, int]]:
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("required_field_spws must be a non-empty list of [field_id, spw_id] pairs")
    pairs = []
    for item in value:
        if isinstance(item, dict):
            field_id, spw_id = item.get("field_id"), item.get("spw_id")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            field_id, spw_id = item
        else:
            raise ValueError("required_field_spws entries must be pairs or field_id/spw_id objects")
        if isinstance(field_id, bool) or isinstance(spw_id, bool):
            raise ValueError("field_id and spw_id must be non-negative integers")
        field_id, spw_id = int(field_id), int(spw_id)
        if field_id < 0 or spw_id < 0:
            raise ValueError("field_id and spw_id must be non-negative integers")
        pairs.append((field_id, spw_id))
    if len(set(pairs)) != len(pairs):
        raise ValueError("required_field_spws contains duplicate pairs")
    return pairs


def _normalize_ranges(ranges: Any, nchan: int, field_id: int, spw_id: int) -> str:
    if not isinstance(ranges, (list, tuple)) or not ranges:
        raise ValueError(f"No line-free channel ranges for field {field_id}, SPW {spw_id}")
    normalized = []
    for bounds in ranges:
        if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
            raise ValueError("Each channel range must be [inclusive_start, inclusive_end]")
        start, end = bounds
        if isinstance(start, bool) or isinstance(end, bool):
            raise ValueError("Channel bounds must be integers")
        start, end = int(start), int(end)
        if start < 0 or end < start or end >= nchan:
            raise ValueError(
                f"Invalid channel range {start}~{end} for field {field_id}, SPW {spw_id} with {nchan} channels"
            )
        normalized.append((start, end))
    normalized.sort()
    merged = []
    for start, end in normalized:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return ";".join(f"{start}~{end}" for start, end in merged)


def _build_fitspec(selection: dict, required_pairs: list[tuple[int, int]], fitorder: int | None = None) -> dict:
    if not isinstance(selection, dict):
        raise ValueError("line_free_selection must be the validated selection object")
    windows = selection.get("windows")
    if not isinstance(windows, list):
        raise ValueError("line_free_selection.windows must be a list")
    grouped: dict[tuple[int, int], list[tuple[list, int]]] = {}
    for window in windows:
        if not isinstance(window, dict):
            raise ValueError("Every line-free window must be an object")
        try:
            pair = (int(window["field_id"]), int(window["spw_id"]))
            nchan = int(window["nchan"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Each line-free window needs field_id, spw_id and nchan") from exc
        if window.get("decision") != "accepted":
            continue
        if nchan < 1:
            raise ValueError(f"Invalid channel count for field {pair[0]}, SPW {pair[1]}")
        grouped.setdefault(pair, []).append((window.get("ranges"), nchan))

    fitorder = int(selection.get("fitorder", 0) if fitorder is None else fitorder)
    if fitorder < 0:
        raise ValueError("fitorder must be non-negative")
    fitspec = {}
    missing = []
    for field_id, spw_id in required_pairs:
        pair = (field_id, spw_id)
        entries = grouped.get(pair, [])
        if not entries:
            missing.append(pair)
            continue
        counts = {nchan for _, nchan in entries}
        if len(counts) != 1:
            raise ValueError(f"Conflicting nchan values for field {field_id}, SPW {spw_id}")
        channel_parts = []
        for ranges, nchan in entries:
            channel_parts.append(_normalize_ranges(ranges, nchan, field_id, spw_id))
        joined_ranges = []
        for part in channel_parts:
            joined_ranges.extend(part.split(";"))
        bounds = []
        for part in joined_ranges:
            lo, hi = (int(value) for value in part.split("~", 1))
            bounds.append([lo, hi])
        chan_text = _normalize_ranges(bounds, counts.pop(), field_id, spw_id)
        fitspec.setdefault(str(field_id), {})[str(spw_id)] = {
            "chan": chan_text,
            "fitorder": fitorder,
        }
    if missing:
        detail = ", ".join(f"field {field}/SPW {spw}" for field, spw in missing)
        raise ValueError(f"Line-free selection does not explicitly cover: {detail}")
    return fitspec


def _canonical_fitspec(value: Any) -> str:
    if not isinstance(value, dict):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    normalized = {}
    for field_id, spws in value.items():
        if not isinstance(spws, dict):
            raise ValueError("Compiled fitspec must map fields to SPW records")
        normalized_spws = {}
        for spw_id, record in spws.items():
            if isinstance(record, dict):
                channels = record.get("chan", record.get("channels", ""))
                order = int(record.get("fitorder", 0))
            else:
                channels, order = str(record), 0
            ranges = []
            for value_range in str(channels).split(";"):
                if not value_range:
                    continue
                match = value_range.strip().split("~", 1)
                if len(match) == 1:
                    ranges.append([int(match[0]), int(match[0])])
                elif len(match) == 2:
                    ranges.append([int(match[0]), int(match[1])])
                else:
                    raise ValueError(f"Invalid compiled fitspec channel range: {value_range!r}")
            canonical_ranges = _normalize_ranges(ranges, max([end for _, end in ranges], default=0) + 1, int(field_id), int(spw_id)) if ranges else ""
            normalized_spws[str(int(spw_id))] = {"chan": canonical_ranges, "fitorder": order}
        normalized[str(int(field_id))] = normalized_spws
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"))


def _fitspec_subset(value: dict, required: list[tuple[int, int]]) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Compiled fitspec must be a field-to-SPW dictionary")
    subset = {}
    for field_id, spw_id in required:
        field_record = value.get(str(field_id), value.get(field_id))
        if not isinstance(field_record, dict):
            raise ValueError(f"Compiled fitspec is missing field {field_id}")
        spw_record = field_record.get(str(spw_id), field_record.get(spw_id))
        if spw_record is None:
            raise ValueError(f"Compiled fitspec is missing field {field_id}, SPW {spw_id}")
        subset.setdefault(str(field_id), {})[str(spw_id)] = spw_record
    return subset


def _verify_linefree_identity(vis: Path, selection: dict, required: list[tuple[int, int]], column: str) -> None:
    identity = selection.get("identity")
    if not isinstance(identity, dict):
        raise ValueError("line_free_selection.identity is required")
    identity_path = identity.get("measurement_set", identity.get("ms", selection.get("ms", selection.get("measurement_set"))))
    if not identity_path or Path(identity_path).expanduser().resolve() != vis:
        raise ValueError("line-free identity does not name the input Measurement Set")
    if _column_name(column) != str(identity.get("visibility_column", "")).upper():
        raise ValueError("line-free identity was reviewed against a different visibility column")

    field_records = identity.get("fields")
    spw_records = identity.get("spws")
    pair_records = identity.get("field_spw")
    if not isinstance(field_records, list) or not isinstance(spw_records, list) or not isinstance(pair_records, list):
        raise ValueError("line-free identity needs fields, spws and field_spw metadata records")
    field_identity = {}
    for field in field_records:
        field_id = int(field.get("field_id", field.get("id", -1)))
        field_identity[field_id] = field
    spw_identity = {}
    for spw in spw_records:
        spw_id = int(spw.get("spw_id", spw.get("id", -1)))
        spw_identity[spw_id] = spw

    casatools = _require_casa_tools()
    _table_summary(vis, require_column=_column_name(column))
    field_table = _open_table(casatools.table, vis / "FIELD")
    try:
        field_names = [str(name) for name in field_table.getcol("NAME")]
    finally:
        field_table.close()
    spw_table = _open_table(casatools.table, vis / "SPECTRAL_WINDOW")
    live_spws = {}
    try:
        for spw_id in sorted({spw for _, spw in required}):
            if spw_id < 0 or spw_id >= spw_table.nrows():
                raise ValueError(f"Required SPW {spw_id} is absent from the input Measurement Set")
            frequencies = [float(value) for value in spw_table.getcell("CHAN_FREQ", spw_id)]
            nchan = len(frequencies)
            freq_ref = int(spw_table.getcell("MEAS_FREQ_REF", spw_id))
            digest = hashlib.sha256(b"".join(struct.pack("<d", value) for value in frequencies)).hexdigest()
            expected = spw_identity.get(spw_id)
            if expected is None:
                raise ValueError(f"Line-free identity is missing SPW {spw_id}")
            if int(expected.get("nchan", -1)) != nchan:
                raise ValueError(f"SPW {spw_id} channel count changed since line-free review")
            if int(expected.get("native_frequency_reference_code", -1)) != freq_ref:
                raise ValueError(f"SPW {spw_id} frequency reference changed since line-free review")
            expected_hash = expected.get("channel_freq_sha256", expected.get("channel_frequency_sha256", ""))
            if str(expected_hash).lower() != digest:
                raise ValueError(f"SPW {spw_id} channel grid changed since line-free review")
            live_spws[spw_id] = {"nchan": nchan, "frequency_reference_code": freq_ref, "channel_freq_sha256": digest}
    finally:
        spw_table.close()

    reviewed_pairs = {
        (int(item["field_id"]), int(item["spw_id"]))
        for item in pair_records
        if isinstance(item, dict) and "field_id" in item and "spw_id" in item
    }
    for field_id, spw_id in required:
        if (field_id, spw_id) not in reviewed_pairs:
            raise ValueError(f"Line-free identity is missing field/SPW pair {field_id}/{spw_id}")
        if field_id < 0 or field_id >= len(field_names):
            raise ValueError(f"Required field {field_id} is absent from the input Measurement Set")
        expected_field = field_identity.get(field_id)
        if expected_field is None:
            raise ValueError(f"Line-free identity is missing field {field_id}")
        if str(expected_field.get("name", "")) != field_names[field_id]:
            raise ValueError(f"Field {field_id} name changed since line-free review")
        fit_window = next((
            item for item in selection["windows"]
            if int(item["field_id"]) == field_id and int(item["spw_id"]) == spw_id
            and item.get("decision") == "accepted"
        ), None)
        if fit_window is None or int(fit_window.get("nchan", -1)) != live_spws[spw_id]["nchan"]:
            raise ValueError(f"Line-free channel window for field {field_id}, SPW {spw_id} has stale dimensions")

    # Confirm every explicitly required field/SPW pair still has rows in this MS.
    metadata = casatools.msmetadata()
    if not metadata.open(str(vis)):
        metadata.done()
        raise RuntimeError(f"Could not read Measurement Set metadata: {vis}")
    try:
        spws_by_field = metadata.spwsforfields()
        for field_id, spw_id in required:
            available = {int(value) for value in spws_by_field.get(str(field_id), [])}
            if spw_id not in available:
                raise ValueError(f"Field {field_id}, SPW {spw_id} is not present in the input data")
    finally:
        metadata.done()


def _field_spw_groups(required: list[tuple[int, int]]) -> list[tuple[list[int], list[int]]]:
    """Group field/SPW pairs into complete rectangles safe for uvcontsub."""
    spws_by_fields: dict[tuple[int, ...], list[int]] = {}
    field_to_spws: dict[int, set[int]] = {}
    for field_id, spw_id in required:
        field_to_spws.setdefault(field_id, set()).add(spw_id)
    for field_id, spws in field_to_spws.items():
        spws_by_fields.setdefault(tuple(sorted(spws)), []).append(field_id)
    return [
        (sorted(fields), list(spws))
        for spws, fields in sorted(spws_by_fields.items(), key=lambda item: (item[0], item[1]))
    ]


def subtract_continuum(params: dict, out: Path) -> dict:
    """Run `uvcontsub` only with accepted, explicit line-free fitspec coverage."""
    out = _empty_output_dir(out)
    vis = _input_path(params.get("vis"))
    _reject_path_overlap(out, [vis])
    selection = params.get("line_free_selection")
    if not isinstance(selection, dict):
        raise ValueError("line_free_selection is required; continuum fits must be explicit")
    selected_ms = selection.get("ms", selection.get("measurement_set"))
    if selected_ms is None:
        selected_ms = selection.get("identity", {}).get("ms", selection.get("identity", {}).get("measurement_set"))
    if not selected_ms or Path(selected_ms).expanduser().resolve() != vis:
        raise ValueError("line_free_selection identity does not match the input Measurement Set")
    column = str(params.get("datacolumn", "")).lower()
    if column not in {"data", "corrected", "model", "float_data", "lag_data"}:
        raise ValueError("datacolumn must explicitly name the input visibility column")
    required = _pair_list(params.get("required_field_spws"))
    _verify_linefree_identity(vis, selection, required, column)
    fitspec = _build_fitspec(selection, required, params.get("fitorder"))
    supplied_fitspec = selection.get("compiled_fitspec", selection.get("fitspec"))
    if supplied_fitspec is not None:
        supplied_subset = _fitspec_subset(supplied_fitspec, required)
        if _canonical_fitspec(supplied_subset) != _canonical_fitspec(fitspec):
            raise ValueError("line_free_selection fitspec does not match the requested accepted channel ranges")
    task = _require_casa_tasks().uvcontsub
    excluded = _INTERNAL_KEYS | {"datacolumn"}
    base_name = _safe_leaf(params.get("name"), "continuum_subtracted.ms")
    groups = _field_spw_groups(required)
    products = []
    for index, (fields, spws) in enumerate(groups):
        if len(groups) == 1:
            output_name = base_name
        elif base_name.endswith(".ms"):
            output_name = f"{base_name[:-3]}_group{index + 1}.ms"
        else:
            output_name = f"{base_name}_group{index + 1}"
        outputvis = out / output_name
        if outputvis.exists():
            raise FileExistsError(f"uvcontsub output already exists: {outputvis}")
        group_fitspec = {
            str(field_id): {
                str(spw_id): fitspec[str(field_id)][str(spw_id)] for spw_id in spws
            }
            for field_id in fields
        }
        kwargs = _task_kwargs(params, excluded=excluded)
        kwargs.update({
            "vis": str(vis),
            "outputvis": str(outputvis),
            "field": ",".join(str(value) for value in fields),
            "spw": ",".join(str(value) for value in spws),
            "fitspec": group_fitspec,
            "datacolumn": column,
        })
        result = call_casa_task("uvcontsub", task, **kwargs)
        if not outputvis.is_dir():
            raise RuntimeError(f"uvcontsub did not create its output Measurement Set: {outputvis}")
        summary = _table_summary(outputvis, require_data=True)
        products.append({
            "path": str(outputvis),
            "fields": fields,
            "spws": spws,
            "fitspec": group_fitspec,
            "summary": summary,
            "task_result": _as_json(result),
            "parameters": _as_json(kwargs),
        })
    return {
        "stage": "subtract-continuum",
        "status": "completed",
        "inputs": [str(vis)],
        "parameters": {
            "required_field_spws": [list(pair) for pair in required],
            "uvcontsub_calls": [item["parameters"] for item in products],
        },
        "outputs": [item["path"] for item in products],
        "qa": {"outputs": [{"path": item["path"], "fields": item["fields"], "spws": item["spws"], "output_ms": item["summary"], "continuum_subtracted_column": "DATA"} for item in products]},
        "task_result": [item["task_result"] for item in products],
    }


def _solution_summary(caltable: Path) -> dict:
    casatools = _require_casa_tools()
    table = _open_table(casatools.table, caltable)
    try:
        columns = set(table.colnames())
        rows = int(table.nrows())
        if rows < 1:
            raise RuntimeError(f"gaincal produced an empty calibration table: {caltable}")
        summary = {"path": str(caltable), "rows": rows}
        if "FLAG" in columns:
            flags = table.getcol("FLAG")
            count = int(flags.size)
            flagged = int(flags.sum())
            summary["flagged_fraction"] = float(flagged) / count if count else None
            summary["solution_count"] = count
            summary["valid_solution_count"] = count - flagged
        else:
            summary["flagged_fraction"] = None
        return summary
    finally:
        table.close()


def _has_nonzero_model(vis: Path) -> bool:
    casatools = _require_casa_tools()
    table = _open_table(casatools.table, vis)
    try:
        if "MODEL_DATA" not in set(table.colnames()) or table.nrows() < 1:
            return False
        for row in range(min(8, int(table.nrows()))):
            model = table.getcell("MODEL_DATA", row)
            if hasattr(model, "size") and int(model.size) and bool((abs(model) > 0).any()):
                return True
        return False
    finally:
        table.close()


def selfcal_round(params: dict, out: Path) -> dict:
    """Solve on a private MS copy; apply to a separate private target only if accepted."""
    out = _empty_output_dir(out)
    source = _input_path(params.get("vis"))
    for key in ("field", "spw", "solint", "refant"):
        if not str(params.get(key, "")).strip():
            raise ValueError(f"selfcal-round requires explicit {key}")
    if "accept" not in params or not isinstance(params["accept"], bool):
        raise ValueError("accept must be an explicit boolean decision for this self-calibration round")
    apply_source = None
    if params["accept"]:
        if not params.get("apply_vis"):
            raise ValueError("accepted self-calibration requires an explicit apply_vis target")
        apply_source = _input_path(params["apply_vis"], "apply_vis")
    _reject_path_overlap(out, [source] + ([apply_source] if apply_source else []))
    private_vis = out / "private.ms"
    shutil.copytree(source, private_vis, symlinks=False)
    caltable = out / "selfcal.cal"
    if caltable.exists():
        raise FileExistsError(f"Calibration table already exists: {caltable}")
    task = _require_casa_tasks()
    model_image = params.get("model_image")
    ft_result = None
    if model_image:
        model_image = _input_path(model_image, "model_image")
        ft_kwargs = {
            "vis": str(private_vis),
            "model": str(model_image),
            "field": params["field"],
            "spw": params["spw"],
            "usescratch": True,
            "incremental": False,
        }
        ft_result = call_casa_task("ft", task.ft, **ft_kwargs)
        model_source = "ft:model_image"
    elif _has_nonzero_model(private_vis):
        model_source = "MODEL_DATA"
    else:
        raise ValueError(
            "Self-calibration requires nonzero MODEL_DATA or an explicit model_image for ft"
        )
    solve_kwargs = _task_kwargs(params, excluded=_INTERNAL_KEYS | {"interp", "calwt", "applymode"})
    solve_kwargs.update({"vis": str(private_vis), "caltable": str(caltable)})
    gain_result = call_casa_task("gaincal", task.gaincal, **solve_kwargs)
    if not caltable.is_dir():
        raise RuntimeError(f"gaincal did not create its calibration table: {caltable}")
    solution = _solution_summary(caltable)
    max_flagged_fraction = params.get("max_flagged_fraction")
    if max_flagged_fraction is not None:
        threshold = float(max_flagged_fraction)
        if not 0 <= threshold <= 1:
            raise ValueError("max_flagged_fraction must be between 0 and 1")
        measured = solution.get("flagged_fraction")
        if measured is None or measured > threshold:
            raise RuntimeError(
                f"Self-calibration solution flagged fraction {measured} exceeds configured limit {threshold}"
            )
    applied = False
    apply_result = None
    applied_vis = None
    if params["accept"]:
        apply_kwargs = params.get("applycal", {})
        if not isinstance(apply_kwargs, dict):
            raise ValueError("applycal must be an object of CASA applycal keyword arguments")
        apply_kwargs = dict(apply_kwargs)
        if "vis" in apply_kwargs:
            raise ValueError("applycal.vis is fixed to the private apply target")
        apply_kwargs.setdefault("field", params.get("apply_field", params["field"]))
        apply_kwargs.setdefault("spw", params.get("apply_spw", params["spw"]))
        apply_kwargs.setdefault("gaintable", [str(caltable)])
        if apply_kwargs["gaintable"] != [str(caltable)]:
            raise ValueError("applycal.gaintable must refer only to this round's private calibration table")
        applied_vis = out / "applied.ms"
        shutil.copytree(apply_source, applied_vis, symlinks=False)
        apply_result = call_casa_task("applycal", task.applycal, vis=str(applied_vis), **apply_kwargs)
        summary = _table_summary(applied_vis)
        if "CORRECTED_DATA" not in summary["columns"]:
            raise RuntimeError("applycal completed without a CORRECTED_DATA column in the private apply target")
        applied = True
    else:
        summary = _table_summary(private_vis)
    return {
        "stage": "selfcal-round",
        "status": "accepted_applied" if applied else "solved_not_applied",
        "inputs": [str(source)] + ([str(apply_source)] if apply_source else []),
        "parameters": _as_json(solve_kwargs),
        "outputs": [str(private_vis), str(caltable)] + ([str(applied_vis)] if applied_vis else []),
        "qa": {"solution": solution, "model_source": model_source, "private_ms": summary, "accepted": params["accept"], "applied": applied},
        "task_result": {"ft": _as_json(ft_result), "gaincal": _as_json(gain_result), "applycal": _as_json(apply_result)},
        "acceptance_note": str(params.get("acceptance_note", "")),
    }


def _fits_summary(path: Path, require_beam: bool = False) -> dict:
    try:
        import numpy as np
        from astropy.io import fits
    except Exception:
        return _fits_summary_stdlib(path, require_beam=require_beam)
    with fits.open(str(path), memmap=True, checksum=True) as hdus:
        hdu = next((item for item in hdus if getattr(item, "data", None) is not None), None)
        if hdu is None:
            raise RuntimeError(f"FITS file has no image data: {path}")
        shape = [int(value) for value in hdu.data.shape]
        if not shape or any(value < 1 for value in shape):
            raise RuntimeError(f"FITS image has an invalid shape: {path}")
        header = hdu.header
        if int(header.get("NAXIS", 0)) < 2:
            raise RuntimeError(f"FITS image lacks two spatial axes: {path}")
        if not header.get("CTYPE1") or not header.get("CTYPE2"):
            raise RuntimeError(f"FITS image is missing spatial WCS axes: {path}")
        beam = {key: header.get(key) for key in ("BMAJ", "BMIN", "BPA") if key in header}
        beam_in_header = _valid_beam(beam)
        beam_table = _astropy_beams_summary(hdus)
        if require_beam and not beam_in_header and not beam_table:
            raise RuntimeError(f"FITS header and BEAMS extension lack valid restoring beam metadata: {path}")
        # A strided view samples large products without loading their full pixels.
        sample = np.asarray(hdu.data[tuple(slice(None, None, max(1, size // 64)) for size in shape)])
        finite = np.isfinite(sample)
        if not finite.any():
            raise RuntimeError(f"FITS image has no finite sampled pixels: {path}")
        return {
            "path": str(path),
            "shape": shape,
            "spectral_axis_length": next((int(header.get(f"NAXIS{axis}", 0)) for axis in range(1, naxis + 1)
                                           if any(token in str(header.get(f"CTYPE{axis}", "")).upper() for token in ("FREQ", "VELO", "VRAD", "VOPT", "WAVE", "AWAV", "FELO", "BETA", "ZOPT"))), None),
            "brightness_unit": str(header.get("BUNIT", "")),
            "wcs_axes": [str(header["CTYPE1"]), str(header["CTYPE2"])],
            "restoring_beam": _as_json(beam if beam_in_header else beam_table),
            "finite_sample_fraction": float(finite.sum()) / int(finite.size),
        }


def _fits_card_value(card: bytes) -> Any:
    if len(card) != 80 or card[8:10] != b"= ":
        return None
    raw = card[10:].decode("ascii", "replace").rstrip()
    quoted = False
    end = len(raw)
    for index, char in enumerate(raw):
        if char == "'":
            quoted = not quoted
        elif char == "/" and not quoted:
            end = index
            break
    value = raw[:end].strip()
    if value.startswith("'"):
        return value[1:].split("'", 1)[0].strip()
    if value in {"T", "F"}:
        return value == "T"
    try:
        if any(char in value for char in ".EeDd"):
            return float(value.replace("D", "E").replace("d", "e"))
        return int(value)
    except ValueError:
        return value


def _valid_beam(beam: dict) -> bool:
    try:
        return (
            all(key in beam for key in ("BMAJ", "BMIN", "BPA"))
            and math.isfinite(float(beam["BMAJ"]))
            and math.isfinite(float(beam["BMIN"]))
            and math.isfinite(float(beam["BPA"]))
            and float(beam["BMAJ"]) > 0
            and float(beam["BMIN"]) > 0
        )
    except (TypeError, ValueError):
        return False


def _astropy_beams_summary(hdus) -> Optional[dict]:
    for hdu in hdus:
        if str(getattr(hdu, "header", {}).get("EXTNAME", "")).strip().upper() != "BEAMS":
            continue
        data = getattr(hdu, "data", None)
        names = {str(name).upper(): name for name in (getattr(data, "names", None) or [])}
        if data is None or not all(key in names for key in ("BMAJ", "BMIN", "BPA")):
            return None
        try:
            major, minor, angle = (data[names[key]] for key in ("BMAJ", "BMIN", "BPA"))
            valid = [
                math.isfinite(float(a)) and math.isfinite(float(b)) and math.isfinite(float(c)) and float(a) > 0 and float(b) > 0
                for a, b, c in zip(major, minor, angle)
            ]
        except (TypeError, ValueError, KeyError):
            return None
        if not valid or not all(valid):
            return None
        units = {}
        for key in ("BMAJ", "BMIN", "BPA"):
            try:
                units[key] = str(hdu.columns[key].unit or "")
            except (AttributeError, KeyError, TypeError):
                units[key] = ""
        return {
            "source": "BEAMS extension",
            "rows": int(len(valid)),
            "valid_rows": int(sum(valid)),
            "units": units,
        }
    return None


def _fits_header_stdlib(handle) -> tuple[dict, int]:
    header = {}
    consumed = 0
    found_end = False
    while not found_end:
        block = handle.read(2880)
        if len(block) != 2880:
            raise RuntimeError("FITS header is truncated before END card")
        consumed += len(block)
        for offset in range(0, 2880, 80):
            card = block[offset:offset + 80]
            keyword = card[:8].decode("ascii", "replace").strip()
            if keyword == "END":
                found_end = True
                break
            value = _fits_card_value(card)
            if value is not None:
                header[keyword] = value
    return header, consumed


def _fits_summary_stdlib(path: Path, require_beam: bool = False) -> dict:
    """Validate ordinary FITS image HDUs without importing optional CASA deps."""
    with path.open("rb") as handle:
        header, data_offset = _fits_header_stdlib(handle)
        naxis = int(header.get("NAXIS", 0))
        bitpix = int(header.get("BITPIX", 0))
        if naxis < 2:
            raise RuntimeError(f"FITS image lacks two spatial axes: {path}")
        if bitpix not in {8, 16, 32, 64, -32, -64}:
            raise RuntimeError(f"FITS image uses unsupported BITPIX={bitpix}: {path}")
        fits_shape = [int(header.get(f"NAXIS{axis}", 0)) for axis in range(1, naxis + 1)]
        if any(value < 1 for value in fits_shape):
            raise RuntimeError(f"FITS image has invalid axis dimensions: {path}")
        data_bytes = math.prod(fits_shape) * abs(bitpix) // 8
        if data_offset + data_bytes > path.stat().st_size:
            raise RuntimeError(f"FITS image data is truncated: {path}")
        if not header.get("CTYPE1") or not header.get("CTYPE2"):
            raise RuntimeError(f"FITS image is missing spatial WCS axes: {path}")
        beam = {key: header.get(key) for key in ("BMAJ", "BMIN", "BPA") if key in header}
        beam_in_header = _valid_beam(beam)
        beam_table = _fits_beams_summary_stdlib(handle, data_offset + ((data_bytes + 2879) // 2880) * 2880, path.stat().st_size)
        if require_beam and not beam_in_header and not beam_table:
            raise RuntimeError(f"FITS header and BEAMS extension lack valid restoring beam metadata: {path}")
        bytes_per = abs(bitpix) // 8
        sample_count = min(64, math.prod(fits_shape))
        sample_indices = sorted({
            int(round(index * (math.prod(fits_shape) - 1) / max(1, sample_count - 1)))
            for index in range(sample_count)
        })
        code = {8: "B", 16: "h", 32: "i", 64: "q", -32: "f", -64: "d"}[bitpix]
        blank = header.get("BLANK")
        finite_count = 0
        for index in sample_indices:
            handle.seek(data_offset + index * bytes_per)
            raw = handle.read(bytes_per)
            if len(raw) != bytes_per:
                raise RuntimeError(f"FITS image data sample is truncated: {path}")
            value = struct.unpack(">" + code, raw)[0]
            if bitpix > 0:
                finite_count += int(blank is None or value != blank)
            else:
                finite_count += int(math.isfinite(float(value)))
        if finite_count == 0:
            raise RuntimeError(f"FITS image has no finite sampled pixels: {path}")
        return {
            "path": str(path),
            "shape": list(reversed(fits_shape)),
            "spectral_axis_length": next((fits_shape[axis - 1] for axis in range(1, naxis + 1)
                                           if any(token in str(header.get(f"CTYPE{axis}", "")).upper() for token in ("FREQ", "VELO", "VRAD", "VOPT", "WAVE", "AWAV", "FELO", "BETA", "ZOPT"))), None),
            "brightness_unit": str(header.get("BUNIT", "")),
            "wcs_axes": [str(header["CTYPE1"]), str(header["CTYPE2"])],
            "restoring_beam": _as_json(beam if beam_in_header else beam_table),
            "finite_sample_fraction": float(finite_count) / len(sample_indices),
            "validation_backend": "stdlib-fits-header-and-sampled-pixels",
        }


def _fits_hdu_data_size(header: dict) -> int:
    naxis = int(header.get("NAXIS", 0))
    if str(header.get("XTENSION", "")).strip().upper() in {"BINTABLE", "TABLE"}:
        return int(header.get("NAXIS1", 0)) * int(header.get("NAXIS2", 0)) + int(header.get("PCOUNT", 0))
    count = math.prod(int(header.get(f"NAXIS{axis}", 0)) for axis in range(1, naxis + 1)) if naxis else 0
    return abs(int(header.get("BITPIX", 0))) // 8 * count + int(header.get("PCOUNT", 0))


def _fits_beams_summary_stdlib(handle, offset: int, file_size: int) -> Optional[dict]:
    while offset + 2880 <= file_size:
        handle.seek(offset)
        try:
            header, header_bytes = _fits_header_stdlib(handle)
        except RuntimeError:
            return None
        data_offset = offset + header_bytes
        if str(header.get("EXTNAME", "")).strip().upper() == "BEAMS":
            fields = {}
            offset_in_row = 0
            widths = {"A": 1, "B": 1, "I": 2, "J": 4, "K": 8, "E": 4, "D": 8, "C": 8, "M": 16, "L": 1}
            for index in range(1, int(header.get("TFIELDS", 0)) + 1):
                name = str(header.get(f"TTYPE{index}", "")).strip().upper()
                form = str(header.get(f"TFORM{index}", "")).strip().upper()
                match = re.match(r"(\d*)([A-Z])", form)
                if not match:
                    return None
                repeat = int(match.group(1) or "1")
                code = match.group(2)
                width = ((repeat + 7) // 8) if code == "X" else repeat * widths.get(code, 0)
                if width <= 0:
                    return None
                fields[name] = (offset_in_row, code, width, repeat, str(header.get(f"TUNIT{index}", "")))
                offset_in_row += width
            if not all(key in fields for key in ("BMAJ", "BMIN", "BPA")):
                return None
            rows = int(header.get("NAXIS2", 0))
            row_width = int(header.get("NAXIS1", 0))
            if rows < 1 or row_width < offset_in_row:
                return None
            values = {key: [] for key in ("BMAJ", "BMIN", "BPA")}
            for row in range(rows):
                for key in values:
                    col_offset, code, width, repeat, _ = fields[key]
                    if code not in {"E", "D"} or repeat < 1:
                        return None
                    handle.seek(data_offset + row * row_width + col_offset)
                    raw = handle.read(width)
                    if len(raw) != width:
                        return None
                    scalar_format = "f" if code == "E" else "d"
                    values[key].append(float(struct.unpack(">" + scalar_format, raw[:4 if code == "E" else 8])[0]))
            valid = [
                math.isfinite(a) and math.isfinite(b) and math.isfinite(c) and a > 0 and b > 0
                for a, b, c in zip(values["BMAJ"], values["BMIN"], values["BPA"])
            ]
            if not valid or not all(valid):
                return None
            return {
                "source": "BEAMS extension",
                "rows": rows,
                "valid_rows": int(sum(valid)),
                "units": {key: fields[key][4] for key in ("BMAJ", "BMIN", "BPA")},
            }
        data_bytes = _fits_hdu_data_size(header)
        next_offset = data_offset + ((data_bytes + 2879) // 2880) * 2880
        if next_offset <= offset:
            return None
        offset = next_offset
    return None


def _default_fits_leaf(image: Path) -> str:
    name = image.name
    if name.endswith(".image.tt0"):
        name = name[:-len(".image.tt0")]
    elif name.endswith(".image"):
        name = name[:-len(".image")]
    return (name or image.name) + ".fits"


def _pbcor_image(image: Path, config: Any, out: Path, index: int) -> Optional[Path]:
    if config in (None, False):
        return None
    if not isinstance(config, dict):
        raise ValueError("pbcor must be an object containing pbimage and optional cutoff/mode")
    pbimage = _input_path(config.get("pbimage"), "pbimage")
    leaf = _safe_leaf(config.get("name"), image.name + ".pbcor")
    destination = out / leaf
    if destination.exists():
        raise FileExistsError(f"Primary-beam-corrected image already exists: {destination}")
    task = _require_casa_tasks().impbcor
    kwargs = {key: value for key, value in config.items() if key not in {"pbimage", "name"}}
    kwargs.update({"imagename": str(image), "pbimage": str(pbimage), "outfile": str(destination), "overwrite": False})
    call_casa_task("impbcor", task, **kwargs)
    if not destination.is_dir():
        raise RuntimeError(f"impbcor did not create its image: {destination}")
    _image_summary(destination)
    return destination


def _export_one(task, image: Path, fits_path: Path, task_params: dict, require_beam: bool = False) -> dict:
    if not image.is_dir():
        raise FileNotFoundError(f"CASA image does not exist: {image}")
    if fits_path.exists():
        raise FileExistsError(f"FITS output already exists: {fits_path}")
    kwargs = dict(task_params)
    kwargs.update({"imagename": str(image), "fitsimage": str(fits_path), "overwrite": False})
    result = call_casa_task("exportfits", task, **kwargs)
    if not fits_path.is_file() or fits_path.stat().st_size < 2880:
        raise RuntimeError(f"exportfits did not create a valid FITS file: {fits_path}")
    return {"path": str(fits_path), "qa": _fits_summary(fits_path, require_beam=require_beam), "task_result": _as_json(result), "parameters": _as_json(kwargs)}


def export_products(params: dict, out: Path) -> dict:
    """Export selected CASA images to new FITS files and validate headers/data."""
    out = _empty_output_dir(out)
    products = params.get("products", params.get("images"))
    if not isinstance(products, (list, tuple)) or not products:
        raise ValueError("products must be a non-empty list of CASA image paths or {image, fits} objects")
    task = _require_casa_tasks().exportfits
    task_params = params.get("exportfits", {})
    if not isinstance(task_params, dict):
        raise ValueError("exportfits must be an object of CASA exportfits keyword arguments")
    outputs = []
    for index, product in enumerate(products, start=1):
        if isinstance(product, dict):
            image = _input_path(product.get("image"), "image")
            leaf = _safe_leaf(product.get("fits"), _default_fits_leaf(image))
            pbcor_config = product.get("pbcor", params.get("pbcor"))
        else:
            image = _input_path(product, "image")
            leaf = _safe_leaf(None, _default_fits_leaf(image))
            pbcor_config = params.get("pbcor")
        pb_inputs = [image]
        if isinstance(pbcor_config, dict) and pbcor_config.get("pbimage"):
            pb_inputs.append(_input_path(pbcor_config["pbimage"], "pbimage"))
        _reject_path_overlap(out, pb_inputs)
        corrected = _pbcor_image(image, pbcor_config, out, index)
        export_image = corrected or image
        outputs.append({
            "source_image": str(image),
            "pbcor_image": str(corrected) if corrected else None,
            **_export_one(task, export_image, out / leaf, task_params, require_beam=bool(params.get("require_beam", False))),
        })
    return {
        "stage": "export-products",
        "status": "completed",
        "inputs": [item["source_image"] for item in outputs],
        "parameters": {"exportfits": _as_json(task_params), "pbcor": _as_json(params.get("pbcor")), "require_beam": bool(params.get("require_beam", False))},
        "outputs": [value for item in outputs for value in ([item["pbcor_image"]] if item["pbcor_image"] else []) + [item["path"]]],
        "qa": {"fits": [item["qa"] for item in outputs]},
        "task_result": [item["task_result"] for item in outputs],
    }


def _qa_one(path: Path, expected_type: str, require_beam: bool) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"QA product does not exist: {path}")
    kind = expected_type
    if kind == "auto":
        if path.is_file() and path.suffix.lower() in {".fits", ".fit", ".fts"}:
            kind = "fits"
        elif path.is_dir() and (path / "FIELD").is_dir() and (path / "SPECTRAL_WINDOW").is_dir():
            kind = "measurement-set"
        elif path.is_dir() and (path / "table.dat").is_file():
            kind = "casa-image"
        else:
            raise ValueError(f"Could not identify QA product type from path: {path}")
    if kind == "fits":
        if not path.is_file():
            raise ValueError(f"Expected a FITS file: {path}")
        return {"type": kind, **_fits_summary(path, require_beam=require_beam)}
    if kind == "casa-image":
        if not path.is_dir():
            raise ValueError(f"Expected a CASA image directory: {path}")
        return {"type": kind, **_image_summary(path, require_beam=require_beam)}
    if kind == "measurement-set":
        if not path.is_dir():
            raise ValueError(f"Expected a Measurement Set directory: {path}")
        summary = _table_summary(path)
        for child in ("FIELD", "SPECTRAL_WINDOW"):
            child_path = path / child
            if not child_path.is_dir():
                raise RuntimeError(f"Measurement Set is missing {child}: {path}")
        summary["fields_table"] = str(path / "FIELD")
        summary["spectral_window_table"] = str(path / "SPECTRAL_WINDOW")
        return {"type": kind, **summary}
    raise ValueError("expected_type must be one of auto, fits, casa-image, measurement-set")


def qa(params: dict, out: Path) -> dict:
    """Run concrete readability, dimensions, WCS/beam and finite-pixel checks."""
    out = _empty_output_dir(out)
    products = params.get("products")
    if not isinstance(products, (list, tuple)) or not products:
        raise ValueError("products must be a non-empty list of product paths")
    expected_type = str(params.get("expected_type", "auto"))
    require_beam = bool(params.get("require_beam", False))
    results = []
    for value in products:
        if not isinstance(value, (str, Path)):
            raise ValueError("Each QA product must be a path")
        path = Path(value).expanduser().resolve()
        _reject_path_overlap(out, [path])
        results.append(_qa_one(path, expected_type, require_beam))
    minimum_channels = params.get("minimum_channels")
    if minimum_channels is not None:
        minimum_channels = int(minimum_channels)
        for result in results:
            spectral_length = result.get("spectral_axis_length")
            if spectral_length is None:
                raise RuntimeError(f"Product {result['path']} has no identifiable spectral axis")
            if spectral_length < minimum_channels:
                raise RuntimeError(
                    f"Product {result['path']} has {spectral_length} channels; expected at least {minimum_channels}"
                )
    return {
        "stage": "qa",
        "status": "passed",
        "inputs": [result["path"] for result in results],
        "parameters": {"expected_type": expected_type, "require_beam": require_beam, "minimum_channels": minimum_channels},
        "outputs": [],
        "qa": {"products": results},
    }
