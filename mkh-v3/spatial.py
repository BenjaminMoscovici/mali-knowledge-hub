"""Access immutable published GeoJSON and verify spatial assignments."""

from collections import Counter
import gzip
import hashlib
import json
import math
import re


def load_geometry(directory, snapshot):
    from knowledge import KnowledgeError

    digest = snapshot.get("sha256", "")
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise KnowledgeError("The published boundary checksum is invalid.")
    try:
        raw = (directory / "geometries" / (digest + ".json.gz")).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("checksum mismatch")
        geometries = json.loads(gzip.decompress(raw))
        if len(geometries) != snapshot["features"]:
            raise ValueError("feature count mismatch")
        return geometries
    except (OSError, ValueError, KeyError) as error:
        raise KnowledgeError("The registered boundary geometry could not be verified.") from error


def locate_points(geometries, rows, latitude_field, longitude_field):
    from shapely import Point, STRtree
    from shapely.geometry import shape
    from knowledge import KnowledgeError

    published = list(geometries)
    tree = STRtree([shape(geometries[key]) for key in published])
    results = []
    counts = Counter({"matched": 0, "outside": 0, "ambiguous": 0, "invalid_coordinates": 0})
    for row in rows:
        if not {latitude_field, longitude_field} <= row.keys() or {"boundary_id", "spatial_match"} & row.keys():
            raise KnowledgeError("Use named longitude and latitude columns and omit reserved spatial output aliases.")
        y, x = row[latitude_field], row[longitude_field]
        key = None
        match = "invalid_coordinates"
        if (type(x) in (int, float) and type(y) in (int, float) and math.isfinite(x) and math.isfinite(y)
                and -180 <= x <= 180 and -90 <= y <= 90):
            hits = tree.query(Point(x, y), predicate="covered_by")
            if len(hits) == 1:
                match, key = "matched", published[hits[0]]
            else:
                match = "ambiguous" if len(hits) else "outside"
        counts[match] += 1
        results.append({**row, "boundary_id": key, "spatial_match": match})
    return results, dict(counts)
