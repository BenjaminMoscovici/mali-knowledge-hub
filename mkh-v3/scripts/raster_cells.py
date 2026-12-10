"""Reconcile a packaged single-band raster table with the publisher GeoTIFF."""

from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import tempfile

import numpy as np

from disk_tables import open_snapshot


def compare(raw, canon, source, fields):
    if set(fields) != {"row", "column", "x", "y", "value"} or not set(fields.values()) <= set(source["columns"]):
        raise ValueError("A raster receipt must map the published raster fields")
    with tempfile.TemporaryDirectory() as tmp:
        original = Path(tmp) / "original.tif"
        original.write_bytes(raw)
        info = json.loads(subprocess.run(["gdalinfo", "-json", str(original)], check=True,
                                         capture_output=True, timeout=30).stdout)
        width, height = info["size"]
        bands = info["bands"]
        transform = info["geoTransform"]
        if (len(bands) != 1 or width * height > 12_000_000 or not isinstance(bands[0].get("noDataValue"), (float, int))
                or bands[0]["type"] not in {"Byte", "Int16", "UInt16", "Int32", "UInt32", "Float32", "Float64"}
                or bands[0].get("mask")):
            raise ValueError("Raster band layout, dimensions or mask are outside the verified contract")
        data = Path(tmp) / "band.bin"
        subprocess.run(["gdal_translate", "-q", "-of", "ENVI", "-ot", "Float64", str(original), str(data)],
                       check=True, capture_output=True, timeout=45)
        header = data.with_suffix(".hdr").read_text().lower()
        if "byte order = 0" not in header:
            raise ValueError("Unexpected decoded raster byte order")
        pixels = np.fromfile(data, dtype="<f8").reshape(height, width)
    nodata = bands[0]["noDataValue"]
    valid = pixels != nodata
    if not np.isfinite(pixels[valid]).all():
        raise ValueError("Raster has nonfinite observations")
    expected = int(valid.sum())
    observed = np.zeros((height, width), dtype=bool)
    snapshot = source["table_snapshot"]
    native = canon / "tables" / (source["id"] + ".sqlite.gz")
    uri = open_snapshot(native, snapshot["sha256"])
    names = ",".join(f'"{fields[name]}"' for name in ("row", "column", "x", "y", "value"))
    origin_x, dx, sx, origin_y, sy, dy = transform
    with closing(sqlite3.connect(uri, uri=True)) as db:
        for row, col, x, y, value in db.execute(f'SELECT {names} FROM "{source["table"]}"'):
            if not (type(row) is int and type(col) is int and 0 <= row < height and 0 <= col < width):
                raise ValueError("Native raster row or column is outside the original grid")
            if observed[row, col] or not valid[row, col] or value != pixels[row, col]:
                raise ValueError("Native raster values or mask disagree with the original")
            expected_x = origin_x + (col + .5) * dx + (row + .5) * sx
            expected_y = origin_y + (col + .5) * sy + (row + .5) * dy
            if (not math.isclose(x, expected_x, abs_tol=1e-8, rel_tol=0)
                    or not math.isclose(y, expected_y, abs_tol=1e-8, rel_tol=0)):
                raise ValueError("Native pixel centre differs from original georeferencing")
            observed[row, col] = True
    if expected != snapshot["row_count"] or not np.array_equal(observed, valid):
        raise ValueError("Native raster omits or adds cells")
    # These fields reconstruct every cell, including the implicit NoData positions.
    return {
        "width": width, "height": height, "geotransform": transform,
        "coordinate_system": info.get("coordinateSystem", {}),
        "band": bands[0], "raster_metadata": info.get("metadata", {}),
        "valid_cells": expected, "nodata_cells": width * height - expected,
        "cell_index_base": 0, "implicit_cell_value": nodata, "cell_fields": fields,
    }, native
