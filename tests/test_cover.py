"""Cover split: dense softwood within 150 m (Cd) vs closed forest within 100 m (Cg), combined as Cmix."""

import numpy as np
import pytest
from shapely.geometry import LineString, box

from crownscout import config, cover
from crownscout.factors import Inputs
from crownscout.geo import Grid


def test_neighbourhood_is_the_share_of_a_disk_that_is_set():
    m = np.zeros((41, 41), bool)
    m[:, :20] = True                                          # left half set
    v = cover.neighbourhood(m, 50.0, 10.0)                    # 5 cell radius
    assert v[20, 5] == pytest.approx(1.0, abs=1e-4) and v[20, 35] == pytest.approx(0.0, abs=1e-4)
    assert 0.4 < v[20, 20] < 0.6                              # straddling the edge: about half
    assert v.min() >= 0 and v.max() <= 1


def test_neighbourhood_does_not_read_the_grid_edge_as_bare_ground():
    m = np.ones((20, 20), bool)
    v = cover.neighbourhood(m, 50.0, 10.0)
    assert v.min() == pytest.approx(1.0, abs=1e-4)


def test_neighbourhood_radius_is_in_metres():
    m = np.zeros((41, 41), bool)
    m[20, 20] = True
    small = cover.neighbourhood(m, 10.0, 10.0)
    big = cover.neighbourhood(m, 100.0, 10.0)
    assert small[20, 20] > 5 * big[20, 20] > 0                # same single cell is a smaller share of a bigger disk
    assert big[20, 29] > 1e-4 and big[20, 31] == pytest.approx(0, abs=1e-6)              # 90 m away is inside 100 m, 110 m is not


def test_mix_prefers_dense_softwood_and_credits_plain_forest():
    cd = np.array([0.0, 0.0, 0.0, 0.9, 0.3])
    cg = np.array([0.0, 0.35, 1.0, 0.0, 1.0])
    v = cover.mix(cd, cg, 0.7, 0.6)
    assert v.tolist() == pytest.approx([0.0, 0.3, 0.6, 0.9, 0.6])   # forest alone caps at 0.6; softwood beats it; max, not sum


def make_inputs(softwood_cols, canopy):
    g = Grid(0, 0, 400, 400, 10)
    z = np.zeros(g.shape, "float32")
    stands = [(box(0, 0, 10 * softwood_cols, 400), {"SPECIES": "RS10"})] if softwood_cols else []
    return Inputs(grid=g, dem=z, chm=z, canopy_frac=np.full(g.shape, canopy, "float32"), loss_year=np.zeros(g.shape, "int16"),
                  stands=stands, water=[], access=[LineString([(0, 0), (0, 400)])], cluster=box(*g.bounds),
                  latest_loss_year=2024, haul_cfg={"flat_slope_deg": 6, "slope_penalty_per_deg": 0.25})


def cover_cfg(**over):
    cfg, _ = config.load(None)
    f = dict(cfg["deer"]["factors"]["cover"])
    f.update(over)
    return f


def test_cover_factor_through_inputs():
    inp = make_inputs(softwood_cols=20, canopy=0.8)           # softwood on the left half, closed canopy everywhere
    v = inp.factor(cover_cfg())
    assert v[20, 3] > 0.9 and v[20, 36] == pytest.approx(0.6)  # deep in softwood; deep in plain forest
    assert v.shape == inp.grid.shape


def test_open_ground_has_no_cover_and_thin_canopy_is_not_closed():
    inp = make_inputs(softwood_cols=20, canopy=0.2)
    assert inp.factor(cover_cfg()).max() == 0
    inp = make_inputs(softwood_cols=0, canopy=0.8)             # forest, no softwood stands
    assert inp.factor(cover_cfg()).tolist()[20][20] == pytest.approx(0.6)


def test_nan_canopy_counts_as_open():
    inp = make_inputs(softwood_cols=20, canopy=0.8)
    inp.canopy_frac[:] = np.nan
    assert inp.factor(cover_cfg()).max() == 0


def test_cover_config_validation():
    cfg, _ = config.load(None)
    config.validate(cfg)
    c = cfg["deer"]["factors"]["cover"]
    for key, bad in (("dense_softwood_min", 1.5), ("closed_scale", -0.1), ("dense_radius_m", 0), ("closed_full", 0)):
        old = c[key]; c[key] = bad
        with pytest.raises(ValueError, match=key):
            config.validate(cfg)
        c[key] = old
    del c["closed_radius_m"]
    with pytest.raises(ValueError, match="closed_radius_m"):
        config.validate(cfg)
