"""Forest loss year from Hansen Global Forest Change (v1.12, 2001-2024).

Read as a window over HTTP (GDAL /vsicurl/) from the 10x10 degree tile; only
the window is cached. Band values: 0 = no loss, N = loss in 2000+N.
"""

from __future__ import annotations

import math

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.warp import reproject
from rasterio.windows import from_bounds

from ..cache import Cache
from ..geo import WORK_CRS, Grid

BASE = "https://storage.googleapis.com/earthenginepartners-hansen"


def tile_name(lon: float, lat: float) -> str:
    top = math.ceil(lat / 10) * 10
    left = math.floor(lon / 10) * 10
    ns = f"{abs(top):02d}{'N' if top >= 0 else 'S'}"
    ew = f"{abs(left):03d}{'E' if left >= 0 else 'W'}"
    return f"{ns}_{ew}"


def tile_url(version: str, tile: str) -> str:
    # version like "GFC-2024-v1.12"
    return f"{BASE}/{version}/Hansen_{version}_lossyear_{tile}.tif"


def load(cache: Cache, grid: Grid, version: str) -> np.ndarray:
    """Loss year (calendar year, 0 = none) on the grid."""
    w, s, e, n = grid.bbox_lonlat()
    pad = 0.002
    w, s, e, n = w - pad, s - pad, e + pad, n + pad
    tile = tile_name((w + e) / 2, (s + n) / 2)
    if tile != tile_name(w, s) or tile != tile_name(e, n):
        raise RuntimeError("Area spans two Hansen tiles; not supported yet")
    url = tile_url(version, tile)
    key = Cache.key(round(w, 6), round(s, 6), round(e, 6), round(n, 6))
    dest = cache.path("hansen", version, tile, f"{key}.tif")
    if not cache.have_file("hansen_lossyear", dest, url):
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MAX_RETRY="4", GDAL_HTTP_RETRY_DELAY="2"):
            with rasterio.open(f"/vsicurl/{url}") as src:
                win = from_bounds(w, s, e, n, src.transform).round_offsets().round_lengths()
                arr = src.read(1, window=win)
                profile = dict(
                    driver="GTiff", width=arr.shape[1], height=arr.shape[0], count=1, dtype=arr.dtype,
                    crs=src.crs, transform=src.window_transform(win), compress="deflate",
                )
        tmp = dest.with_suffix(".part")
        with rasterio.open(tmp, "w", **profile) as dst:
            dst.write(arr, 1)
        tmp.replace(dest)
        cache.mark_file("hansen_lossyear", dest, url)

    out = np.zeros(grid.shape, dtype="uint8")
    with rasterio.open(dest) as src:
        reproject(
            src.read(1), out, src_transform=src.transform, src_crs=src.crs,
            dst_transform=grid.transform, dst_crs=WORK_CRS, resampling=Resampling.nearest,
        )
    years = out.astype("int16")
    years[years > 0] += 2000
    return years
