"""Scoring config: packaged defaults deep-merged with an optional override file."""

from __future__ import annotations

import copy
import os
import tomllib
from importlib import resources
from pathlib import Path
from typing import Any

ENV_VAR = "CROWNSCOUT_SCORING"

# Required numeric parameters of each factor type (see scoring_default.toml). `species` also needs a list of codes.
FACTOR_PARAMS: dict[str, tuple[str, ...]] = {
    "softwood": (),
    "species": (),
    "canopy": ("height_m", "zero_below", "full_from", "full_to", "zero_above"),
    "cut_edge": ("min_age", "max_age", "near_m", "far_m", "inside_value"),
    "slope": ("good_deg", "bad_deg"),
    "water": ("near_m", "far_m"),
    "funnel": ("steep_deg", "rim_max_deg", "rim_dist_m", "tpi_radius_m", "draw_tpi", "point_tpi",
               "bench_max_deg", "bench_context_deg", "saddle_max_deg", "saddle_min_curvature", "pinch_dist_m", "pinch_min_ha",
               "w_saddle", "w_bench", "w_draw_head", "w_point", "w_rim", "w_pinch"),
    "cover": ("dense_softwood_min", "dense_canopy_min", "dense_radius_m", "closed_canopy_min", "closed_radius_m",
              "closed_full", "closed_scale"),
    "travel": ("bed_dense_softwood_min", "bed_dense_canopy_min", "bed_dense_radius_m", "bed_cd_min", "bed_max_slope_deg", "bed_min_access_m", "bed_spacing_m",
               "food_cut_min_age", "food_cut_max_age", "food_mast_min", "flat_slope_deg", "slope_penalty_per_deg",
               "water_cost", "max_route_m", "smooth_m", "full_at"),
}
FACTOR_TYPES = set(FACTOR_PARAMS)

# Required keys per section. Everything is a number except access.default_exclude_classes (list of
# strings) and cuts.hansen_version (string), which validate() checks by name.
SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "grid": ("resolution_m", "buffer_m"),
    "cluster": ("search_radius_m", "gap_m", "snap_m"),
    "access": ("default_exclude_classes", "connect_tolerance_m"),
    "haul": ("flat_slope_deg", "slope_penalty_per_deg"),
    "cuts": ("hansen_version", "latest_loss_year"),
    "area": ("max_hectares", "max_extent_m"),
    "lidar": ("year",),
    "deer": ("tier1_min_score", "tier1_max_access_m", "tier2_min_score", "tier2_min_access_m",
             "between_min_score", "top_n", "min_separation_m"),
    "bear": ("max_haul_m", "min_score", "top_n", "min_separation_m"),
}
MUST_BE_NON_NEGATIVE = {("lidar", "year")}
MUST_BE_POSITIVE = {("grid", "resolution_m"), ("area", "max_hectares"), ("area", "max_extent_m")}


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_default() -> dict[str, Any]:
    text = resources.files("crownscout").joinpath("scoring_default.toml").read_text()
    return tomllib.loads(text)


def load(path: str | os.PathLike | None = None) -> tuple[dict[str, Any], str | None]:
    """Return (config, override_path). `path` wins over the env var."""
    cfg = load_default()
    src = str(path) if path else os.environ.get(ENV_VAR) or None
    if src:
        with open(Path(src).expanduser(), "rb") as f:
            cfg = _deep_merge(cfg, tomllib.load(f))
    validate(cfg)
    return cfg, src


def validate(cfg: dict) -> None:
    """Raise ValueError (never KeyError/AttributeError) for a config the pipeline cannot run."""
    for sec, keys in SECTION_KEYS.items():
        t = cfg.get(sec)
        if not isinstance(t, dict):
            raise ValueError(f"[{sec}] must be a table")
        for k in keys:
            if k not in t:
                raise ValueError(f"{sec}.{k} is missing")
            v = t[k]
            if (sec, k) == ("access", "default_exclude_classes"):
                if not isinstance(v, list) or not all(isinstance(c, str) for c in v):
                    raise ValueError(f"access.default_exclude_classes must be a list of road class codes, got {v!r}")
            elif (sec, k) == ("cuts", "hansen_version"):
                if not isinstance(v, str) or not v:
                    raise ValueError(f"cuts.hansen_version must be a non-empty string, got {v!r}")
            elif not _num(v):
                raise ValueError(f"{sec}.{k} must be a number, got {v!r}")
            elif (sec, k) in MUST_BE_POSITIVE and not v > 0:
                raise ValueError(f"{sec}.{k} must be positive, got {v!r}")
            elif (sec, k) in MUST_BE_NON_NEGATIVE and (v < 0 or int(v) != v):
                raise ValueError(f"{sec}.{k} must be a whole number, 0 or more, got {v!r}")
    for sp in ("deer", "bear"):
        n = cfg[sp]["top_n"]
        if int(n) != n or n < 1:
            raise ValueError(f"{sp}.top_n must be a whole number of at least 1, got {n!r}")
        if cfg[sp]["min_separation_m"] < 0:
            raise ValueError(f"{sp}.min_separation_m must not be negative")

    deer = cfg["deer"]
    if deer.get("rank", "tier_order") not in ("tier_order", "score"):
        raise ValueError(f"deer.rank must be 'tier_order' or 'score', got {deer.get('rank')!r}")
    order = deer.get("tier_order", ["tier1", "between", "tier2"])
    if (not isinstance(order, list) or not order or not all(isinstance(t, str) for t in order)
            or len(order) != len(set(order)) or not set(order) <= {"tier1", "between", "tier2"}):
        raise ValueError(
            "deer.tier_order must be a non-empty list of tier1/between/tier2, each at most once "
            f"(a tier left out is never picked), got {order!r}")

    for sp in ("deer", "bear"):
        factors = cfg[sp].get("factors")
        if not isinstance(factors, dict) or not factors:
            raise ValueError(f"[{sp}.factors] is empty")
        for name, f in factors.items():
            where = f"{sp}.factors.{name}"
            if not isinstance(f, dict):
                raise ValueError(f"{where} must be a table")
            t = f.get("type")
            if t not in FACTOR_TYPES:
                raise ValueError(f"{where}: unknown type {t!r}")
            if "bonus" in f:
                if "weight" in f:
                    raise ValueError(f"{where}: give either weight or bonus, not both")
                if not (_num(f["bonus"]) and 0 <= f["bonus"] <= 100):
                    raise ValueError(f"{where}: bonus must be a number of points from 0 to 100, got {f['bonus']!r}")
            else:
                if not _num(f.get("weight", 0)):
                    raise ValueError(f"{where}: weight must be a number, got {f.get('weight')!r}")
                if float(f.get("weight", 0)) < 0:
                    raise ValueError(f"{where}: negative weight")
            for p in FACTOR_PARAMS[t]:
                if p not in f:
                    raise ValueError(f"{where}: a {t!r} factor needs {p!r}")
                if not _num(f[p]):
                    raise ValueError(f"{where}.{p} must be a number, got {f[p]!r}")
            if t == "funnel":
                for k, v in f.items():
                    if k.startswith("w_") and not (_num(v) and 0 <= v <= 1):
                        raise ValueError(f"{where}.{k} must be a number from 0 to 1, got {v!r}")
            if t == "cover":
                for k in ("dense_softwood_min", "dense_canopy_min", "closed_canopy_min", "closed_scale"):
                    if not 0 <= f[k] <= 1:
                        raise ValueError(f"{where}.{k} must be from 0 to 1, got {f[k]!r}")
                for k in ("dense_radius_m", "closed_radius_m", "closed_full"):
                    if not f[k] > 0:
                        raise ValueError(f"{where}.{k} must be positive, got {f[k]!r}")
            if t == "travel":
                for k in ("bed_spacing_m", "max_route_m", "full_at", "bed_dense_radius_m"):
                    if not f[k] > 0:
                        raise ValueError(f"{where}.{k} must be positive, got {f[k]!r}")
                for k in ("bed_dense_softwood_min", "bed_dense_canopy_min", "bed_cd_min", "food_mast_min"):
                    if not 0 <= f[k] <= 1:
                        raise ValueError(f"{where}.{k} must be from 0 to 1, got {f[k]!r}")
                for k in ("smooth_m", "water_cost", "slope_penalty_per_deg", "bed_min_access_m"):
                    if f[k] < 0:
                        raise ValueError(f"{where}.{k} must not be negative, got {f[k]!r}")
            if t in ("species", "travel"):
                key = "species" if t == "species" else "food_species"
                codes = f.get(key)
                if not isinstance(codes, list) or not codes or not all(isinstance(c, str) and c for c in codes):
                    raise ValueError(f"{where}: a {t!r} factor needs a non-empty list of species codes in {key!r}, got {codes!r}")
                if t == "species" and "full_at" in f and not (_num(f["full_at"]) and f["full_at"] > 0):
                    raise ValueError(f"{where}.full_at must be a positive number, got {f['full_at']!r}")
        if sum(float(f.get("weight", 0)) for f in factors.values() if "bonus" not in f) <= 0:
            raise ValueError(f"[{sp}.factors] weights sum to zero")
