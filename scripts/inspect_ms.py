"""Print a read-only inventory of CASA Measurement Sets as a JSON document."""

import argparse
from contextlib import contextmanager
import json
import math
from pathlib import Path
import statistics
import sys


@contextmanager
def open_table(table_factory, path):
    handle = table_factory()
    if not handle.open(str(path), nomodify=True):
        raise RuntimeError(f"Could not open {path}")
    try:
        yield handle
    finally:
        handle.close()


def spectral_windows(table_factory, path):
    with open_table(table_factory, path / "SPECTRAL_WINDOW") as table:
        windows = []
        for spw_id in range(table.nrows()):
            channels = [
                float(value) for value in table.getcell("CHAN_FREQ", spw_id)
            ]
            if not channels or not all(map(math.isfinite, channels)):
                raise ValueError(f"SPW {spw_id} has an empty or invalid frequency axis")
            increments = [
                right - left for left, right in zip(channels, channels[1:])
            ]
            windows.append({
                "id": spw_id,
                "name": str(table.getcell("NAME", spw_id)),
                "nchan": len(channels),
                "native_frequency_reference_code": int(
                    table.getcell("MEAS_FREQ_REF", spw_id)
                ),
                "min_channel_center_hz": min(channels),
                "max_channel_center_hz": max(channels),
                "median_signed_channel_spacing_hz": (
                    statistics.median(increments) if increments else None
                ),
            })
        return windows


def field_role(intents, spw_ids):
    if not spw_ids:
        return "no_rows"
    modes = [intent.upper().replace(".", "#").split("#") for intent in intents]
    if any(
        mode[0] == "OBSERVE_TARGET" and (len(mode) == 1 or mode[1] == "ON_SOURCE")
        for mode in modes
    ):
        return "target"
    if any(mode[0].startswith("CALIBRATE_") for mode in modes):
        return "calibrator"
    return "unclassified"


def inspect_ms(path, table_factory, metadata_factory):
    with open_table(table_factory, path) as table:
        columns = set(table.colnames())
        visibility_columns = sorted(
            columns & {"DATA", "CORRECTED_DATA", "FLOAT_DATA", "MODEL_DATA"}
        )
        row_count = table.nrows()
    with open_table(table_factory, path / "FIELD") as table:
        names = list(table.getcol("NAME"))
    with open_table(table_factory, path / "OBSERVATION") as table:
        telescopes = sorted({str(value) for value in table.getcol("TELESCOPE_NAME")})
    with open_table(table_factory, path / "ANTENNA") as table:
        dish_m = [float(value) for value in table.getcol("DISH_DIAMETER")]
        diameters = sorted({value for value in dish_m if math.isfinite(value) and value > 0})

    metadata = metadata_factory()
    if not metadata.open(str(path)):
        raise RuntimeError(f"Could not open metadata for {path}")
    try:
        spws_by_field = metadata.spwsforfields()
        intents = sorted(str(intent) for intent in metadata.intents())
        fields = []
        for field_id, name in enumerate(names):
            spw_ids = sorted(
                int(spw_id) for spw_id in spws_by_field.get(str(field_id), [])
            )
            field_intents = (
                sorted(str(intent) for intent in metadata.intentsforfield(field_id))
                if spw_ids else []
            )
            fields.append({
                "id": field_id,
                "name": str(name),
                "spw_ids": spw_ids,
                "intents": field_intents,
                "role": field_role(field_intents, spw_ids),
            })
    finally:
        metadata.done()

    return {
        "path": str(path),
        "row_count": row_count,
        "visibility_columns": visibility_columns,
        "telescopes": telescopes,
        "antenna_table_dish_diameters_m": diameters,
        "intents": intents,
        "fields": fields,
        "spectral_windows": spectral_windows(table_factory, path),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ms", type=Path, nargs="+", help="Measurement Set directory")
    args = parser.parse_args()
    paths = [value.expanduser().resolve() for value in args.ms]
    try:
        from casatools import msmetadata, table, version_string
    except ImportError as exc:
        parser.exit(1, f"Run with a Python environment that provides CASA 6 casatools: {exc}\n")

    inventories = []
    errors = []
    for path in paths:
        try:
            if not path.is_dir():
                raise FileNotFoundError("MS directory does not exist")
            inventories.append(inspect_ms(path, table, msmetadata))
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append({"path": str(path), "message": str(exc)})
    json.dump(
        {
            "casatools_version": version_string(),
            "measurement_sets": inventories,
            "errors": errors,
        },
        sys.stdout,
        indent=2,
        allow_nan=False,
    )
    sys.stdout.write("\n")
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
