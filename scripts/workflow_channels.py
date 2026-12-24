"""Plot, validate, and privately flag native Measurement Set channels.

This module deliberately imports CASA only inside the task that needs it, so
its argument validation and CLI help remain available in ordinary Python.
"""

import argparse
from contextlib import contextmanager
import hashlib
import json
import math
import os
import re
from pathlib import Path
import shutil
import struct
import subprocess
import sys

from operation_log import call_casa_task, record_casa_task


_VISIBILITY_COLUMNS = {
    "DATA": "data",
    "CORRECTED_DATA": "corrected",
    "MODEL_DATA": "model",
    "FLOAT_DATA": "float_data",
}


@contextmanager
def _open_table(table_factory, path):
    table = table_factory()
    if not table.open(str(path), nomodify=True):
        raise RuntimeError("Could not open CASA table: {}".format(path))
    try:
        yield table
    finally:
        table.close()


def _casa_table_factory():
    try:
        from casatools import table
    except ImportError as exc:
        raise RuntimeError(
            "Run this task with a Python environment that provides CASA 6 casatools"
        ) from exc
    return table


def _casa_version():
    try:
        from casatools import version_string

        value = version_string()
    except (ImportError, AttributeError, TypeError):
        return "unknown"
    return str(value)


def _task(name):
    if name == "plotms":
        try:
            from casaplotms import plotms
        except ImportError as exc:
            raise RuntimeError(
                "Run this task with a CASA Python environment that provides casaplotms"
            ) from exc
        return plotms
    if name == "flagdata":
        try:
            from casatasks import flagdata
        except ImportError as exc:
            raise RuntimeError(
                "Run this task with a CASA Python environment that provides casatasks"
            ) from exc
        return flagdata
    raise ValueError("Unsupported CASA task: {}".format(name))


def _prepare_out(out, ms_path=None):
    out = Path(out).expanduser()
    if out.is_symlink() or not out.is_dir():
        raise ValueError("out must be an existing, non-symlink directory")
    out = out.resolve()
    if any(out.iterdir()):
        raise ValueError("out must be an empty directory: {}".format(out))
    if ms_path is not None:
        ms_path = Path(ms_path).expanduser().resolve()
        if out == ms_path or ms_path in out.parents or out in ms_path.parents:
            raise ValueError("out and the Measurement Set must be separate paths")
    return out


def _ms_path(params):
    value = params.get("ms")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("params.ms must be a Measurement Set path")
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise FileNotFoundError("Measurement Set directory does not exist: {}".format(path))
    return path


def _jsonable(value):
    if hasattr(value, "tolist"):
        return _jsonable(value.tolist())
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Cannot encode a non-finite number in a result")
        return value
    if hasattr(value, "item"):
        return _jsonable(value.item())
    raise TypeError("Value is not JSON-safe: {}".format(type(value).__name__))


def _write_json(path, value):
    with Path(path).open("w", encoding="utf-8") as handle:
        json.dump(_jsonable(value), handle, indent=2, sort_keys=True, allow_nan=False)
        handle.write("\n")


def _int_id(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("{} must be a non-negative integer".format(label))
    return value


def _field_phase_dir(value):
    if hasattr(value, "tolist"):
        value = value.tolist()
    if not isinstance(value, (tuple, list)):
        value = [value]
    if value and isinstance(value[0], (tuple, list)):
        return [_field_phase_dir(item) for item in value]
    result = [float(item) for item in value]
    if not all(math.isfinite(item) for item in result):
        raise ValueError("FIELD.PHASE_DIR contains a non-finite coordinate")
    return result


def _grid_sha256(frequencies):
    digest = hashlib.sha256()
    numeric = [float(value) for value in frequencies]
    for value in numeric:
        if not math.isfinite(value):
            raise ValueError("SPW channel grid contains a non-finite frequency")
        digest.update(struct.pack("<d", value))
    return digest.hexdigest(), numeric


def _identity(table_factory, ms_path, pairs, data_column):
    data_column = str(data_column).upper()
    if data_column not in _VISIBILITY_COLUMNS:
        raise ValueError(
            "data_column must be one of {}".format(", ".join(sorted(_VISIBILITY_COLUMNS)))
        )

    with _open_table(table_factory, ms_path) as main:
        columns = set(main.colnames())
        if data_column not in columns:
            raise ValueError("Measurement Set has no {} column".format(data_column))
        row_count = int(main.nrows())

    with _open_table(table_factory, ms_path / "FIELD") as table:
        field_names = [str(value) for value in table.getcol("NAME")]
        field_dirs = [
            _field_phase_dir(table.getcell("PHASE_DIR", field_id))
            for field_id in range(table.nrows())
        ]
    with _open_table(table_factory, ms_path / "DATA_DESCRIPTION") as table:
        dd_spws = [int(value) for value in table.getcol("SPECTRAL_WINDOW_ID")]
        dd_pols = [int(value) for value in table.getcol("POLARIZATION_ID")]
    with _open_table(table_factory, ms_path / "POLARIZATION") as table:
        corr_types = [
            [int(value) for value in table.getcell("CORR_TYPE", pol_id)]
            for pol_id in range(table.nrows())
        ]
    with _open_table(table_factory, ms_path / "SPECTRAL_WINDOW") as table:
        spws = {}
        for spw_id in sorted({spw_id for _, spw_id in pairs}):
            if spw_id >= table.nrows():
                raise ValueError("SPW {} is outside the Measurement Set".format(spw_id))
            frequency_hash, frequencies = _grid_sha256(table.getcell("CHAN_FREQ", spw_id))
            if not frequencies:
                raise ValueError("SPW {} has no channels".format(spw_id))
            spws[spw_id] = {
                "spw_id": spw_id,
                "name": str(table.getcell("NAME", spw_id)),
                "nchan": len(frequencies),
                "native_frequency_reference_code": int(
                    table.getcell("MEAS_FREQ_REF", spw_id)
                ),
                "channel_freq_sha256": frequency_hash,
                "first_channel_center_hz": frequencies[0],
                "last_channel_center_hz": frequencies[-1],
            }

    fields = []
    for field_id in sorted({field_id for field_id, _ in pairs}):
        if field_id >= len(field_names):
            raise ValueError("Field {} is outside the Measurement Set".format(field_id))
        fields.append({
            "field_id": field_id,
            "name": field_names[field_id],
            "phase_dir_rad": field_dirs[field_id],
        })

    field_spw = []
    for field_id, spw_id in sorted(set(pairs)):
        ddids = [ddid for ddid, value in enumerate(dd_spws) if value == spw_id]
        if not ddids:
            raise ValueError("SPW {} has no DATA_DESCRIPTION entry".format(spw_id))
        polids = sorted({dd_pols[ddid] for ddid in ddids})
        field_spw.append({
            "field_id": field_id,
            "spw_id": spw_id,
            "data_description_ids": ddids,
            "correlation_types": [corr_types[polid] for polid in polids],
        })
    return {
        "ms": str(ms_path),
        "row_count": row_count,
        "visibility_column": data_column,
        "fields": fields,
        "spws": [spws[key] for key in sorted(spws)],
        "field_spw": field_spw,
    }


def _parse_pairs(raw_pairs, label):
    if not isinstance(raw_pairs, list) or not raw_pairs:
        raise ValueError("{} must be a non-empty list of field_id/spw_id pairs".format(label))
    pairs = []
    for item in raw_pairs:
        if isinstance(item, dict):
            field_id, spw_id = item.get("field_id"), item.get("spw_id")
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            field_id, spw_id = item
        else:
            raise ValueError("{} entries must identify field_id and spw_id".format(label))
        pairs.append((_int_id(field_id, "field_id"), _int_id(spw_id, "spw_id")))
    if len(set(pairs)) != len(pairs):
        raise ValueError("{} contains duplicate field/SPW pairs".format(label))
    return sorted(pairs)


def _selection_windows(selection):
    if not isinstance(selection, dict):
        raise ValueError("line_free_selection must be an object")
    windows = selection.get("windows")
    if not isinstance(windows, list) or not windows:
        raise ValueError("line_free_selection.windows must be a non-empty list")
    normalized = []
    seen = set()
    for window in windows:
        if not isinstance(window, dict):
            raise ValueError("Each line-free window must be an object")
        field_id = _int_id(window.get("field_id"), "window.field_id")
        spw_id = _int_id(window.get("spw_id"), "window.spw_id")
        pair = (field_id, spw_id)
        if pair in seen:
            raise ValueError("Duplicate line-free window for field/SPW {}".format(pair))
        seen.add(pair)
        decision = window.get("decision")
        if decision != "accepted":
            raise ValueError(
                "Field {} SPW {} is not accepted (decision={!r})".format(
                    field_id, spw_id, decision
                )
            )
        raw_ranges = window.get("ranges")
        if not isinstance(raw_ranges, list) or not raw_ranges:
            raise ValueError(
                "Accepted field {} SPW {} needs at least one channel range".format(
                    field_id, spw_id
                )
            )
        ranges = []
        previous_high = -1
        for raw_range in raw_ranges:
            if not isinstance(raw_range, (tuple, list)) or len(raw_range) != 2:
                raise ValueError("Each range must be [inclusive_start, inclusive_end]")
            low, high = raw_range
            low = _int_id(low, "channel range start")
            high = _int_id(high, "channel range end")
            if high < low:
                raise ValueError("Channel range end precedes its start")
            if low <= previous_high:
                raise ValueError("Channel ranges must be sorted and non-overlapping")
            previous_high = high
            ranges.append([low, high])
        evidence = window.get("evidence")
        if not isinstance(evidence, list) or not evidence or not all(
            isinstance(item, str) and item.strip() for item in evidence
        ):
            raise ValueError("Accepted windows need evidence references as non-empty strings")
        normalized.append({
            "field_id": field_id,
            "spw_id": spw_id,
            "ranges": ranges,
            "decision": decision,
            "evidence": list(evidence),
        })
    return sorted(normalized, key=lambda item: (item["field_id"], item["spw_id"]))


def _range_text(ranges):
    return ";".join(
        "{}~{}".format(low, high) if low != high else str(low)
        for low, high in ranges
    )


def _as_spw_selection(spw_id, ranges):
    return "{}:{}".format(spw_id, _range_text(ranges))


def _channel_counts(table_factory, ms_path, field_id, spw_id, data_column=None):
    """Return total and unflagged finite cell counts for each native channel."""
    with _open_table(table_factory, ms_path / "DATA_DESCRIPTION") as dd_table:
        dd_spws = [int(value) for value in dd_table.getcol("SPECTRAL_WINDOW_ID")]
    ddids = [index for index, value in enumerate(dd_spws) if value == spw_id]
    if not ddids:
        raise ValueError("SPW {} has no DATA_DESCRIPTION entry".format(spw_id))

    with _open_table(table_factory, ms_path / "SPECTRAL_WINDOW") as spw_table:
        if spw_id >= spw_table.nrows():
            raise ValueError("SPW {} is outside the Measurement Set".format(spw_id))
        nchan = len(spw_table.getcell("CHAN_FREQ", spw_id))
    if nchan < 1:
        raise ValueError("SPW {} has no channels".format(spw_id))

    total = [0] * nchan
    usable = [0] * nchan
    for ddid in ddids:
        main = table_factory()
        if not main.open(str(ms_path), nomodify=True):
            raise RuntimeError("Could not open Measurement Set: {}".format(ms_path))
        view = None
        try:
            columns = set(main.colnames())
            if "FLAG" not in columns:
                raise ValueError("Measurement Set has no FLAG column")
            if data_column is not None and data_column not in columns:
                raise ValueError("Measurement Set has no {} column".format(data_column))
            view = main.query(
                "FIELD_ID == {} && DATA_DESC_ID == {}".format(field_id, ddid)
            )
            rows = int(view.nrows())
            if rows == 0:
                continue
            try:
                import numpy as np
            except ImportError as exc:
                raise RuntimeError("NumPy is required to inspect CASA visibility cells") from exc
            chunk_rows = 128
            for start in range(0, rows, chunk_rows):
                count = min(chunk_rows, rows - start)
                flags = np.asarray(view.getcol("FLAG", startrow=start, nrow=count), dtype=bool)
                if flags.ndim == 2 and count == 1:
                    flags = flags[:, :, np.newaxis]
                if flags.ndim != 3 or flags.shape[1] != nchan:
                    raise ValueError(
                        "Unexpected FLAG shape for field {} SPW {}: {}".format(
                            field_id, spw_id, flags.shape
                        )
                    )
                if "FLAG_ROW" in columns:
                    flag_rows = np.asarray(
                        view.getcol("FLAG_ROW", startrow=start, nrow=count), dtype=bool
                    ).reshape(-1)
                    if len(flag_rows) != flags.shape[2]:
                        raise ValueError("Unexpected FLAG_ROW shape")
                    if flag_rows.any():
                        flags[:, :, flag_rows] = True
                if data_column is not None:
                    data = np.asarray(
                        view.getcol(data_column, startrow=start, nrow=count)
                    )
                    if data.ndim == 2 and count == 1:
                        data = data[:, :, np.newaxis]
                    if data.shape != flags.shape:
                        raise ValueError(
                            "{} and FLAG have different cell shapes".format(data_column)
                        )
                    finite = np.isfinite(data.real)
                    if np.iscomplexobj(data):
                        finite &= np.isfinite(data.imag)
                else:
                    finite = np.ones(flags.shape, dtype=bool)
                total_cells = flags.shape[0] * flags.shape[2]
                good_by_channel = np.count_nonzero(~flags & finite, axis=(0, 2))
                for channel in range(nchan):
                    total[channel] += int(total_cells)
                    usable[channel] += int(good_by_channel[channel])
        finally:
            if view is not None:
                view.close()
            main.close()
    if sum(total) == 0:
        raise ValueError(
            "No visibility rows for field {} SPW {}".format(field_id, spw_id)
        )
    return total, usable


DEFAULT_THRESHOLDS = {
    "min_channels": 30,
    "min_usable_fraction": 0.5,
    "min_channel_usable_fraction": 0.1,
    "min_span_fraction": 0.5,
}


def _thresholds(params):
    overrides = params.get("thresholds", {})
    if not isinstance(overrides, dict):
        raise ValueError("thresholds must be an object")
    unknown = overrides.keys() - DEFAULT_THRESHOLDS.keys()
    if unknown:
        raise ValueError("Unknown thresholds: " + ", ".join(sorted(unknown)))
    values = {**DEFAULT_THRESHOLDS, **overrides}
    result = {"min_channels": _int_id(values["min_channels"], "min_channels")}
    if result["min_channels"] < 1:
        raise ValueError("min_channels must be at least 1")
    for key in DEFAULT_THRESHOLDS:
        if key == "min_channels":
            continue
        if isinstance(values[key], bool):
            raise ValueError(f"{key} must be a fraction")
        try:
            number = float(values[key])
        except (TypeError, ValueError) as exc:
            raise ValueError("{} must be between 0 and 1".format(key)) from exc
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise ValueError("{} must be between 0 and 1".format(key))
        result[key] = number
    return result


def _plotrange(value):
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("plotrange must be [xmin, xmax, ymin, ymax]")
    result = []
    for item in value:
        if isinstance(item, bool):
            raise ValueError("plotrange values must be finite numbers")
        try:
            number = float(item)
        except (TypeError, ValueError) as exc:
            raise ValueError("plotrange values must be finite numbers") from exc
        if not math.isfinite(number):
            raise ValueError("plotrange values must be finite numbers")
        result.append(number)
    for low, high, axis in ((result[0], result[1], "x"), (result[2], result[3], "y")):
        if (low, high) != (0.0, 0.0) and low >= high:
            raise ValueError("plotrange {} minimum must be below its maximum".format(axis))
    return result


def _check_identity(expected, actual):
    if not isinstance(expected, dict):
        raise ValueError("line_free_selection.identity is required")
    identity_lists = {"fields", "spws", "field_spw"}
    for key, value in actual.items():
        earlier = expected.get(key)
        if key in identity_lists:
            # A plot batch can cover more fields or SPWs than a later operation.
            matches = isinstance(earlier, list) and all(item in earlier for item in value)
        else:
            matches = earlier == value
        if not matches:
            raise ValueError(
                "Line-free selection identity does not match this Measurement Set: " + key
            )


def _spw_metadata(identity, spw_id):
    matches = [item for item in identity.get("spws", []) if item["spw_id"] == spw_id]
    if len(matches) != 1:
        raise ValueError("SPW {} is missing or duplicated in the identity".format(spw_id))
    return matches[0]


def _plotms_worker_main(params_path, result_path):
    with Path(params_path).open("r", encoding="utf-8") as handle:
        worker_params = json.load(handle)
    call_casa_task("plotms", _task("plotms"), **worker_params["call"])
    plot_path = Path(worker_params["plot"])
    if not plot_path.is_file() or plot_path.stat().st_size < 1:
        raise RuntimeError("CASA plotms did not produce {}".format(plot_path))
    output_format = worker_params["format"]
    if output_format == "png":
        if plot_path.stat().st_size < 8:
            raise RuntimeError("CASA plotms produced an empty PNG: {}".format(plot_path))
        with plot_path.open("rb") as handle:
            if handle.read(8) != b"\x89PNG\r\n\x1a\n":
                raise RuntimeError("CASA plotms output is not a PNG: {}".format(plot_path))
    elif output_format == "txt":
        try:
            with plot_path.open("r", encoding="utf-8", errors="replace") as handle:
                if not handle.read(256).strip():
                    raise RuntimeError("CASA plotms produced an empty text export")
        except OSError as exc:
            raise RuntimeError("Could not read CASA plotms text export") from exc
    else:
        raise ValueError("Unsupported plotms export format: {}".format(output_format))
    _write_json(result_path, {"status": "ok", "plot": str(plot_path), "format": output_format})
    return 0


def _run_plotms_child(call, plot_path, out, timeout_seconds, export_format="png"):
    with record_casa_task("plotms", call):
        return _export_plotms(call, plot_path, out, timeout_seconds, export_format)


def _export_plotms(call, plot_path, out, timeout_seconds, export_format):
    """Run plotms in a disposable CASA Python process with a hard timeout."""
    stem = Path(plot_path).stem + "." + export_format
    params_path = out / ("." + stem + ".worker.json")
    result_path = out / ("." + stem + ".worker-result.json")
    log_path = out / (stem + ".plotms.log")
    _write_json(params_path, {
        "call": call, "plot": str(plot_path), "format": export_format
    })
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_plotms_worker",
        str(params_path),
        str(result_path),
    ]
    try:
        with log_path.open("w", encoding="utf-8") as log:
            completed = subprocess.run(
                command,
                cwd=str(out),
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout_seconds,
                check=False,
            )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            "CASA plotms exceeded {:.1f} seconds for {} (see {})".format(
                timeout_seconds, plot_path, log_path
            )
        ) from exc
    finally:
        params_path.unlink(missing_ok=True)
    if completed.returncode != 0:
        try:
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_text = ""
        excerpt = log_text[-3000:].strip()
        raise RuntimeError(
            "CASA plotms process failed with exit code {} for {}{}".format(
                completed.returncode,
                plot_path,
                ": " + excerpt if excerpt else "",
            )
        )
    if not result_path.is_file():
        raise RuntimeError("CASA plotms worker returned no status file; see {}".format(log_path))
    result_path.unlink()
    return log_path


def _avgtime(value):
    if value == "":
        return ""
    match = re.fullmatch(r"([0-9]+(?:[.][0-9]+)?)s?", str(value).strip())
    if not match or not math.isfinite(float(match[1])) or float(match[1]) <= 0:
        raise ValueError("avgtime must be empty or a positive number of seconds")
    return match[1]


def _usable_uv_rows(view, column, frequency_hz):
    """Yield projected lengths in klambda, once per usable cross-correlation row."""
    import numpy as np

    columns = set(view.colnames())
    for start in range(0, view.nrows(), 128):
        count = min(128, view.nrows() - start)
        uvw = view.getcol("UVW", start, count)
        flags = view.getcol("FLAG", start, count)
        good = ~flags & np.isfinite(view.getcol(column, start, count))
        # Some MSs declare WEIGHT_SPECTRUM but leave its cells undefined.
        if "WEIGHT_SPECTRUM" in columns and view.iscelldefined("WEIGHT_SPECTRUM", start):
            weights = view.getcol("WEIGHT_SPECTRUM", start, count)
        else:
            weights = view.getcol("WEIGHT", start, count)[:, None, :]
        good &= np.isfinite(weights) & (weights > 0)
        lengths = np.hypot(uvw[0], uvw[1]) * (frequency_hz / 299792458.0 / 1000.0)
        yield lengths[np.isfinite(lengths) & good.any(axis=(0, 1))]


def _uv_distribution(chunks):
    import numpy as np

    values = np.concatenate(chunks) if chunks else np.array([])
    keys = ("min", "p10", "p25", "median", "p75", "p90", "max")
    stats = np.percentile(values, [0, 10, 25, 50, 75, 90, 100]).tolist() if values.size else [None] * 7
    return {"usable_rows": int(values.size), "klambda": dict(zip(keys, stats))}


def _baseline_report(factory, ms_path, pairs, column):
    """Measure full field/SPW coverage before zoom or other plot-only cuts."""
    from contextlib import closing
    from itertools import groupby

    with _open_table(factory, ms_path / "DATA_DESCRIPTION") as dd:
        spws = dd.getcol("SPECTRAL_WINDOW_ID")
    with _open_table(factory, ms_path / "SPECTRAL_WINDOW") as table:
        frequencies = {sid: float(table.getcell("CHAN_FREQ", sid).mean())
                       for sid in sorted({sid for _, sid in pairs})}
    fields = []
    with _open_table(factory, ms_path) as main:
        for fid, group in groupby(sorted(set(pairs)), key=lambda pair: pair[0]):
            rows = []
            windows = []
            for _, sid in group:
                frequency = frequencies[sid]
                if not math.isfinite(frequency) or frequency <= 0:
                    raise ValueError(f"Invalid mean channel frequency for SPW {sid}")
                chunks = []
                for ddid, spw in enumerate(spws):
                    if spw != sid:
                        continue
                    query = (f"FIELD_ID == {fid} && DATA_DESC_ID == {ddid} "
                             "&& ANTENNA1 != ANTENNA2 && !FLAG_ROW")
                    with closing(main.query(query)) as view:
                        chunks.extend(_usable_uv_rows(view, column, frequency))
                windows.append({"spw_id": sid, "frequency_hz": frequency, **_uv_distribution(chunks)})
                rows.extend(chunks)
            fields.append({"field_id": fid, **_uv_distribution(rows), "spws": windows})
    return {"ms": str(ms_path), "data_column": column, "fields": fields,
            "scope": "All usable rows of requested field/SPW pairs before plot filters and averaging",
            "frequency_reference": "mean native CHAN_FREQ per SPW"}


def _plot_pairs(params):
    raw_pairs = params.get("field_spw")
    if raw_pairs is None:
        field_ids = params.get("field_ids")
        spw_ids = params.get("spw_ids")
        if not isinstance(field_ids, list) or not isinstance(spw_ids, list):
            raise ValueError("Specify field_spw or both field_ids and spw_ids")
        raw_pairs = [{"field_id": field_id, "spw_id": spw_id}
                     for field_id in field_ids for spw_id in spw_ids]
    return _parse_pairs(raw_pairs, "field_spw")


def _plot_spectra(params, out):
    """Create native-channel amplitude plots and a selection identity sidecar."""
    ms_path = _ms_path(params)
    out = _prepare_out(out, ms_path)
    if "jobs" in params:
        jobs = params["jobs"]
        if not isinstance(jobs, list) or not jobs:
            raise ValueError("jobs must be a non-empty array of plot overrides")
        allowed = {"field_spw", "plotrange", "uvrange", "antenna", "timerange",
                   "scan", "correlation", "avgtime", "avgscan", "export_text"}
        common = {key: value for key, value in params.items() if key != "jobs"}
        plans = []
        for index, job in enumerate(jobs):
            if not isinstance(job, dict) or job.keys() - allowed:
                raise ValueError(f"Invalid plot overrides in jobs[{index}]")
            plans.append({**common, **job})
    else:
        plans = [params]
    selections = [tuple(_plot_pairs(plan)) for plan in plans]
    pairs = sorted({pair for selection in selections for pair in selection})
    column = str(params.get("data_column", "DATA")).upper()
    if column not in _VISIBILITY_COLUMNS:
        raise ValueError(f"Unsupported data_column: {column}")
    factory = _casa_table_factory()
    identities = {key: _identity(factory, ms_path, key, column) for key in dict.fromkeys(selections)}
    report = _baseline_report(factory, ms_path, pairs, column)
    report_path = out / "baseline_distribution.json"
    _write_json(report_path, report)
    baseline = {"baseline_report": str(report_path), "baseline_distribution": report["fields"]}
    if "jobs" in params:
        results = []
        for index, plan in enumerate(plans):
            directory = out / f"job-{index:04d}"
            directory.mkdir()
            job = _plot_job(plan, directory, ms_path, column, identities[selections[index]], report_path)
            _write_json(directory / "plot_spectra.json", job)
            results.append(job)
        result = {"task": "plot-spectra", "status": "ok", "measurement_set": str(ms_path),
                  **baseline, "jobs": results, "result_file": str(out / "plot_spectra.json")}
    else:
        result = _plot_job(params, out, ms_path, column, identities[selections[0]], report_path)
        result.update(baseline)
    _write_json(out / "plot_spectra.json", result)
    return _jsonable(result)


def _plot_job(params, out, ms_path, data_column, identity, report_path):
    pairs = _plot_pairs(params)
    avgtime = _avgtime(params.get("avgtime", "100000"))
    # Keep shorter, explicitly configured bins within each scan by default.
    avgscan = params.get("avgscan", avgtime == "100000")
    if not isinstance(avgscan, bool):
        raise ValueError("avgscan must be true or false")
    try:
        timeout_seconds = float(params.get("plot_timeout_seconds", 180.0))
    except (TypeError, ValueError) as exc:
        raise ValueError("plot_timeout_seconds must be between 1 and 3600") from exc
    if not math.isfinite(timeout_seconds) or not 1 <= timeout_seconds <= 3600:
        raise ValueError("plot_timeout_seconds must be between 1 and 3600")
    plotrange = _plotrange(params.get("plotrange"))
    export_text = params.get("export_text", False)
    if not isinstance(export_text, bool):
        raise ValueError("export_text must be true or false")
    selection = {
        "scan": str(params.get("scan", "")),
        "correlation": str(params.get("correlation", "")),
        "antenna": str(params.get("antenna", "")),
        "timerange": str(params.get("timerange", "")),
        "uvrange": str(params.get("uvrange", "")),
        "avgtime": avgtime,
        "avgscan": bool(avgtime) and avgscan,
        "plotrange": plotrange,
    }
    products = []
    try:
        for field_id, spw_id in pairs:
            filename = "field-{:04d}_spw-{:04d}.png".format(field_id, spw_id)
            plot_path = out / filename
            # avgchannel is deliberately empty: x coordinates remain native channels.
            call = {
                "vis": str(ms_path),
                "xaxis": "channel",
                "yaxis": "amp",
                "ydatacolumn": _VISIBILITY_COLUMNS[data_column],
                "field": str(field_id),
                "spw": str(spw_id),
                "scan": selection["scan"],
                "correlation": selection["correlation"],
                "antenna": selection["antenna"],
                "timerange": selection["timerange"],
                "uvrange": selection["uvrange"],
                "averagedata": bool(selection["avgtime"]),
                "avgtime": selection["avgtime"],
                "avgscan": selection["avgscan"],
                "avgchannel": "",
                "plotrange": selection["plotrange"],
                "selectdata": True,
                "showgui": False,
                "clearplots": True,
                "plotfile": str(plot_path),
                "overwrite": True,
            }
            log_path = _run_plotms_child(call, plot_path, out, timeout_seconds)
            text_path = None
            text_log = None
            if export_text:
                text_path = out / (plot_path.stem + ".txt")
                text_call = dict(call)
                text_call["plotfile"] = str(text_path)
                text_call["expformat"] = "txt"
                text_call["overwrite"] = True
                text_log = _run_plotms_child(
                    text_call, text_path, out, timeout_seconds, export_format="txt"
                )
            sidecar = {
                "baseline_report": str(report_path),
                "ms": str(ms_path),
                "identity": identity,
                "field_id": field_id,
                "spw_id": spw_id,
                "visibility_column": data_column,
                "xaxis": "channel",
                "yaxis": "amp",
                "native_channel_averaging": False,
                "selection": selection,
                "export_text": export_text,
                "casa_version": _casa_version(),
                "plot": str(plot_path),
                "text_export": str(text_path) if text_path else None,
                "plotms_log": str(log_path),
                "text_export_log": str(text_log) if text_log else None,
                "plot_timeout_seconds": timeout_seconds,
            }
            sidecar_path = out / (plot_path.stem + ".json")
            _write_json(sidecar_path, sidecar)
            products.append({
                "field_id": field_id,
                "spw_id": spw_id,
                "plot": str(plot_path),
                "plotms_log": str(log_path),
                "sidecar": str(sidecar_path),
                "text_export": str(text_path) if text_path else None,
                "text_export_log": str(text_log) if text_log else None,
            })
    except Exception as exc:
        _write_json(out / "plot_spectra.error.json", {
            "task": "plot-spectra", "status": "failed", "message": str(exc),
            "identity": identity, "completed_plots": products,
        })
        raise

    result = {
        "task": "plot-spectra",
        "status": "ok",
        "measurement_set": str(ms_path),
        "identity": identity,
        "casa_version": _casa_version(),
        "parameters": {"data_column": data_column, "selection": selection},
        "plots": products,
        "result_file": str(out / "plot_spectra.json"),
    }
    return result


def _validate_linefree(params, out):
    """Verify reviewed windows on the native grid, flags, and coverage thresholds."""
    ms_path = _ms_path(params)
    out = _prepare_out(out, ms_path)
    selection = params.get("line_free_selection")
    windows = _selection_windows(selection)
    expected_pairs = _parse_pairs(params.get("expected_field_spw"), "expected_field_spw")
    window_pairs = [(item["field_id"], item["spw_id"]) for item in windows]
    if set(window_pairs) != set(expected_pairs):
        raise ValueError(
            "line_free_selection.windows must explicitly cover every expected field/SPW pair"
        )
    thresholds = _thresholds(params)
    fitorder = params.get("fitorder", 0)
    fitorder = _int_id(fitorder, "fitorder")
    data_column = str(params.get("data_column", "DATA")).upper()
    table_factory = _casa_table_factory()
    actual_identity = _identity(table_factory, ms_path, expected_pairs, data_column)
    try:
        bind_identity = params.get("bind_identity", False)
        if not isinstance(bind_identity, bool):
            raise ValueError("bind_identity must be true or false")
        selection_identity = selection.get("identity")
        mask_provenance = params.get("mask_provenance") or selection.get("provenance")
        selected_ms = selection.get("ms", selection.get("measurement_set"))
        if selected_ms is not None:
            if not isinstance(selected_ms, str) or Path(selected_ms).expanduser().resolve() != ms_path:
                raise ValueError("line_free_selection.ms does not match params.ms")
        if selection_identity is not None:
            _check_identity(selection_identity, actual_identity)
            identity_bound = False
        elif bind_identity and isinstance(mask_provenance, str) and mask_provenance.strip():
            identity_bound = True
        else:
            raise ValueError(
                "line_free_selection.identity is required unless bind_identity=true "
                "and mask_provenance documents the external mask"
            )
        compiled = {}
        summaries = []
        for window in windows:
            field_id, spw_id = window["field_id"], window["spw_id"]
            spw_meta = _spw_metadata(actual_identity, spw_id)
            nchan = spw_meta["nchan"]
            if any(high >= nchan for _, high in window["ranges"]):
                raise ValueError(
                    "Field {} SPW {} range exceeds native nchan={}".format(
                        field_id, spw_id, nchan
                    )
                )
            selected = sorted({
                channel
                for low, high in window["ranges"]
                for channel in range(low, high + 1)
            })
            if fitorder >= len(selected):
                raise ValueError(
                    "fitorder must be smaller than the selected channel count"
                )
            total, usable = _channel_counts(
                table_factory, ms_path, field_id, spw_id, data_column
            )
            total_selected = sum(total[channel] for channel in selected)
            usable_selected = sum(usable[channel] for channel in selected)
            usable_fraction = usable_selected / float(total_selected)
            channel_fractions = [
                usable[channel] / float(total[channel]) if total[channel] else 0.0
                for channel in selected
            ]
            min_channel_fraction = min(channel_fractions)
            span_fraction = (selected[-1] - selected[0] + 1) / float(nchan)
            coverage_fraction = len(selected) / float(nchan)
            summary = {
                "field_id": field_id,
                "spw_id": spw_id,
                "nchan": nchan,
                "ranges": window["ranges"],
                "selected_channel_count": len(selected),
                "zero_usable_channels": [ch for ch in selected if not usable[ch]],
                "usable_fraction": usable_fraction,
                "minimum_selected_channel_usable_fraction": min_channel_fraction,
                "span_fraction": span_fraction,
                "coverage_fraction": coverage_fraction,
                "thresholds": thresholds,
                "status": "ok",
            }
            failures = []
            if len(selected) < thresholds["min_channels"]:
                failures.append("selected_channel_count below min_channels")
            if usable_fraction < thresholds["min_usable_fraction"]:
                failures.append("usable_fraction below min_usable_fraction")
            if min_channel_fraction < thresholds["min_channel_usable_fraction"]:
                failures.append(
                    "minimum_selected_channel_usable_fraction below threshold"
                )
            if span_fraction < thresholds["min_span_fraction"]:
                failures.append("span_fraction below min_span_fraction")
            if failures:
                summary["status"] = "failed"
                summary["failures"] = failures
            summaries.append(summary)
            compiled.setdefault(str(field_id), {})[str(spw_id)] = {
                "chan": _range_text(window["ranges"]),
                "fitorder": fitorder,
            }
        failures = [
            "field {} SPW {}: {}".format(
                item["field_id"], item["spw_id"], "; ".join(item["failures"])
            )
            for item in summaries if item["status"] != "ok"
        ]
        validated_windows = []
        for window in windows:
            metadata = _spw_metadata(actual_identity, window["spw_id"])
            validated_windows.append(dict(window, nchan=metadata["nchan"]))
        result = {
            "task": "validate-linefree",
            "status": "failed" if failures else "ok",
            "measurement_set": str(ms_path),
            "identity": actual_identity,
            "line_free_selection": {
                "ms": str(ms_path),
                "identity": actual_identity,
                "validation_report": str(out / "validate_linefree.json"),
                "windows": validated_windows,
                "fitorder": fitorder,
                "fitspec": compiled,
                "identity_bound": identity_bound,
                "mask_provenance": mask_provenance,
            },
            "fitspec": compiled,
            "continuum_spw_by_field": {
                field: ",".join(
                    f"{spw}:{entry['chan']}" for spw, entry in windows_by_spw.items()
                )
                for field, windows_by_spw in compiled.items()
            },
            "per_window": summaries,
            "thresholds": thresholds,
            "parameters": {
                "data_column": data_column,
                "fitorder": fitorder,
                "bind_identity": bind_identity,
                "mask_provenance": mask_provenance,
            },
            "failures": failures,
            "casa_version": _casa_version(),
            "result_file": str(out / "validate_linefree.json"),
        }
        _write_json(out / "validate_linefree.json", result)
        if failures:
            raise ValueError(
                "Line-free validation failed; see {}".format(
                    out / "validate_linefree.json"
                )
            )
        return _jsonable(result)
    except Exception as exc:
        report = out / "validate_linefree.json"
        if not report.exists():
            _write_json(out / "validate_linefree.error.json", {
                "task": "validate-linefree", "status": "failed",
                "message": str(exc), "measurement_set": str(ms_path),
            })
        raise


def _flag_line(params, out):
    """Preview or flag reviewed native channel ranges in a private MS copy."""
    ms_path = _ms_path(params)
    out = _prepare_out(out, ms_path)
    line_ranges = params.get("line_ranges")
    if not isinstance(line_ranges, list) or not line_ranges:
        raise ValueError("line_ranges must be a non-empty list")
    windows = []
    seen = set()
    for item in line_ranges:
        if not isinstance(item, dict):
            raise ValueError("line_ranges entries must be objects")
        field_id = _int_id(item.get("field_id"), "field_id")
        spw_id = _int_id(item.get("spw_id"), "spw_id")
        pair = (field_id, spw_id)
        if pair in seen:
            raise ValueError("Duplicate line range for field/SPW {}".format(pair))
        seen.add(pair)
        raw_ranges = item.get("ranges")
        if not isinstance(raw_ranges, list) or not raw_ranges:
            raise ValueError("Each line_ranges entry needs non-empty ranges")
        ranges = []
        previous_high = -1
        for raw_range in raw_ranges:
            if not isinstance(raw_range, (list, tuple)) or len(raw_range) != 2:
                raise ValueError("Each range must be [inclusive_start, inclusive_end]")
            low = _int_id(raw_range[0], "channel range start")
            high = _int_id(raw_range[1], "channel range end")
            if high < low or low <= previous_high:
                raise ValueError("Line channel ranges must be ordered and non-overlapping")
            previous_high = high
            ranges.append([low, high])
        windows.append({"field_id": field_id, "spw_id": spw_id, "ranges": ranges})
    windows.sort(key=lambda item: (item["field_id"], item["spw_id"]))
    pairs = [(item["field_id"], item["spw_id"]) for item in windows]
    data_column = str(params.get("data_column", "DATA")).upper()
    table_factory = _casa_table_factory()
    identity = _identity(table_factory, ms_path, pairs, data_column)
    expected_identity = params.get("identity")
    if expected_identity is None:
        raise ValueError("flag-line requires identity copied from plot-spectra")
    _check_identity(expected_identity, identity)
    for window in windows:
        meta = _spw_metadata(identity, window["spw_id"])
        if any(high >= meta["nchan"] for _, high in window["ranges"]):
            raise ValueError(
                "Field {} SPW {} line range exceeds native nchan={}".format(
                    window["field_id"], window["spw_id"], meta["nchan"]
                )
            )

    dry_run = params.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be true or false")
    output_name = params.get("working_copy_name", "line-flagged-copy.ms")
    if not isinstance(output_name, str) or not output_name.strip():
        raise ValueError("working_copy_name must be a single directory name")
    if Path(output_name).name != output_name or output_name in (".", ".."):
        raise ValueError("working_copy_name must not contain a path")
    copy_path = out / output_name
    plan = {
        "task": "flag-line",
        "status": "dry_run" if dry_run else "ok",
        "measurement_set": str(ms_path),
        "identity": identity,
        "line_ranges": windows,
        "dry_run": dry_run,
        "input_mutation": "none; apply mode targets only a private output copy",
        "working_copy": None if dry_run else str(copy_path),
        "commands": [
            {
                "task": "flagdata",
                "vis": str(copy_path),
                "mode": "manual",
                "field": str(window["field_id"]),
                "spw": _as_spw_selection(window["spw_id"], window["ranges"]),
                "flagbackup": False,
                "action": "apply",
            }
            for window in windows
        ],
        "result_file": str(out / "flag_line.json"),
    }
    if dry_run:
        _write_json(out / "flag_line.json", plan)
        return _jsonable(plan)

    if copy_path.exists():
        raise FileExistsError("Private working copy already exists: {}".format(copy_path))
    for root, dirs, files in os.walk(ms_path):
        for name in dirs + files:
            source = Path(root) / name
            if source.is_symlink():
                raise ValueError(
                    "Cannot safely flag a Measurement Set containing symlink: {}".format(source)
                )
    try:
        shutil.copytree(str(ms_path), str(copy_path))
        flagdata = _task("flagdata")
        changes = []
        for window, command in zip(windows, plan["commands"]):
            before_total, before_usable = _channel_counts(
                table_factory, copy_path, window["field_id"], window["spw_id"], None
            )
            selected = [
                channel
                for low, high in window["ranges"]
                for channel in range(low, high + 1)
            ]
            before_flagged = sum(
                before_total[channel] - before_usable[channel] for channel in selected
            )
            call_casa_task(
                "flagdata", flagdata,
                vis=command["vis"], mode="manual", field=command["field"],
                spw=command["spw"], flagbackup=False, action="apply",
            )
            after_total, after_usable = _channel_counts(
                table_factory, copy_path, window["field_id"], window["spw_id"], None
            )
            after_flagged = sum(
                after_total[channel] - after_usable[channel] for channel in selected
            )
            expected_cells = sum(before_total[channel] for channel in selected)
            if after_flagged != expected_cells:
                raise RuntimeError(
                    "flagdata did not flag every selected cell for field {} SPW {}".format(
                        window["field_id"], window["spw_id"]
                    )
                )
            changes.append({
                "field_id": window["field_id"],
                "spw_id": window["spw_id"],
                "selected_cell_count": expected_cells,
                "previously_flagged_cell_count": before_flagged,
                "newly_flagged_cell_count": after_flagged - before_flagged,
                "final_flagged_fraction": 1.0,
            })
        plan["changes"] = changes
        _write_json(out / "flag_line.json", plan)
        return _jsonable(plan)
    except Exception as exc:
        _write_json(out / "flag_line.error.json", {
            "task": "flag-line", "status": "failed", "message": str(exc),
            "measurement_set": str(ms_path), "private_working_copy": str(copy_path),
            "input_mutation": "none; any partial changes are confined to the private output copy",
        })
        raise


TASKS = {
    "plot-spectra": _plot_spectra,
    "validate-linefree": _validate_linefree,
    "flag-line": _flag_line,
}

# Public entry points used by the imaging workflow runner.
plot_spectra = _plot_spectra
validate_linefree = _validate_linefree
flag_line = _flag_line


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "_plotms_worker":
        if len(argv) != 3:
            sys.stderr.write("_plotms_worker requires params and result paths\n")
            return 2
        try:
            return _plotms_worker_main(argv[1], argv[2])
        except Exception as exc:
            sys.stderr.write("CASA plotms worker failed: {}\n".format(exc))
            return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=sorted(TASKS))
    parser.add_argument("params", type=Path, help="JSON object with task parameters")
    parser.add_argument("out", type=Path, help="existing, empty directory for task artifacts")
    args = parser.parse_args(argv)
    try:
        with args.params.open("r", encoding="utf-8") as handle:
            params = json.load(handle)
        if not isinstance(params, dict):
            raise ValueError("params JSON must be an object")
        result = TASKS[args.task](params, args.out)
        json.dump(_jsonable(result), sys.stdout, indent=2, sort_keys=True, allow_nan=False)
        sys.stdout.write("\n")
        return 0
    except Exception as exc:
        json.dump({"task": args.task, "status": "failed", "message": str(exc)}, sys.stderr)
        sys.stderr.write("\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
