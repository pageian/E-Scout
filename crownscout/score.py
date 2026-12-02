"""Species scores and spot selection."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .factors import Inputs
from .geo import Grid, xy_to_lonlat


@dataclass
class SpeciesScore:
    species: str
    score: np.ndarray                 # 0..100
    factors: dict[str, np.ndarray]    # name -> 0..1
    weights: dict[str, float]         # normal factors only
    bonuses: dict[str, float] = field(default_factory=dict)   # bonus factors: points added on top, outside the weight sum


def score_species(inp: Inputs, species: str, cfg: dict) -> SpeciesScore:
    fcfg = cfg[species]["factors"]
    weights = {n: float(f["weight"]) for n, f in fcfg.items() if "bonus" not in f}
    bonuses = {n: float(f["bonus"]) for n, f in fcfg.items() if "bonus" in f}
    total = sum(weights.values())
    factors = {n: inp.factor(f) for n, f in fcfg.items()}
    acc = np.zeros(inp.grid.shape, dtype="float32")
    for n, w in weights.items():
        acc += w * factors[n]
    score = 100.0 * acc / total
    for n, pts in bonuses.items():              # a rare feature adds points; cells without it lose nothing
        score += pts * factors[n]
    return SpeciesScore(species, np.minimum(score, 100.0).astype("float32"), factors, weights, bonuses)


def pick_spots(score: np.ndarray, eligible: np.ndarray, grid: Grid, n: int, min_sep_m: float,
               chosen: list[tuple[int, int]] | None = None) -> list[tuple[int, int]]:
    """Greedy: highest score first, skipping cells closer than min_sep_m to a chosen spot.
    `chosen` seeds already-picked spots (kept, and counted toward n)."""
    chosen = list(chosen or [])
    idx = np.flatnonzero(eligible)
    if idx.size == 0 or len(chosen) >= n:
        return chosen
    order = idx[np.argsort(-score.ravel()[idx], kind="stable")]
    rows, cols = np.unravel_index(order, score.shape)
    min_cells2 = (min_sep_m / grid.res) ** 2
    for r, c in zip(rows, cols):
        if all((r - r0) ** 2 + (c - c0) ** 2 >= min_cells2 for r0, c0 in chosen):
            chosen.append((int(r), int(c)))
            if len(chosen) == n:
                break
    return chosen


TIERS = ("tier1", "between", "tier2")


def deer_tiers(score: np.ndarray, dist: np.ndarray, rules: dict) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    t1 = (score >= rules["tier1_min_score"]) & (dist <= rules["tier1_max_access_m"])
    t2 = (score >= rules["tier2_min_score"]) & (dist >= rules["tier2_min_access_m"])
    between = (dist > rules["tier1_max_access_m"]) & (dist < rules["tier2_min_access_m"]) & (score >= rules["between_min_score"])
    return t1, t2, between


def _spot_record(inp: Inputs, ss: SpeciesScore, r: int, c: int, sid: str) -> dict:
    x, y = inp.grid.cell_center(r, c)
    lon, lat = xy_to_lonlat(x, y)
    total_w = sum(ss.weights.values())
    factors = {
        n: {"value": round(float(v[r, c]), 3),
            **({"bonus": ss.bonuses[n], "points": round(ss.bonuses[n] * float(v[r, c]), 1)} if n in ss.bonuses else
               {"weight": ss.weights[n], "points": round(100 * ss.weights[n] * float(v[r, c]) / total_w, 1)})}
        for n, v in ss.factors.items()
    }
    ly = int(inp.loss_year[r, c])

    def num(a, nd=1):
        v = float(a[r, c])
        return None if not np.isfinite(v) else round(v, nd)

    return {
        "id": sid, "species": ss.species, "lat": round(lat, 5), "lon": round(lon, 5),
        "score": round(float(ss.score[r, c]), 1),
        "access_m": num(inp.access_dist, 0), "haul_m": num(inp.haul_dist, 0),
        "slope_deg": num(inp.slope_deg), "canopy_height_m": num(inp.chm), "canopy_frac": num(inp.canopy_frac, 2),
        "elevation_m": num(inp.dem), "water_m": num(inp.water_dist, 0),
        "loss_year": ly or None,
        "factors": factors,
    }


def deer_spots(inp: Inputs, ss: SpeciesScore, rules: dict) -> list[dict]:
    t1, t2, between = deer_tiers(ss.score, inp.access_dist, rules)
    masks = {"tier1": t1, "between": between, "tier2": t2}
    n, sep = int(rules["top_n"]), float(rules["min_separation_m"])
    rank = rules.get("rank", "tier_order")
    if rank == "score":
        picks = pick_spots(ss.score, inp.cluster_mask & (t1 | t2 | between), inp.grid, n, sep)
    elif rank == "tier_order":
        picks: list[tuple[int, int]] = []
        for tier in rules.get("tier_order", list(TIERS)):
            picks = pick_spots(ss.score, inp.cluster_mask & masks[tier], inp.grid, n, sep, chosen=picks)
    else:  # validated in config.py
        raise ValueError(rank)
    out = []
    for i, (r, c) in enumerate(picks, 1):
        rec = _spot_record(inp, ss, r, c, f"D{i}")
        # the masks are disjoint (access distance bands), so exactly one matches
        rec["tier"] = next(t for t in TIERS if masks[t][r, c])
        out.append(rec)
    return out


def bear_spots(inp: Inputs, ss: SpeciesScore, rules: dict) -> list[dict]:
    eligible = inp.cluster_mask & (inp.haul_dist <= float(rules["max_haul_m"])) & (ss.score >= float(rules["min_score"]))
    picks = pick_spots(ss.score, eligible, inp.grid, int(rules["top_n"]), float(rules["min_separation_m"]))
    return [_spot_record(inp, ss, r, c, f"B{i}") for i, (r, c) in enumerate(picks, 1)]
