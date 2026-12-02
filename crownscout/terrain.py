"""Terrain features from a DEM: where deer funnel through the ground.

Pure array functions (no I/O) so they are easy to test on synthetic terrain. All distances are
metres and are converted to cells with `res`. Windows are square approximations of circles, which is
plenty at 5 m cells and keeps these fast on multi-million-cell grids.

Funnel parts (each a boolean mask, combined by `funnel`):
  rim        gentle ground (slope < rim_max_deg) within rim_dist_m of steep ground (slope > steep_deg)
  draw_head  a rim that sits in a hollow (TPI < draw_tpi): the top of a draw, where deer cross
  point      a rim that sits on a nose (TPI > point_tpi)
  bench      a flat shelf (slope < bench_max_deg) in steep surroundings (mean slope >= bench_context_deg)
  saddle     a col: gentle ground (slope < saddle_max_deg) curving up one way and down the other, both by
             at least saddle_min_curvature
  pinch      dry ground within pinch_dist_m of two separate water bodies of at least pinch_min_ha
"""

from __future__ import annotations

import numpy as np
from scipy.ndimage import distance_transform_edt, gaussian_filter, label, maximum_filter, minimum_filter, uniform_filter


def _cells(metres: float, res: float) -> int:
    return max(1, int(round(metres / res)))


def fill_nan(a: np.ndarray) -> np.ndarray:
    """Replace NaN with the mean so filters do not spread NaN; callers re-mask afterwards."""
    nan = np.isnan(a)
    if not nan.any():
        return a
    out = a.copy()
    out[nan] = np.nanmean(a) if not nan.all() else 0.0
    return out


def tpi(dem: np.ndarray, res: float, radius_m: float) -> np.ndarray:
    """Topographic position index: cell elevation minus the mean elevation in a window of +-radius_m.
    Negative in hollows, positive on noses and ridges."""
    d = fill_nan(dem).astype("float32")
    size = 2 * _cells(radius_m, res) + 1
    return (d - uniform_filter(d, size=size, mode="nearest")).astype("float32")


def rim(slope_deg: np.ndarray, res: float, steep_deg: float, rim_max_deg: float, rim_dist_m: float) -> np.ndarray:
    s = np.nan_to_num(slope_deg, nan=0.0)
    steep = s > steep_deg
    if not steep.any():
        return np.zeros(s.shape, bool)
    near_steep = distance_transform_edt(~steep) * res <= rim_dist_m
    return (s < rim_max_deg) & near_steep


def bench(slope_deg: np.ndarray, res: float, bench_max_deg: float, context_deg: float, context_m: float = 75.0) -> np.ndarray:
    s = np.nan_to_num(slope_deg, nan=0.0).astype("float32")
    ctx = uniform_filter(s, size=2 * _cells(context_m, res) + 1, mode="nearest")
    return (s < bench_max_deg) & (ctx >= context_deg)


def saddle(dem: np.ndarray, slope_deg: np.ndarray, res: float, saddle_max_deg: float,
           min_curvature: float, smooth_m: float = 15.0) -> np.ndarray:
    """A col: gentle ground where the smoothed surface curves up in one direction and down in the other,
    both by at least `min_curvature` (1/m, the principal curvatures of the surface).

    Requiring real curvature in *both* directions matters. Any gentle hillside that is slightly convex
    across and slightly concave along the fall line has a negative Hessian determinant, so a bare
    "determinant < 0" test flags most gentle ground (23% of all cells on a real 2 km DEM, 54% of the
    gentle ground). With min_curvature = 2e-3 (about 1 m of relief over 30 m) it flags ~1.5%.
    Smoothing keeps LiDAR micro-relief from making every cell a saddle."""
    d = gaussian_filter(fill_nan(dem).astype("float64"), sigma=smooth_m / res, mode="nearest")
    gy, gx = np.gradient(d, res)
    gyy, gyx = np.gradient(gy, res)
    gxy, gxx = np.gradient(gx, res)
    trace = gxx + gyy
    det = gxx * gyy - ((gxy + gyx) / 2.0) ** 2
    disc = np.sqrt(np.maximum((trace / 2.0) ** 2 - det, 0.0))
    k_max, k_min = trace / 2.0 + disc, trace / 2.0 - disc
    s = np.nan_to_num(slope_deg, nan=90.0)
    return (k_max > min_curvature) & (k_min < -min_curvature) & (s < saddle_max_deg)


def pinch(water_poly_mask: np.ndarray, res: float, dist_m: float, min_ha: float) -> np.ndarray:
    """Dry cells within dist_m of two *different* water bodies, each at least min_ha.
    Uses the min and max body label inside a window: two labels differ => two bodies."""
    lab, n = label(water_poly_mask)
    if n < 2:
        return np.zeros(water_poly_mask.shape, bool)
    min_cells = min_ha * 10_000 / (res * res)
    sizes = np.bincount(lab.ravel(), minlength=n + 1)
    keep = np.flatnonzero(sizes >= min_cells)
    keep = keep[keep > 0]
    if keep.size < 2:
        return np.zeros(water_poly_mask.shape, bool)
    big = np.where(np.isin(lab, keep), lab, 0).astype("int32")
    size = 2 * _cells(dist_m, res) + 1
    hi = maximum_filter(big, size=size, mode="constant", cval=0)
    lo = minimum_filter(np.where(big == 0, np.iinfo("int32").max, big), size=size, mode="constant", cval=np.iinfo("int32").max)
    return (hi > 0) & (lo != np.iinfo("int32").max) & (hi != lo) & (big == 0)


def funnel(dem: np.ndarray, slope_deg: np.ndarray, water_poly_mask: np.ndarray, res: float, p: dict) -> np.ndarray:
    """0..1: the strongest funnel feature at each cell, each feature scaled by its own weight."""
    t = tpi(dem, res, float(p["tpi_radius_m"]))
    r = rim(slope_deg, res, float(p["steep_deg"]), float(p["rim_max_deg"]), float(p["rim_dist_m"]))
    parts = {
        "w_rim": r,
        "w_draw_head": r & (t < float(p["draw_tpi"])),
        "w_point": r & (t > float(p["point_tpi"])),
        "w_bench": bench(slope_deg, res, float(p["bench_max_deg"]), float(p["bench_context_deg"])),
        "w_saddle": saddle(dem, slope_deg, res, float(p["saddle_max_deg"]), float(p["saddle_min_curvature"])),
        "w_pinch": pinch(water_poly_mask, res, float(p["pinch_dist_m"]), float(p["pinch_min_ha"])),
    }
    out = np.zeros(dem.shape, dtype="float32")
    for key, mask in parts.items():
        np.maximum(out, np.where(mask, float(p[key]), 0.0).astype("float32"), out=out)
    out[np.isnan(dem)] = 0.0
    return out
