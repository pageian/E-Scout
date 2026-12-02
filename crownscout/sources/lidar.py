"""Provincial LiDAR DEM / CHM tiles via the NSGI DDS DownloadFileByReference endpoint.

Tiles are 1 m GeoTIFFs on 1:10,000 map sheets (flown 2016-2019, depending on where), indexed by the
ELEV_LIDAR_ELEVATION_UT83 "10K Derived Products" layer. Each download is a zip
(~200-250 MB per sheet per product). Only the .tif is kept in the cache.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import zipfile
from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.warp import reproject
from rasterio.windows import from_bounds
from rasterio.coords import BoundingBox

from ..cache import Cache
from ..geo import WORK_CRS, Grid
from . import arcgis

DDS_URL = "https://nsgi.novascotia.ca/WSF_DDS/DDS.svc/DownloadFileByReference"
# Public key embedded in the NSGI elevation data locator (js/config/config.js).
DDS_KEY = "QMHwxM8b2cYjnVLG"
DDS_KEY_ENV = "CROWNSCOUT_DDS_KEY"   # set this to use a different key without a code change


def dds_key() -> str:
    return os.environ.get(DDS_KEY_ENV) or DDS_KEY
DATASET_IDS = {"DEM": "100", "CHM": "98", "DSM": "96", "RAW_DEM": "92", "HILL": "99"}


def _prop(props: dict, suffix: str):
    for k, v in props.items():
        if k.split(".")[-1] == suffix:
            return v
    return None


def available(cache: Cache, grid: Grid) -> dict[str, dict[str, dict[int, int]]]:
    """{product: {sheet: {year: project}}} for DEM and CHM over the grid, from the provincial index."""
    fc = arcgis.fetch(cache, "lidar_10k_products", grid.bounds)
    out: dict[str, dict[str, dict[int, int]]] = {"DEM": {}, "CHM": {}}
    proj_year: dict[int, int] = {}
    for f in fc["features"]:
        p = f["properties"]
        prod, sheet, year, proj = _prop(p, "PRODTYPE"), _prop(p, "SHEETNUMB"), _prop(p, "YEARDATE"), _prop(p, "PROJNUMB")
        if prod in out and sheet and year and proj:
            try:
                year, proj = int(year), int(proj)
            except (TypeError, ValueError):
                raise RuntimeError(f"LiDAR index has a non-numeric year or project for sheet {sheet}: {year!r}, {proj!r}") from None
            # Tiles are cached as <sheet>_<project>.tif, so a project number must identify one year. In the
            # real index projects are numbered YYYYNN (201901 = 2019); fail loudly if that ever stops being true.
            if proj_year.setdefault(proj, year) != year:
                raise RuntimeError(f"LiDAR index lists project {proj} under two years ({proj_year[proj]} and {year}); "
                                   "the cache key (sheet + project) would mix them up")
            out[prod].setdefault(sheet, {})[year] = proj
    return out


def coverage_gap(dem: np.ndarray, study_mask: np.ndarray) -> float:
    """Fraction of study-area cells with no DEM (a skipped sheet, or a gap in the acquisition)."""
    n = int(study_mask.sum())
    return float(np.isnan(dem[study_mask]).sum() / n) if n else 1.0


def check_coverage(gap: float, max_gap: float, skipped: list[dict]) -> str | None:
    """Raise if too much of the study area has no LiDAR; else return a caveat to show (None if complete)."""
    why = f" (skipped sheets: {', '.join(s['sheet'] for s in skipped)})" if skipped else ""
    if gap > max_gap:
        raise RuntimeError(f"{gap:.1%} of the study area has no LiDAR DEM, over the {max_gap:.1%} limit "
                           f"(lidar.max_gap_fraction){why}. Spot scores there would be unreliable.")
    if gap > 0:
        return f"{gap:.1%} of the study area has no LiDAR DEM{why}; slope, canopy and terrain scores are missing there."
    return None


def plan(cache: Cache, grid: Grid, year: int = 0, skipped: list | None = None) -> list[tuple[str, int, int]]:
    """Which acquisition to use for each map sheet: [(sheet, year, project)].

    LiDAR was flown in different years in different places (2016, 2018 and 2019 all exist), so the year
    cannot be a constant. Per sheet this takes the newest year that has BOTH a DEM and a CHM (the two must
    match, since canopy height is measured against that ground). `year` forces one year (0 = automatic).

    A sheet with no usable DEM + CHM pair is left out, which leaves a hole in the rasters; if `skipped` is
    given, each such sheet is appended to it as {"sheet", "reason"} so the caller can say so."""
    av = available(cache, grid)
    sheets = sorted(set(av["DEM"]) | set(av["CHM"]))
    chosen = []
    for sheet in sheets:
        dem, chm = av["DEM"].get(sheet, {}), av["CHM"].get(sheet, {})
        both = sorted(set(dem) & set(chm))
        if year:
            both = [y for y in both if y == year]
        if both:
            y = both[-1]
            if dem[y] != chm[y]:
                raise RuntimeError(f"LiDAR sheet {sheet} {y}: DEM and CHM come from different projects ({dem[y]} vs {chm[y]})")
            chosen.append((sheet, y, dem[y]))
        elif skipped is not None:
            have = sorted(set(dem) | set(chm))
            if year and set(dem) & set(chm) and year not in set(dem) & set(chm):
                reason = f"no {year} DEM + CHM (has {', '.join(map(str, sorted(set(dem) & set(chm))))})"
            elif have:
                reason = f"no year with both a DEM and a CHM (DEM {sorted(dem) or 'none'}, CHM {sorted(chm) or 'none'})"
            else:
                reason = "no LiDAR products"
            skipped.append({"sheet": sheet, "reason": reason})
    if not chosen:
        years = sorted({y for prod in av.values() for ys in prod.values() for y in ys})
        what = f"{year} " if year else ""
        raise RuntimeError(
            f"No {what}LiDAR DEM + CHM coverage for this area"
            + (f" (the index lists {', '.join(map(str, years))})" if years else " (the index lists none: outside the LiDAR footprint)"))
    return chosen


def download(cache: Cache, product: str, sheet: str, proj: int) -> Path:
    ref = f"{sheet}_{proj}"
    dest = cache.path("lidar", product.lower(), f"{ref}.tif")
    url = f"{DDS_URL}?DATASET_ID={DATASET_IDS[product]}&REF_ID={ref}"
    if cache.have_file(f"lidar_{product.lower()}", dest, url):
        return dest
    r = cache.http_get(DDS_URL, {"tkey": dds_key(), "DATASET_ID": DATASET_IDS[product], "REF_ID": ref}, stream=True, timeout=600)
    part = dest.with_suffix(".part")
    with tempfile.NamedTemporaryFile(suffix=".zip", dir=dest.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        with open(tmp_path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
        try:
            with zipfile.ZipFile(tmp_path) as z:
                member = next((n for n in z.namelist() if n.lower().endswith(".tif")), None)
                if member is None:
                    raise RuntimeError(f"LiDAR {product} download for {ref} has no .tif in it")
                with z.open(member) as src, open(part, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
        except zipfile.BadZipFile as e:
            raise RuntimeError(f"LiDAR {product} download for {ref} is not a valid zip: {e}") from e
        part.replace(dest)
    finally:
        tmp_path.unlink(missing_ok=True)
        part.unlink(missing_ok=True)
    cache.mark_file(f"lidar_{product.lower()}", dest, url)
    return dest


def _mosaic(paths: list[Path], grid: Grid, prep=None) -> np.ndarray:
    """Average-resample 1 m tiles onto the grid. `prep(arr, nodata)` may transform each
    full-resolution window (e.g. CHM -> canopy mask) before resampling."""
    out = np.full(grid.shape, np.nan, dtype="float32")
    gb = BoundingBox(*grid.bounds)
    for p in paths:
        with rasterio.open(p) as src:
            sb = src.bounds
            l, b, r, t = max(sb.left, gb.left), max(sb.bottom, gb.bottom), min(sb.right, gb.right), min(sb.top, gb.top)
            if l >= r or b >= t:
                continue
            win = from_bounds(l, b, r, t, src.transform).round_offsets().round_lengths()
            arr = src.read(1, window=win, masked=True).astype("float32").filled(np.nan)
            if src.nodata is not None:
                arr[arr <= -1e30] = np.nan
            if prep is not None:
                arr = prep(arr)
            tile = np.full(grid.shape, np.nan, dtype="float32")
            reproject(
                arr,
                tile,
                src_transform=src.window_transform(win),
                src_crs=src.crs,
                src_nodata=np.nan,
                dst_transform=grid.transform,
                dst_crs=WORK_CRS,
                dst_nodata=np.nan,
                resampling=Resampling.average,
            )
            fill = np.isnan(out) & ~np.isnan(tile)
            out[fill] = tile[fill]
    return out


def load(cache: Cache, grid: Grid, canopy_height_m: float, year: int = 0, log=print) -> tuple[dict[str, np.ndarray], dict]:
    """Return ({'dem', 'chm', 'canopy_frac'} on the grid, {"acquisitions": [{sheet, year, project}],
    "skipped_sheets": [{sheet, reason}]}). Skipped sheets leave NaN holes in the rasters; they are logged."""
    skipped: list[dict] = []
    chosen = plan(cache, grid, year, skipped)
    used = {"acquisitions": [{"sheet": s_, "year": y, "project": p_} for s_, y, p_ in chosen], "skipped_sheets": skipped}
    for sk in skipped:
        log(f"  WARNING: LiDAR sheet {sk['sheet']} skipped, so there is a hole in the DEM/CHM there: {sk['reason']}")
    log(f"  LiDAR: {len(chosen)} map sheets, years {', '.join(map(str, sorted({y for _, y, _ in chosen})))}")
    result: dict[str, np.ndarray] = {}
    for product in ("DEM", "CHM"):
        paths = []
        for i, (sheet, y, proj) in enumerate(chosen, 1):
            log(f"  LiDAR {product} sheet {sheet} {y} ({i}/{len(chosen)})")
            paths.append(download(cache, product, sheet, proj))
        if product == "DEM":
            result["dem"] = _mosaic(paths, grid)
        else:
            result["chm"] = _mosaic(paths, grid)

            def canopy(a: np.ndarray) -> np.ndarray:
                m = (a > canopy_height_m).astype("float32")
                m[np.isnan(a)] = np.nan
                return m

            result["canopy_frac"] = _mosaic(paths, grid, prep=canopy)
    return result, used
