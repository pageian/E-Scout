"""Study areas that are not a Crown cluster: a drawn polygon, or a radius around a point.

Both return a `cluster.Cluster` (geometry in WORK_CRS) with no Crown parcels, so the rest of
the pipeline treats every study area the same way. Crown land stays the default (cluster.find).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from pyproj import Transformer
from shapely import Point
from shapely.geometry import MultiPolygon, Polygon, shape
from shapely.ops import transform as shp_transform

from .cluster import Cluster
from .geo import WGS84, WORK_CRS

_proj = Transformer.from_crs(WGS84, WORK_CRS, always_xy=True).transform

# Same box parse_latlon accepts: a coarse "is this Nova Scotia" check.
LAT_RANGE = (43.0, 47.5)
LON_RANGE = (-67.0, -59.5)


def load_polygon(path: str | Path) -> dict:
    """Read one polygon from a GeoJSON file (geometry, Feature, or a FeatureCollection with exactly
    one polygon feature). Returns the GeoJSON geometry (lon/lat)."""
    with open(Path(path).expanduser(), encoding="utf-8") as f:
        data = json.load(f)       # a JSON syntax error is a ValueError (JSONDecodeError)
    return _single_geometry(data)


def _single_geometry(data) -> dict:
    if not isinstance(data, dict):
        raise ValueError("study area file must hold a GeoJSON object (Polygon, Feature or FeatureCollection)")
    t = data.get("type")
    if t == "FeatureCollection":
        feats = data.get("features")
        if not isinstance(feats, list):
            raise ValueError("FeatureCollection has no \"features\" list")
        polys = [f for f in feats if isinstance(f, dict) and isinstance(f.get("geometry"), dict)
                 and f["geometry"].get("type") in ("Polygon", "MultiPolygon")]
        if len(polys) != 1:
            raise ValueError(f"expected exactly one polygon feature in the GeoJSON, found {len(polys)}")
        return polys[0]["geometry"]
    if t == "Feature":
        data = data.get("geometry")
        if not isinstance(data, dict):
            raise ValueError("Feature has no geometry object")
        t = data.get("type")
    if t not in ("Polygon", "MultiPolygon"):
        raise ValueError(f"study area must be a GeoJSON Polygon or MultiPolygon, got {t!r}")
    return data


def _check_in_ns(g) -> None:
    w, s, e, n = g.bounds
    if not (LON_RANGE[0] <= w and e <= LON_RANGE[1] and LAT_RANGE[0] <= s and n <= LAT_RANGE[1]):
        raise ValueError(
            f"polygon bounds lon {w:.4f}..{e:.4f}, lat {s:.4f}..{n:.4f} are not in Nova Scotia "
            "(GeoJSON coordinates are LON,LAT)")


def _shape(geometry_lonlat) -> Polygon | MultiPolygon:
    try:
        g = shape(geometry_lonlat)
    except Exception as e:  # shapely raises assorted types for malformed coordinates
        raise ValueError(f"study area geometry is malformed: {e}") from e
    if g.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError(f"study area must be a Polygon or MultiPolygon, got {g.geom_type}")
    return g


def from_polygon(geometry_lonlat: dict, max_hectares: float, max_extent_m: float = math.inf) -> Cluster:
    g = _shape(geometry_lonlat)
    if g.is_empty:
        raise ValueError("study area polygon is empty")
    _check_in_ns(g)
    g = shp_transform(_proj, g)
    note = None
    if not g.is_valid:
        before = g.area
        g = g.buffer(0)
        note = (f"polygon was self-intersecting and was repaired; area changed from "
                f"{before / 10_000:.1f} to {g.area / 10_000:.1f} ha (a bowtie keeps only part of itself)")
    if isinstance(g, MultiPolygon):
        parts = sorted(g.geoms, key=lambda p: p.area, reverse=True)
        dropped = sum(p.area for p in parts[1:]) / 10_000
        g = parts[0]
        note = "; ".join(filter(None, [note, f"MultiPolygon: kept the largest of {len(parts)} parts, dropped {dropped:.1f} ha"]))
    if not isinstance(g, Polygon) or g.is_empty:
        raise ValueError("study area polygon is degenerate (no area)")
    return _checked(Cluster(geom=g, parcels=[], snapped_m=0.0, kind="polygon", note=note), max_hectares, max_extent_m)


def from_radius(x: float, y: float, radius_m: float, max_hectares: float, max_extent_m: float = math.inf) -> Cluster:
    if not (math.isfinite(radius_m) and radius_m > 0):
        raise ValueError(f"radius must be a positive number, got {radius_m}")
    return _checked(Cluster(geom=Point(x, y).buffer(radius_m), parcels=[], snapped_m=0.0, kind="radius"), max_hectares, max_extent_m)


def _checked(cl: Cluster, max_hectares: float, max_extent_m: float) -> Cluster:
    if cl.hectares > max_hectares:
        raise ValueError(
            f"study area is {cl.hectares:.0f} ha, over the {max_hectares:.0f} ha limit (area.max_hectares in the scoring config)")
    # The grid and the number of LiDAR sheets follow the bounding box, not the area: a long thin
    # polygon can be small in hectares and still need a huge download.
    w, s, e, n = cl.geom.bounds
    extent = max(e - w, n - s)
    if extent > max_extent_m:
        raise ValueError(
            f"study area spans {extent / 1000:.1f} km, over the {max_extent_m / 1000:.1f} km limit "
            "(area.max_extent_m in the scoring config); draw a more compact shape")
    return cl
