import numpy as np
import pytest

from crownscout import config
from crownscout.factors import parse_species, ramp_down, trapezoid
from crownscout.geo import Grid, parse_latlon
from crownscout.score import deer_tiers, pick_spots
from crownscout.sources.hansen import tile_name


def test_default_config_has_spec_rules():
    cfg, _ = config.load(None)
    d, b = cfg["deer"], cfg["bear"]
    assert (d["tier1_min_score"], d["tier1_max_access_m"]) == (55, 500)
    assert (d["tier2_min_score"], d["tier2_min_access_m"]) == (70, 1500)
    assert b["max_haul_m"] == 800
    assert d["top_n"] == b["top_n"] == 5
    assert d["min_separation_m"] == b["min_separation_m"] == 350


def test_override_is_deep_merged(tmp_path, monkeypatch):
    f = tmp_path / "s.toml"
    f.write_text("[deer]\ntier1_min_score = 60\n[deer.factors.water]\nweight = 0\n")
    monkeypatch.setenv(config.ENV_VAR, str(f))
    cfg, src = config.load(None)
    assert src == str(f)
    assert cfg["deer"]["tier1_min_score"] == 60
    assert cfg["deer"]["tier2_min_score"] == 70          # untouched
    assert cfg["deer"]["factors"]["water"]["type"] == "water"
    assert cfg["deer"]["factors"]["water"]["weight"] == 0


def test_bad_factor_type_rejected(tmp_path):
    f = tmp_path / "s.toml"
    f.write_text('[bear.factors.x]\ntype = "nope"\nweight = 1\n')
    with pytest.raises(ValueError):
        config.load(f)


def test_parse_species():
    sp = parse_species("RM04RO02WB02RS02")
    assert sp == pytest.approx({"RM": 0.4, "RO": 0.2, "WB": 0.2, "RS": 0.2})
    assert parse_species("") == {}
    assert parse_species(None) == {}


def test_ramps():
    d = np.array([0, 50, 100, 150, 200], dtype="float32")
    assert ramp_down(d, 50, 150).tolist() == pytest.approx([1, 1, 0.5, 0, 0])
    v = np.array([0.0, 0.25, 0.5, 0.9, 1.0])
    assert trapezoid(v, 0.0, 0.5, 0.8, 1.0).tolist() == pytest.approx([0, 0.5, 1, 0.5, 0])


def test_deer_tiers():
    rules = dict(tier1_min_score=55, tier1_max_access_m=500, tier2_min_score=70, tier2_min_access_m=1500, between_min_score=55)
    score = np.array([60, 60, 65, 75, 69])
    dist = np.array([400, 600, 1000, 1600, 1600])
    t1, t2, between = deer_tiers(score, dist, rules)
    assert t1.tolist() == [True, False, False, False, False]
    assert between.tolist() == [False, True, True, False, False]
    assert t2.tolist() == [False, False, False, True, False]  # 69 < 70 at 1.6 km


def test_pick_spots_respects_separation():
    g = Grid(0, 0, 1000, 1000, 10)
    score = np.zeros(g.shape, dtype="float32")
    score[50, 50], score[52, 52], score[50, 90] = 100, 99, 90  # 2nd is 28 m from 1st
    picks = pick_spots(score, np.ones(g.shape, bool), g, 3, 350)
    assert picks[0] == (50, 50)
    assert (52, 52) not in picks
    for i, (r0, c0) in enumerate(picks):
        for r1, c1 in picks[i + 1:]:
            assert np.hypot(r0 - r1, c0 - c1) * g.res >= 350


def test_pick_spots_seeded_keeps_order_and_separation():
    g = Grid(0, 0, 1000, 1000, 10)
    score = np.zeros(g.shape, dtype="float32")
    score[10, 10], score[12, 12], score[80, 80] = 60, 95, 90
    near = np.zeros(g.shape, bool); near[10, 10] = True
    far = np.zeros(g.shape, bool); far[12, 12] = far[80, 80] = True
    picks = pick_spots(score, near, g, 5, 350)
    picks = pick_spots(score, far, g, 5, 350, chosen=picks)
    # tier order wins over score; (12,12) is too close to the tier-1 pick
    assert picks == [(10, 10), (80, 80)]


def test_bad_rank_rejected(tmp_path):
    f = tmp_path / "s.toml"
    f.write_text('[deer]\nrank = "random"\n')
    with pytest.raises(ValueError):
        config.load(f)


def test_parse_latlon_order():
    assert parse_latlon("44.874363,-64.212509") == (44.874363, -64.212509)
    with pytest.raises(ValueError):
        parse_latlon("-64.212509,44.874363")


def test_hansen_tile():
    assert tile_name(-64.2, 44.87) == "50N_070W"
