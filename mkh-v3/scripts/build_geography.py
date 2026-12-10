"""Validate published WGS84 polygon releases and package their unchanged geometry."""

import gzip
import json

from scripts.build_edition import checksum, write_asset


def build_boundary_snapshot(features, *, key, canon):
    from pyproj import Geod
    from shapely import orient_polygons
    from shapely.geometry import shape

    geometries, areas = {}, {}
    geodesic = Geod(ellps="WGS84")
    for feature in features:
        identifier = feature["properties"][key]
        if not isinstance(identifier, str) or not identifier or identifier in geometries:
            raise ValueError("Every published polygon needs a unique nonempty text identifier")
        geom = feature["geometry"]
        polygon = shape(geom)
        if polygon.geom_type not in {"Polygon", "MultiPolygon"} or polygon.is_empty or not polygon.is_valid:
            raise ValueError(f"Unverified polygon topology for {identifier}")
        west, south, east, north = polygon.bounds
        if not -180 <= west <= east <= 180 or not -90 <= south <= north <= 90:
            raise ValueError(f"Out-of-range WGS84 polygon for {identifier}")
        signed_area, _ = geodesic.geometry_area_perimeter(orient_polygons(polygon))
        if signed_area <= 0:
            raise ValueError(f"No usable area from the exact published polygon for {identifier}")
        geometries[identifier] = geom
        areas[identifier] = signed_area / 1_000_000
    if not geometries:
        raise ValueError("An analytical polygon release must contain verified geometry")
    payload = json.dumps(geometries, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    packed = gzip.compress(payload, mtime=0)
    digest = checksum(packed)
    write_asset(canon / "geometries" / (digest + ".json.gz"), packed)
    return {"sha256": digest, "features": len(geometries), "crs": "EPSG:4326", "role": "analytical",
            "area_method": "WGS84 ellipsoidal polygon area in square kilometres, subtracting holes"}, areas
