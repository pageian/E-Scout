"""Terrain features on synthetic DEMs: each test builds ground where the answer is obvious."""

import numpy as np
import pytest
from shapely.geometry import box

from crownscout import config, terrain
from crownscout.factors import Inputs
from crownscout.geo import Grid

RES = 5.0


def slope_of(dem):
    gy, gx = np.gradient(dem, RES)
    return np.degrees(np.arctan(np.hypot(gx, gy))).astype("float32")


def funnel_params():
    cfg, _ = config.load(None)
    f = dict(cfg["deer"]["factors"]["funnel"])
    f.pop("type"), f.pop("weight")
    return f


def centred(n=200):
    """x, y in metres from the centre of an n x n grid."""
    c = (np.arange(n) - n / 2 + 0.5) * RES
    return np.meshgrid(c, c)


def scarp():
    """Flat low ground, a 30-degree scarp over cols 100-102, flat high ground."""
    n = 200
    dem = np.zeros((n, n), dtype="float32")
    rise_per_cell = np.tan(np.radians(30)) * RES
    for k, c in enumerate(range(100, 103), 1):
        dem[:, c] = rise_per_cell * k
    dem[:, 103:] = rise_per_cell * 3
    return dem


def test_rim_is_gentle_ground_next_to_steep_ground_only():
    dem = scarp()
    s = slope_of(dem)
    r = terrain.rim(s, RES, steep_deg=12, rim_max_deg=7, rim_dist_m=30)
    assert r[100, 95] and r[100, 108]            # flat, within 30 m of the scarp, both sides
    assert not r[100, 20] and not r[100, 190]    # flat and far from it
    assert not r[100, 101]                       # the scarp itself is steep, not a rim


def test_rim_empty_when_nothing_is_steep():
    assert not terrain.rim(np.zeros((50, 50), "float32"), RES, 12, 7, 30).any()


def test_tpi_negative_in_a_hollow_positive_on_a_nose():
    x, y = centred()
    nose = 20 * np.exp(-(x**2 + y**2) / (2 * 80.0**2)).astype("float32")
    t = terrain.tpi(nose, RES, 150)
    assert t[100, 100] > 3
    hollow = -nose
    assert terrain.tpi(hollow, RES, 150)[100, 100] < -3


def _only(p, **w):
    """Funnel params with every part's weight zero except those given."""
    base = {**p, "w_rim": 0, "w_draw_head": 0, "w_point": 0, "w_bench": 0, "w_saddle": 0, "w_pinch": 0}
    return {**base, **w}


def test_each_rim_branch_is_pinned_to_its_own_weight():
    p = funnel_params()
    dem = scarp()
    s = slope_of(dem)
    none = np.zeros(dem.shape, bool)
    cell = (100, 95)                                       # flat ground ~25 m below the scarp: a rim cell

    def at(**kw):
        return float(terrain.funnel(dem, s, none, RES, _only(p, **kw))[cell])

    # plain rim
    assert at(w_rim=0.1, draw_tpi=-1e6, point_tpi=1e6) == pytest.approx(0.1)
    # a draw head needs TPI below draw_tpi: forcing the threshold high makes every rim a draw head
    assert at(w_rim=0.1, w_draw_head=0.9, draw_tpi=1e6, point_tpi=1e6) == pytest.approx(0.9)
    assert at(w_rim=0.1, w_draw_head=0.9, draw_tpi=-1e6, point_tpi=1e6) == pytest.approx(0.1)
    # a point needs TPI above point_tpi
    assert at(w_rim=0.1, w_point=0.8, draw_tpi=-1e6, point_tpi=-1e6) == pytest.approx(0.8)
    assert at(w_rim=0.1, w_point=0.8, draw_tpi=-1e6, point_tpi=1e6) == pytest.approx(0.1)
    # the strongest part wins, they do not add
    assert at(w_rim=0.3, w_draw_head=0.5, w_point=0.4, draw_tpi=1e6, point_tpi=-1e6) == pytest.approx(0.5)


def test_draw_head_is_for_hollows_and_point_for_noses_with_real_tpi():
    """The real default thresholds: on a rim in a hollow TPI is below draw_tpi, on a nose above point_tpi."""
    p = funnel_params()
    x, y = centred()
    dem = scarp()
    bump = 15 * np.exp(-((x - 100) ** 2 + y**2) / (2 * 60.0**2)).astype("float32")
    for sign, key, ok in ((-1, "draw_tpi", lambda t, th: t < th), (+1, "point_tpi", lambda t, th: t > th)):
        d = dem + sign * bump
        s = slope_of(d)
        t = terrain.tpi(d, RES, p["tpi_radius_m"])
        r = terrain.rim(s, RES, p["steep_deg"], p["rim_max_deg"], p["rim_dist_m"])
        cells = [tuple(c) for c in np.argwhere(r) if ok(t[tuple(c)], p[key])]
        assert cells                                                           # such rim cells exist on this ground
        c = cells[0]
        # and the funnel there is at least that part's weight (with only that part and the plain rim switched on)
        w_key = "w_draw_head" if key == "draw_tpi" else "w_point"
        only = _only(p, w_rim=0.1, **{w_key: 0.9})
        f = terrain.funnel(d, s, np.zeros(d.shape, bool), RES, only)
        assert f[c] == pytest.approx(0.9)
        other = _only(p, w_rim=0.1, **{("w_point" if key == "draw_tpi" else "w_draw_head"): 0.9})
        assert terrain.funnel(d, s, np.zeros(d.shape, bool), RES, other)[c] == pytest.approx(0.1)   # the other part does not fire here


def test_saddle_found_on_a_saddle_surface_not_on_a_bowl():
    x, y = centred()
    sad = (0.002 * (x**2 - y**2)).astype("float32")
    bowl = (0.002 * (x**2 + y**2)).astype("float32")
    k = funnel_params()["saddle_min_curvature"]
    assert terrain.saddle(sad, slope_of(sad), RES, 7, k)[100, 100]
    assert not terrain.saddle(bowl, slope_of(bowl), RES, 7, k)[100, 100]
    assert not terrain.saddle(np.zeros((60, 60), "float32"), np.zeros((60, 60), "float32"), RES, 7, k).any()   # flat: none


def test_gentle_convex_concave_hillside_is_not_a_saddle():
    """A tilted hillside, slightly convex across and slightly concave along the fall line, has a negative
    Hessian determinant everywhere. That is not a col, and flagging it made ~half of all gentle ground a saddle."""
    x, y = centred()
    k = funnel_params()["saddle_min_curvature"]
    hill = (0.08 * x + 0.0003 * (x**2 - y**2)).astype("float32")          # curvatures +-6e-4, under the 2e-3 floor
    s = slope_of(hill)
    gentle = s < 7
    assert gentle.sum() > 1000
    assert not terrain.saddle(hill, s, RES, 7, k).any()
    # the old determinant-only test would have flagged this ground
    gy, gx = np.gradient(hill, RES)
    gyy, _ = np.gradient(gy, RES)
    _, gxx = np.gradient(gx, RES)
    assert ((gxx * gyy) < 0)[gentle].mean() > 0.9


def test_saddle_needs_curvature_in_both_directions():
    x, y = centred()
    k = funnel_params()["saddle_min_curvature"]
    ridge_only = (0.002 * x**2).astype("float32")                       # curves one way only
    assert not terrain.saddle(ridge_only, slope_of(ridge_only), RES, 7, k).any()


def test_saddle_requires_gentle_ground():
    x, y = centred()
    sad = (0.02 * (x**2 - y**2)).astype("float32")      # very steep away from the centre
    s = slope_of(sad)
    m = terrain.saddle(sad, s, RES, 7, funnel_params()["saddle_min_curvature"])
    assert not m[100, 30] and not m[30, 100]


def test_bench_is_a_flat_shelf_in_steep_surroundings():
    n = 200
    rise = np.tan(np.radians(25)) * RES
    dem = (np.arange(n)[None, :] * rise * np.ones((n, 1))).astype("float32")      # steady 25-degree slope
    dem[:, 90:100] = dem[:, 90:91]                                                # a 50 m flat shelf
    b = terrain.bench(slope_of(dem), RES, bench_max_deg=5, context_deg=12)
    assert b[100, 95]
    assert not b[100, 30]                                                         # the slope itself


def test_pinch_between_two_big_water_bodies_only():
    m = np.zeros((200, 200), bool)
    m[90:110, 40:60] = True                  # 20 x 20 cells at 5 m = 1 ha
    m[90:110, 80:100] = True                 # a second 1 ha body, gap of 20 cells (100 m)
    p = terrain.pinch(m, RES, dist_m=75, min_ha=0.5)
    assert p[100, 70]                        # in the gap, 50 m from each
    assert not p[100, 150]                   # far from both
    assert not p[100, 50]                    # water itself is not dry ground
    one = np.zeros((200, 200), bool)
    one[90:110, 40:60] = True
    assert not terrain.pinch(one, RES, 75, 0.5).any()


def test_pinch_ignores_small_ponds():
    m = np.zeros((200, 200), bool)
    m[90:94, 40:44] = True                   # 16 cells = 0.04 ha
    m[90:94, 60:64] = True
    assert not terrain.pinch(m, RES, 75, 0.5).any()


def test_funnel_zero_on_nan_and_flat_ground():
    p = funnel_params()
    dem = np.zeros((80, 80), "float32")
    f = terrain.funnel(dem, slope_of(dem), np.zeros(dem.shape, bool), RES, p)
    assert f.max() == 0
    dem[10, 10] = np.nan
    f2 = terrain.funnel(dem, np.nan_to_num(slope_of(dem)), np.zeros(dem.shape, bool), RES, p)
    assert f2[10, 10] == 0 and not np.isnan(f2).any()


def test_funnel_weights_come_from_config():
    p = funnel_params()
    dem = scarp()
    base = terrain.funnel(dem, slope_of(dem), np.zeros(dem.shape, bool), RES, p)
    half = terrain.funnel(dem, slope_of(dem), np.zeros(dem.shape, bool), RES, {**p, "w_rim": 0.0, "w_draw_head": 0, "w_point": 0,
                                                                              "w_bench": 0, "w_saddle": 0, "w_pinch": 0})
    assert base.max() > 0 and half.max() == 0
    assert base[100, 95] > 0 and base[100, 20] == 0       # the rim below the scarp scores; far flat ground does not


def test_factor_dispatch_returns_a_unit_range_raster_and_uses_only_water_polygons():
    g = Grid(0, 0, 1000, 1000, RES)
    dem = scarp()
    z = np.zeros(g.shape, dtype="float32")
    cfg, _ = config.load(None)
    from shapely.geometry import LineString
    inp = Inputs(grid=g, dem=dem, chm=z, canopy_frac=z, loss_year=np.zeros(g.shape, "int16"), stands=[],
                 water=[box(200, 400, 300, 500), box(400, 400, 500, 500), LineString([(0, 0), (1000, 0)])],
                 access=[], cluster=box(*g.bounds), latest_loss_year=2024, haul_cfg=cfg["haul"])
    v = inp.factor(cfg["deer"]["factors"]["funnel"])
    assert v.shape == g.shape and v.dtype == np.float32 and 0 <= v.min() and v.max() <= 1
    assert inp.water_poly_mask.sum() > 0
    assert not inp.water_poly_mask[-1, :].any()          # the stream line at y=0 is not a water body
    assert inp.factor(cfg["deer"]["factors"]["funnel"]) is not None   # cached path


@pytest.mark.parametrize("bad", [1.5, -0.1, "high"])
def test_funnel_part_weights_must_be_between_0_and_1(bad):
    cfg, _ = config.load(None)
    cfg["deer"]["factors"]["funnel"]["w_saddle"] = bad
    with pytest.raises(ValueError, match="w_saddle"):
        config.validate(cfg)


def test_default_config_lists_funnel_and_validates():
    cfg, _ = config.load(None)
    assert cfg["deer"]["factors"]["funnel"]["type"] == "funnel"
    del cfg["deer"]["factors"]["funnel"]["w_rim"]
    with pytest.raises(ValueError, match="needs 'w_rim'"):
        config.validate(cfg)
