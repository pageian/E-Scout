"""Scoring config: packaged defaults deep-merged with an optional override file."""

from __future__ import annotations

import copy
import os
import tomllib
from importlib import resources
from pathlib import Path
from typing import Any

ENV_VAR = "CROWNSCOUT_SCORING"

FACTOR_TYPES = {"softwood", "species", "canopy", "cut_edge", "slope", "water"}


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
    deer = cfg.get("deer", {})
    if deer.get("rank", "tier_order") not in ("tier_order", "score"):
        raise ValueError(f"deer.rank must be 'tier_order' or 'score', got {deer.get('rank')!r}")
    order = deer.get("tier_order", ["tier1", "between", "tier2"])
    if not order or len(order) != len(set(order)) or not set(order) <= {"tier1", "between", "tier2"}:
        raise ValueError(
            "deer.tier_order must be a non-empty list of tier1/between/tier2, each at most once "
            f"(a tier left out is never picked), got {order!r}")
    for k in ("max_hectares", "max_extent_m"):
        v = cfg.get("area", {}).get(k)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not v > 0:
            raise ValueError(f"area.{k} must be a positive number, got {v!r}")
    for sp in ("deer", "bear"):
        factors = cfg.get(sp, {}).get("factors", {})
        if not factors:
            raise ValueError(f"[{sp}.factors] is empty")
        for name, f in factors.items():
            t = f.get("type")
            if t not in FACTOR_TYPES:
                raise ValueError(f"{sp}.factors.{name}: unknown type {t!r}")
            if float(f.get("weight", 0)) < 0:
                raise ValueError(f"{sp}.factors.{name}: negative weight")
        if sum(float(f.get("weight", 0)) for f in factors.values()) <= 0:
            raise ValueError(f"[{sp}.factors] weights sum to zero")
