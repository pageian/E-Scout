"""The pipeline: study area -> NS layers -> LiDAR -> Hansen -> score -> run directory.

The study area is a Crown cluster around a point (default), a drawn polygon, or a radius around a point."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import rasterio
from pyproj import Transformer
from shapely.geometry import mapping
from shapely.ops import transform as shp_transform

from . import __version__, access as access_mod, area as area_mod, cluster as cluster_mod, config as config_mod, mapview
from .cache import Cache
from .factors import Inputs, geoms
from .geo import WGS84, WORK_CRS, Grid, lonlat_to_xy, xy_to_lonlat
from .score import bear_spots, deer_spots, score_species
from .sources import arcgis, crown, hansen, lidar

CAVEATS = [
    "Forest inventory (species, crown closure) is photo-interpreted, mostly from ~2012 imagery; stands cut or regrown since then are wrong.",
    "LiDAR DEM and canopy height are from the provincial acquisitions of 2016-2019 (the years used are in the manifest under `lidar`); canopy has changed where harvesting happened since the flight.",
    "Access comes from the NS Road Network, which can miss new harvest/resource roads. Real access may be closer than shown.",
    "Cut years are Hansen GFC satellite loss detections (30 m); partial cuts and thinning are often missed.",
    "Scoring weights are a draft. They are not field-validated.",
    "Crown Land boundaries are approximate. Confirm on the ground and check current hunting regulations.",
]

_to_wgs = Transformer.from_crs(WORK_CRS, WGS84, always_xy=True).transform


@dataclass
class RunArgs:
    access_selectors: list[str]
    lat: float | None = None            # the point (Crown cluster, radius); None with a polygon
    lon: float | None = None
    polygon: dict | None = None         # GeoJSON Polygon/MultiPolygon geometry in lon/lat
    radius_m: float | None = None       # with a point: a circle instead of a Crown cluster
    out_dir: Path = Path("runs")
    cache_dir: str | None = None
    scoring: str | None = None
    refresh: bool = False
    run_id: str | None = None
    write_map: bool = True


def _fc_wgs(items, props=lambda p: p) -> dict:
    return {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "geometry": mapping(shp_transform(_to_wgs, g)), "properties": props(p)}
            for g, p in items
        ],
    }


def _write_raster(path: Path, arr: np.ndarray, grid: Grid, nodata=None) -> None:
    arr = np.asarray(arr)
    if arr.dtype == np.float64:
        arr = arr.astype("float32")
    if arr.dtype == np.float32 and nodata is None:
        nodata = np.nan
        arr = np.where(np.isfinite(arr), arr, np.nan).astype("float32")
    with rasterio.open(
        path, "w", driver="GTiff", width=grid.width, height=grid.height, count=1, dtype=arr.dtype,
        crs=WORK_CRS, transform=grid.transform, nodata=nodata, compress="deflate", tiled=True,
        blockxsize=256, blockysize=256,
    ) as dst:
        dst.write(arr, 1)


def run(a: RunArgs, log=print) -> Path:
    t0 = time.time()
    cfg, scoring_src = config_mod.load(a.scoring)
    if a.polygon is not None and (a.lat is not None or a.lon is not None or a.radius_m is not None):
        raise ValueError("a polygon study area takes no point or radius")
    if a.polygon is None and (a.lat is None or a.lon is None):
        raise ValueError("a point or a polygon is required")
    cache = Cache(a.cache_dir, refresh=a.refresh)

    # 1. Study area
    max_ha = float(cfg["area"]["max_hectares"])
    max_ext = float(cfg["area"]["max_extent_m"])
    if a.polygon is not None:
        cl = area_mod.from_polygon(a.polygon, max_ha, max_ext)
        cx, cy = cl.geom.centroid.x, cl.geom.centroid.y
        lon0, lat0 = xy_to_lonlat(cx, cy)
        log(f"Study area: drawn polygon, {cl.hectares:.0f} ha")
    else:
        lat0, lon0 = a.lat, a.lon
        x, y = lonlat_to_xy(a.lon, a.lat)
        if a.radius_m is not None:
            cl = area_mod.from_radius(x, y, float(a.radius_m), max_ha, max_ext)
            log(f"Study area: {a.radius_m:.0f} m radius, {cl.hectares:.0f} ha")
        else:
            cc = cfg["cluster"]
            r = float(cc["search_radius_m"]) + 1000
            search = Grid(x - r, y - r, x + r, y + r, 1.0)
            log("Crown land: fetching parcels")
            crown_fc = crown.fetch(cache, search.bbox_lonlat())
            cl = cluster_mod.find(crown_fc, x, y, float(cc["search_radius_m"]), float(cc["gap_m"]), float(cc["snap_m"]))
            log(f"  cluster: {len(cl.parcels)} parcels, {cl.hectares:.0f} ha within {cc['search_radius_m']} m")
    if cl.note:
        log(f"  note: {cl.note}")

    grid = Grid.around(cl.geom.bounds, float(cfg["grid"]["resolution_m"]), float(cfg["grid"]["buffer_m"]))
    log(f"  grid: {grid.width} x {grid.height} cells at {grid.res} m")

    # 2. NS vector layers
    log("NS layers: roads, forest stands, water")
    roads = access_mod.roads_from(arcgis.fetch(cache, "roads", grid.bounds), arcgis.fetch(cache, "highways", grid.bounds))
    stands = geoms(arcgis.fetch(cache, "forest_stands", grid.bounds))
    water = [g for g, _ in geoms(arcgis.fetch(cache, "water_lines", grid.bounds))]
    water += [g for g, _ in geoms(arcgis.fetch(cache, "water_polys", grid.bounds))]
    acc, acc_report = access_mod.select(
        roads, a.access_selectors, cfg["access"]["default_exclude_classes"], float(cfg["access"]["connect_tolerance_m"])
    )
    log(f"  access: {len(acc)} road segments ({', '.join(r['selector'] for r in acc_report) or 'none'})")

    # 3. LiDAR + Hansen
    log("LiDAR DEM + CHM")
    canopy_h = float(cfg["deer"]["factors"].get("canopy", {}).get("height_m", 2))
    ld, lidar_used = lidar.load(cache, grid, canopy_h, int(cfg["lidar"]["year"]), log=log)
    log("Hansen loss year")
    loss = hansen.load(cache, grid, cfg["cuts"]["hansen_version"])

    # 4. Score
    inp = Inputs(
        grid=grid, dem=ld["dem"], chm=ld["chm"], canopy_frac=ld["canopy_frac"], loss_year=loss,
        stands=stands, water=water, access=[g for g, _ in acc], cluster=cl.geom,
        latest_loss_year=int(cfg["cuts"]["latest_loss_year"]), haul_cfg=cfg["haul"],
    )
    gap = lidar.coverage_gap(inp.dem, inp.cluster_mask)
    gap_caveat = lidar.coverage_warning(gap, lidar_used["skipped_sheets"])
    if gap_caveat:
        log(f"  WARNING: {gap_caveat}")
    log("Scoring")
    deer = score_species(inp, "deer", cfg)
    bear = score_species(inp, "bear", cfg)
    d_spots = deer_spots(inp, deer, cfg["deer"])
    b_spots = bear_spots(inp, bear, cfg["bear"])

    # 5. Write run directory
    run_id = a.run_id or f"{datetime.now():%Y%m%d-%H%M%S}_{lat0:.5f}_{lon0:.5f}"
    out = Path(a.out_dir) / run_id
    (out / "layers").mkdir(parents=True, exist_ok=True)
    (out / "rasters").mkdir(parents=True, exist_ok=True)
    log(f"Writing {out}")

    rasters = {
        "dem": ld["dem"], "chm": ld["chm"], "canopy_frac": ld["canopy_frac"], "slope_deg": inp.slope_deg,
        "loss_year": loss, "access_dist": inp.access_dist, "haul_dist": inp.haul_dist, "water_dist": inp.water_dist,
        "score_deer": deer.score, "score_bear": bear.score,
    }
    for ss in (deer, bear):
        for n, v in ss.factors.items():
            rasters[f"factor_{ss.species}_{n}"] = v
    for name, arr in rasters.items():
        _write_raster(out / "rasters" / f"{name}.tif", arr, grid, nodata=0 if name == "loss_year" else None)

    layers = {
        "crown_cluster": _fc_wgs(cl.parcels),
        "crown_cluster_outline": _fc_wgs([(cl.geom, {"hectares": round(cl.hectares, 1)})]),
        "access": _fc_wgs(acc),
        "roads": _fc_wgs(roads),
        "forest_stands": _fc_wgs(stands),
        "spots": {
            "type": "FeatureCollection",
            "features": [
                {"type": "Feature", "geometry": {"type": "Point", "coordinates": [s["lon"], s["lat"]]},
                 "properties": {k: v for k, v in s.items() if k not in ("factors", "lat", "lon")}}
                for s in d_spots + b_spots
            ],
        },
    }
    route_lines = inp.route_lines()
    if route_lines:
        layers["routes"] = _fc_wgs(route_lines)
    for name, fc in layers.items():
        (out / "layers" / f"{name}.geojson").write_text(json.dumps(fc))

    spots = {"deer": d_spots, "bear": b_spots}
    (out / "spots.json").write_text(json.dumps(spots, indent=2))

    manifest = {
        "format_version": 1,
        "crownscout_version": __version__,
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "elapsed_s": round(time.time() - t0, 1),
        "inputs": {"point": {"lat": a.lat, "lon": a.lon} if a.lat is not None else None,
                   "radius_m": a.radius_m, "access_selectors": a.access_selectors},
        "study_area": {"kind": cl.kind, "hectares": round(cl.hectares, 1), "note": cl.note,
                       "centroid": {"lat": round(lat0, 6), "lon": round(lon0, 6)},
                       "geometry": mapping(shp_transform(_to_wgs, cl.geom))},
        "cluster": {"parcels": len(cl.parcels), "hectares": round(cl.hectares, 1), "point_snapped_m": round(cl.snapped_m, 1),
                    "pgpi": sorted({p.get("pgpi") for _, p in cl.parcels if p.get("pgpi")})},
        "access": acc_report,
        "grid": {"crs": WORK_CRS, "resolution_m": grid.res, "bounds": grid.bounds, "width": grid.width, "height": grid.height,
                 "bbox_wgs84": grid.bbox_lonlat()},
        "lidar": {"requested_year": int(cfg["lidar"]["year"]) or None, **lidar_used, "study_area_gap_fraction": round(gap, 4)},
        "scoring": {"override_file": scoring_src, "config": cfg},
        "sources": cache.used,
        "cache_root": str(cache.root),
        "layers": {n: f"layers/{n}.geojson" for n in layers},
        "rasters": {n: f"rasters/{n}.tif" for n in rasters},
        "spots": "spots.json",
        "caveats": CAVEATS + ([gap_caveat] if gap_caveat else []),
    }
    if a.write_map:
        manifest["map"] = mapview.write(out, grid, layers, {"deer": deer.score, "bear": bear.score}, spots)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str))

    for sp, lst in spots.items():
        for s in lst:
            extra = f" {s['tier']}" if "tier" in s else ""
            log(f"  {s['id']}{extra}: {s['lat']},{s['lon']} score {s['score']} access {s['access_m']} m haul {s['haul_m']} m")
        if not lst:
            log(f"  no {sp} spots met the rules")
    log(f"Done in {time.time() - t0:.0f} s")
    return out
