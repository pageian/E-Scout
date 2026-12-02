"""Base rasters on the analysis grid, and factor formulas driven by the scoring config."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cached_property

import numpy as np
from rasterio.features import rasterize
from scipy.ndimage import distance_transform_edt
from shapely.geometry import shape
from shapely.geometry.base import BaseGeometry
from skimage.graph import MCP_Geometric

from . import cover, terrain, travel
from .geo import Grid

SOFTWOODS = {"RS", "BS", "WS", "BF", "EH", "WP", "RP", "JP", "TL", "EC", "SP", "XS", "NS"}
_SPECIES_RE = re.compile(r"([A-Z]{2})(\d{2})")


def parse_species(s: str | None) -> dict[str, float]:
    """'RM04RO02WB02RS02' -> {'RM': 0.4, 'RO': 0.2, ...} (inventory percentages are tenths)."""
    if not s:
        return {}
    parts = _SPECIES_RE.findall(s.strip().upper())
    total = sum(int(p) for _, p in parts)
    if total <= 0:
        return {}
    return {c: int(p) / total for c, p in parts}


def ramp_down(d: np.ndarray, near: float, far: float) -> np.ndarray:
    """1 at d <= near, 0 at d >= far, linear between."""
    if far <= near:
        return (d <= near).astype("float32")
    return np.clip((far - d) / (far - near), 0, 1).astype("float32")


def trapezoid(v: np.ndarray, zero_below: float, full_from: float, full_to: float, zero_above: float) -> np.ndarray:
    up = np.clip((v - zero_below) / max(full_from - zero_below, 1e-9), 0, 1)
    down = np.clip((zero_above - v) / max(zero_above - full_to, 1e-9), 0, 1)
    return np.minimum(up, down).astype("float32")


@dataclass
class Inputs:
    grid: Grid
    dem: np.ndarray
    chm: np.ndarray
    canopy_frac: np.ndarray
    loss_year: np.ndarray
    stands: list[tuple[BaseGeometry, dict]]
    water: list[BaseGeometry]
    access: list[BaseGeometry]
    cluster: BaseGeometry
    latest_loss_year: int
    haul_cfg: dict
    _cache: dict = field(default_factory=dict, repr=False)

    def _burn(self, shapes, fill=0, dtype="float32", all_touched=False) -> np.ndarray:
        shapes = list(shapes)
        if not shapes:
            return np.full(self.grid.shape, fill, dtype=dtype)
        return rasterize(shapes, out_shape=self.grid.shape, transform=self.grid.transform,
                         fill=fill, dtype=dtype, all_touched=all_touched)

    def _dist(self, mask: np.ndarray) -> np.ndarray:
        if not mask.any():
            return np.full(self.grid.shape, np.inf, dtype="float32")
        return (distance_transform_edt(~mask) * self.grid.res).astype("float32")

    @cached_property
    def cluster_mask(self) -> np.ndarray:
        return self._burn([(self.cluster, 1)], dtype="uint8").astype(bool)

    @cached_property
    def slope_deg(self) -> np.ndarray:
        dem = self.dem.copy()
        nan = np.isnan(dem)
        if nan.all():
            raise RuntimeError("DEM has no data over this area")
        if nan.any():
            dem[nan] = np.nanmean(dem)
        gy, gx = np.gradient(dem, self.grid.res)
        s = np.degrees(np.arctan(np.hypot(gx, gy))).astype("float32")
        s[nan] = np.nan
        return s

    @cached_property
    def access_dist(self) -> np.ndarray:
        m = self._burn([(g, 1) for g in self.access], dtype="uint8", all_touched=True).astype(bool)
        return self._dist(m)

    @cached_property
    def haul_dist(self) -> np.ndarray:
        """Flat-equivalent walking distance from access (metres)."""
        m = self._burn([(g, 1) for g in self.access], dtype="uint8", all_touched=True).astype(bool)
        if not m.any():
            return np.full(self.grid.shape, np.inf, dtype="float32")
        flat = float(self.haul_cfg["flat_slope_deg"])
        pen = float(self.haul_cfg["slope_penalty_per_deg"])
        slope = np.nan_to_num(self.slope_deg, nan=45.0)
        cost = 1.0 + np.maximum(0.0, slope - flat) * pen
        mcp = MCP_Geometric(cost)
        cum, _ = mcp.find_costs(np.argwhere(m))
        return (cum * self.grid.res).astype("float32")

    @cached_property
    def water_dist(self) -> np.ndarray:
        m = self._burn([(g, 1) for g in self.water], dtype="uint8", all_touched=True).astype(bool)
        return self._dist(m)

    @cached_property
    def water_poly_mask(self) -> np.ndarray:
        """Water *bodies* (lakes, ponds, wetlands) only; streams are lines and are not bodies."""
        polys = [(g, 1) for g in self.water if g.geom_type in ("Polygon", "MultiPolygon")]
        return self._burn(polys, dtype="uint8", all_touched=True).astype(bool)

    def funnel(self, params: dict) -> np.ndarray:
        key = ("funnel", tuple(sorted(params.items(), key=lambda kv: kv[0])))
        if key not in self._cache:
            self._cache[key] = terrain.funnel(self.dem, self.slope_deg, self.water_poly_mask, self.grid.res, params)
        return self._cache[key]

    def dense_softwood_cover(self, softwood_min: float, canopy_min: float, radius_m: float) -> np.ndarray:
        """Cd: share of ground within radius_m that is dense softwood (a softwood stand under a closed canopy)."""
        key = ("cd", softwood_min, canopy_min, radius_m)
        if key not in self._cache:
            dense = (self.softwood_frac >= softwood_min) & (np.nan_to_num(self.canopy_frac, nan=0.0) >= canopy_min)
            self._cache[key] = cover.neighbourhood(dense, radius_m, self.grid.res)
        return self._cache[key]

    def closed_forest_cover(self, canopy_min: float, radius_m: float) -> np.ndarray:
        """Cg: share of ground within radius_m that is closed forest (any species)."""
        key = ("cg", canopy_min, radius_m)
        if key not in self._cache:
            closed = np.nan_to_num(self.canopy_frac, nan=0.0) >= canopy_min
            self._cache[key] = cover.neighbourhood(closed, radius_m, self.grid.res)
        return self._cache[key]

    def travel(self, params: dict) -> tuple[np.ndarray, list]:
        """(density 0..1, route paths) for bedding-to-food travel (see travel.py)."""
        key = ("travel", repr(sorted(params.items(), key=lambda kv: kv[0])))
        if key not in self._cache:
            p = params
            cd = self.dense_softwood_cover(p["bed_dense_softwood_min"], p["bed_dense_canopy_min"], p["bed_dense_radius_m"])
            bed = travel.bedding_mask(cd, self.slope_deg, self.access_dist, p)
            food = (self.cut_mask(int(p["food_cut_min_age"]), int(p["food_cut_max_age"]))
                    | (self.species_frac(p["food_species"]) >= p["food_mast_min"]))
            cost = travel.cost_surface(self.slope_deg, self.water_poly_mask, p)
            counts, paths = travel.routes(cost, bed, food, self.cluster_mask, self.grid.res, p)
            self._cache[key] = (travel.density(counts, self.grid.res, p), paths)
        return self._cache[key]

    def route_lines(self) -> list:
        """Routes from the first travel factor computed, as (line, properties) in the working CRS."""
        for k, (_, paths) in ((k, v) for k, v in self._cache.items() if k[0] == "travel"):
            return travel.path_lines(paths, self.grid)
        return []

    @cached_property
    def stand_species(self) -> list[dict[str, float]]:
        return [parse_species(p.get("SPECIES")) for _, p in self.stands]

    @cached_property
    def softwood_frac(self) -> np.ndarray:
        vals = [(g, sum(v for c, v in sp.items() if c in SOFTWOODS))
                for (g, _), sp in zip(self.stands, self.stand_species)]
        return self._burn([(g, v) for g, v in vals if v > 0])

    def species_frac(self, codes: list[str]) -> np.ndarray:
        key = ("species", tuple(sorted(codes)))
        if key not in self._cache:
            codes_u = {c.upper() for c in codes}
            vals = [(g, sum(v for c, v in sp.items() if c in codes_u))
                    for (g, _), sp in zip(self.stands, self.stand_species)]
            self._cache[key] = self._burn([(g, v) for g, v in vals if v > 0])
        return self._cache[key]

    def cut_mask(self, min_age: int, max_age: int) -> np.ndarray:
        age = self.latest_loss_year - self.loss_year
        return (self.loss_year > 0) & (age >= min_age) & (age <= max_age)

    def cut_dist(self, min_age: int, max_age: int) -> np.ndarray:
        key = ("cutdist", min_age, max_age)
        if key not in self._cache:
            self._cache[key] = self._dist(self.cut_mask(min_age, max_age))
        return self._cache[key]

    # -- factor dispatch ---------------------------------------------------------
    def factor(self, f: dict) -> np.ndarray:
        t = f["type"]
        if t == "softwood":
            v = self.softwood_frac
        elif t == "species":
            v = np.clip(self.species_frac(f["species"]) / max(float(f.get("full_at", 1.0)), 1e-9), 0, 1)
        elif t == "canopy":
            v = trapezoid(np.nan_to_num(self.canopy_frac, nan=0.0), f["zero_below"], f["full_from"], f["full_to"], f["zero_above"])
        elif t == "cut_edge":
            d = self.cut_dist(int(f["min_age"]), int(f["max_age"]))
            v = ramp_down(d, float(f["near_m"]), float(f["far_m"]))
            v[self.cut_mask(int(f["min_age"]), int(f["max_age"]))] = float(f["inside_value"])
        elif t == "slope":
            v = ramp_down(np.nan_to_num(self.slope_deg, nan=90.0), float(f["good_deg"]), float(f["bad_deg"]))
        elif t == "water":
            v = ramp_down(self.water_dist, float(f["near_m"]), float(f["far_m"]))
        elif t == "funnel":
            v = self.funnel({k: val for k, val in f.items() if k not in ("type", "weight", "bonus")})
        elif t == "cover":
            cd = self.dense_softwood_cover(float(f["dense_softwood_min"]), float(f["dense_canopy_min"]), float(f["dense_radius_m"]))
            cg = self.closed_forest_cover(float(f["closed_canopy_min"]), float(f["closed_radius_m"]))
            v = cover.mix(cd, cg, float(f["closed_full"]), float(f["closed_scale"]))
        elif t == "travel":
            v = self.travel({k: val for k, val in f.items() if k not in ("type", "weight", "bonus")})[0]
        else:  # validated in config.py
            raise ValueError(t)
        return np.asarray(v, dtype="float32")


def geoms(fc: dict) -> list[tuple[BaseGeometry, dict]]:
    out = []
    for f in fc["features"]:
        if f.get("geometry"):
            g = shape(f["geometry"])
            if not g.is_empty:
                out.append((g, f.get("properties") or {}))
    return out
