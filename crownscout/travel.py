"""Deer travel density: least-cost routes from bedding to food, counted per cell.

Bedding is dense softwood cover on gentle ground away from access; food is recent cuts and mast stands.
From a bedding point every `bed_spacing_m`, the cheapest walk to the nearest food is traced over a cost
surface (steep ground and open water cost more). Cells many routes share are where deer are likely to pass.
This is a model of terrain and cover, not of observed deer movement.
"""

from __future__ import annotations

import numpy as np
from scipy.ndimage import maximum_filter
from shapely.geometry import LineString
from skimage.graph import MCP_Geometric


def bedding_mask(softwood: np.ndarray, canopy_frac: np.ndarray, slope_deg: np.ndarray,
                 access_dist: np.ndarray, p: dict) -> np.ndarray:
    return ((softwood >= p["bed_softwood_min"]) & (np.nan_to_num(canopy_frac, nan=0.0) >= p["bed_canopy_min"])
            & (np.nan_to_num(slope_deg, nan=90.0) <= p["bed_max_slope_deg"]) & (access_dist >= p["bed_min_access_m"]))


def cost_surface(slope_deg: np.ndarray, water_bodies: np.ndarray, p: dict) -> np.ndarray:
    slope = np.nan_to_num(slope_deg, nan=45.0)
    cost = 1.0 + np.maximum(0.0, slope - p["flat_slope_deg"]) * p["slope_penalty_per_deg"]
    cost[water_bodies] += p["water_cost"]
    return cost


def routes(cost: np.ndarray, bed: np.ndarray, food: np.ndarray, study: np.ndarray, res: float, p: dict):
    """-> (visit counts per cell, list of paths [(row, col), ...]). Routes longer than max_route_m (in
    cost-weighted metres) are dropped: deer that far from food are not on a bedding-to-food run."""
    counts = np.zeros(cost.shape, dtype="float32")
    if not food.any() or not bed.any():
        return counts, []
    step = max(1, int(round(p["bed_spacing_m"] / res)))
    lattice = np.zeros_like(bed)
    lattice[::step, ::step] = True
    starts = np.argwhere(lattice & bed & study & ~food)
    mcp = MCP_Geometric(cost)
    cum, _ = mcp.find_costs(np.argwhere(food))
    paths = []
    for r, c in starts:
        if not np.isfinite(cum[r, c]) or cum[r, c] * res > p["max_route_m"]:
            continue
        path = mcp.traceback((int(r), int(c)))[::-1]       # traceback runs food -> bedding; routes run bedding -> food
        for rr, cc in path:
            counts[rr, cc] += 1
        paths.append(path)
    return counts, paths


def density(counts: np.ndarray, res: float, p: dict) -> np.ndarray:
    """Routes through each cell (widened by smooth_m, so a route is a band not a pixel line) over `full_at`, capped at 1."""
    size = 2 * int(round(p["smooth_m"] / res)) + 1
    return np.clip(maximum_filter(counts, size=size) / p["full_at"], 0, 1).astype("float32")


def path_lines(paths, grid) -> list[tuple[LineString, dict]]:
    out = []
    for path in paths:
        if len(path) < 2:
            continue
        pts = [grid.cell_center(r, c) for r, c in path]
        line = LineString(pts).simplify(grid.res)
        out.append((line, {"length_m": round(line.length)}))
    return out
