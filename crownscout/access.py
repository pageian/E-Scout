"""Choose which roads count as access.

Selectors (CLI: --access-road-near LAT,LON and --only-access SEL):
    near:LAT,LON   the road nearest that point, grown along connected segments
                   of the same class and name (resource roads are mostly unnamed)
    route:N        numbered highway route, e.g. route:14
    class:XX       every road of an NSRN ROADCLASS, e.g. class:DW (dry-weather resource)

No selectors: every road except default_exclude_classes (tracks, driveways).
"""

from __future__ import annotations

from collections import deque

from shapely import Point, STRtree
from shapely.geometry import shape
from shapely.geometry.base import BaseGeometry

from .geo import lonlat_to_xy, parse_latlon

Road = tuple[BaseGeometry, dict]


def roads_from(*fcs: dict) -> list[Road]:
    out = []
    for fc in fcs:
        for f in fc["features"]:
            if f.get("geometry"):
                out.append((shape(f["geometry"]), f["properties"]))
    return out


def _grow(roads: list[Road], tree: STRtree, start: int, tol: float) -> set[int]:
    cls = roads[start][1].get("ROADCLASS")
    name = (roads[start][1].get("STREET") or "").strip()
    seen, q = {start}, deque([start])
    while q:
        i = q.popleft()
        for j in tree.query(roads[i][0], predicate="dwithin", distance=tol):
            j = int(j)
            if j in seen:
                continue
            p = roads[j][1]
            if p.get("ROADCLASS") == cls and (p.get("STREET") or "").strip() == name:
                seen.add(j)
                q.append(j)
    return seen


def select(roads: list[Road], selectors: list[str], exclude_classes: list[str], tol: float) -> tuple[list[Road], list[dict]]:
    """Return (selected roads, description of what each selector matched)."""
    if not roads:
        return [], []
    if not selectors:
        idx = {i for i, (_, p) in enumerate(roads) if p.get("ROADCLASS") not in exclude_classes}
        return [roads[i] for i in sorted(idx)], [{"selector": "default", "excluded_classes": exclude_classes, "segments": len(idx)}]

    tree = STRtree([g for g, _ in roads])
    chosen: set[int] = set()
    report = []
    for sel in selectors:
        kind, _, val = sel.partition(":")
        if kind == "near":
            lat, lon = parse_latlon(val)
            x, y = lonlat_to_xy(lon, lat)
            i = int(tree.nearest(Point(x, y)))
            got = _grow(roads, tree, i, tol)
            p = roads[i][1]
            report.append({
                "selector": sel, "segments": len(got), "road_class": p.get("ROADCLASS"),
                "street": (p.get("STREET") or "").strip(), "feature": p.get("FEAT_DESC"),
                "snap_m": round(roads[i][0].distance(Point(x, y)), 1),
            })
        elif kind == "route":
            got = {i for i, (_, p) in enumerate(roads) if str(p.get("RTE_NO")) == val.strip()}
            report.append({"selector": sel, "segments": len(got)})
        elif kind == "class":
            got = {i for i, (_, p) in enumerate(roads) if p.get("ROADCLASS") == val.strip().upper()}
            report.append({"selector": sel, "segments": len(got)})
        else:
            raise ValueError(f"unknown access selector {sel!r} (use near:LAT,LON, route:N or class:XX)")
        if not got:
            raise RuntimeError(f"access selector {sel!r} matched no roads in the area")
        chosen |= got
    return [roads[i] for i in sorted(chosen)], report
