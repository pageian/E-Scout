"""Find the block of Crown parcels around a point."""

from __future__ import annotations

from dataclasses import dataclass

from shapely import Point, unary_union
from shapely.geometry import shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import transform as shp_transform
from pyproj import Transformer

from .geo import WGS84, WORK_CRS

_proj = Transformer.from_crs(WGS84, WORK_CRS, always_xy=True).transform


@dataclass
class Cluster:
    geom: BaseGeometry  # union of cluster parcels, clipped to the search radius (WORK_CRS)
    parcels: list[tuple[BaseGeometry, dict]]  # unclipped parcel geometries + attributes
    snapped_m: float  # distance the point was moved to reach Crown land (0 if on it)
    kind: str = "crown"  # "crown" | "polygon" | "radius" (see area.py)
    note: str | None = None  # anything the user should know about how the area was derived

    @property
    def hectares(self) -> float:
        return self.geom.area / 10_000


def find(crown_fc: dict, x: float, y: float, search_radius_m: float, gap_m: float, snap_m: float) -> Cluster:
    parcels = []
    for f in crown_fc["features"]:
        g = shp_transform(_proj, shape(f["geometry"]))
        if not g.is_valid:
            g = g.buffer(0)
        if not g.is_empty:
            parcels.append((g, f["properties"]))
    if not parcels:
        raise RuntimeError("No Crown land found near the point")

    pt = Point(x, y)
    nearest = min(parcels, key=lambda p: p[0].distance(pt))
    snapped = nearest[0].distance(pt)
    if snapped > snap_m:
        raise RuntimeError(f"Point is {snapped:.0f} m from the nearest Crown parcel (limit {snap_m:.0f} m)")

    merged = unary_union([g.buffer(gap_m / 2) for g, _ in parcels])
    parts = list(getattr(merged, "geoms", [merged]))
    seed = nearest[0].representative_point()
    block = next(p for p in parts if p.contains(seed))

    members = [(g, a) for g, a in parcels if g.intersects(block)]
    circle = pt.buffer(search_radius_m)
    geom = unary_union([g for g, _ in members]).intersection(circle)
    members = [(g, a) for g, a in members if g.intersects(circle)]
    return Cluster(geom=geom, parcels=members, snapped_m=snapped)
