"""Travel density: routes from bedding to food over a cost surface."""

import numpy as np
import pytest

from crownscout import config, travel
from crownscout.geo import Grid


def params(**over):
    cfg, _ = config.load(None)
    f = dict(cfg["deer"]["factors"]["travel"])
    f.pop("type"), f.pop("bonus")
    f.update(over)
    return f


def setup(n=40):
    z = np.zeros((n, n), bool)
    bed, food = z.copy(), z.copy()
    bed[:, :4] = True
    food[:, -4:] = True
    return np.ones((n, n)), bed, food, np.ones((n, n), bool)


def test_routes_run_from_bedding_to_food_and_are_counted():
    cost, bed, food, study = setup()
    p = params(bed_spacing_m=50, max_route_m=10000)
    counts, paths = travel.routes(cost, bed, food, study, 10.0, p)
    assert len(paths) == 8                                   # lattice every 5 cells: column 0, rows 0, 5, ... 35
    for path in paths:
        assert path[0][1] == 0 and food[path[-1]]            # starts at the bedding point, ends in food
    assert counts.sum() == sum(len(path) for path in paths)  # each cell on a route counted once per route
    assert (counts[::5, 10:30] >= 1).all() and counts[1, 10:30].sum() == 0   # the routed rows are crossed, others untouched


def test_no_food_or_no_bedding_gives_nothing():
    cost, bed, food, study = setup()
    for b, f in ((bed, np.zeros_like(food)), (np.zeros_like(bed), food)):
        counts, paths = travel.routes(cost, b, f, study, 10.0, params())
        assert paths == [] and counts.sum() == 0


def test_bedding_outside_study_area_and_in_food_is_skipped():
    cost, bed, food, study = setup()
    study[:] = False
    assert travel.routes(cost, bed, food, study, 10.0, params())[1] == []
    cost, bed, food, study = setup()
    food[:, :4] = True                                       # bedding that is itself food has nowhere to go
    assert travel.routes(cost, bed, food, study, 10.0, params(bed_spacing_m=10))[1] == []


def test_long_routes_are_dropped():
    cost, bed, food, study = setup()
    near = travel.routes(cost, bed, food, study, 10.0, params(max_route_m=10000))[1]
    far = travel.routes(cost, bed, food, study, 10.0, params(max_route_m=100))[1]
    assert near and far == []


def test_routes_go_round_water_and_steep_ground():
    cost, bed, food, study = setup()
    water = np.zeros(cost.shape, bool)
    water[:, 18:22] = True
    water[17:23, 18:22] = False                              # a 6 cell gap in a lake that spans the area
    slope = np.zeros(cost.shape)
    c = travel.cost_surface(slope, water, params())
    assert c[0, 20] > c[0, 5] + 10
    bed2 = np.zeros_like(bed); bed2[0, 0] = True             # bedding in a corner
    p = params(bed_spacing_m=10, max_route_m=100000)
    _, paths = travel.routes(c, bed2, food, study, 10.0, p)
    assert len(paths) == 1
    crossing_rows = {r for r, col in paths[0] if 18 <= col < 22}
    assert crossing_rows and crossing_rows <= set(range(17, 23))      # it crossed the lake through the gap
    steep = np.full(cost.shape, 40.0)
    assert travel.cost_surface(steep, water & False, params()).min() > 1


def test_density_scales_to_full_at_and_widens_routes():
    counts = np.zeros((9, 9), "float32")
    counts[4, 4] = 5
    d = travel.density(counts, 10.0, params(full_at=5, smooth_m=10))
    assert d[4, 4] == 1 and d[3, 3] == 1 and d[0, 0] == 0 and d.max() <= 1
    counts[4, 4] = 1
    assert travel.density(counts, 10.0, params(full_at=5, smooth_m=0))[4, 4] == pytest.approx(0.2)


def test_bedding_mask_uses_every_condition():
    cd = np.array([[0.9, 0.9, 0.9, 0.2]])
    sl = np.array([[5, 5, 30, 5]]); ad = np.array([[500, 10, 500, 500]])
    m = travel.bedding_mask(cd, sl, ad, params())
    assert m.tolist() == [[True, False, False, False]]       # fine; too close to access; too steep; not enough dense softwood


def test_path_lines_are_simplified_with_length():
    g = Grid(0, 0, 100, 100, 10)
    lines = travel.path_lines([[(0, 0), (0, 1), (0, 2), (0, 3)], [(1, 1)]], g)
    assert len(lines) == 1 and lines[0][0].geom_type == "LineString" and lines[0][1]["length_m"] == 30


def test_travel_config_validation():
    cfg, _ = config.load(None)
    config.validate(cfg)
    t = cfg["deer"]["factors"]["travel"]
    for key, bad in (("bed_spacing_m", 0), ("full_at", -1), ("bed_cd_min", 1.5), ("bed_dense_radius_m", 0), ("water_cost", -1), ("food_species", [])):
        old = t[key]; t[key] = bad
        with pytest.raises(ValueError, match=key):
            config.validate(cfg)
        t[key] = old
    del t["max_route_m"]
    with pytest.raises(ValueError, match="max_route_m"):
        config.validate(cfg)


def test_inputs_travel_factor_and_route_lines():
    from shapely.geometry import LineString, box
    from crownscout.factors import Inputs
    g = Grid(0, 0, 400, 400, 10)                              # 40 x 40 cells
    z = np.zeros(g.shape, "float32")
    sw_stand = box(0, 0, 100, 400)                            # softwood bedding strip on the left
    mast_stand = box(300, 0, 400, 400)                        # oak stand on the right
    inp = Inputs(grid=g, dem=z, chm=z, canopy_frac=np.full(g.shape, 0.8, "float32"),
                 loss_year=np.zeros(g.shape, "int16"),
                 stands=[(sw_stand, {"SPECIES": "RS10"}), (mast_stand, {"SPECIES": "RO10"})],
                 water=[], access=[LineString([(0, 0), (0, 400)])], cluster=box(*g.bounds),
                 latest_loss_year=2024, haul_cfg={"flat_slope_deg": 6, "slope_penalty_per_deg": 0.25})
    assert inp.route_lines() == []                            # nothing until the factor has been computed
    cfg, _ = config.load(None)
    f = dict(cfg["deer"]["factors"]["travel"])
    f.update(bed_min_access_m=20, bed_spacing_m=30, bed_dense_radius_m=20, bed_cd_min=0.5)           # lattice every 3 cells, so bedding columns 3, 6, 9 start routes
    v = inp.factor(f)
    assert v.shape == g.shape and v.max() > 0 and v[:, 5:25].sum() > 0 and v[:, 35:].sum() == 0
    lines = inp.route_lines()
    assert lines and all(geom.geom_type == "LineString" for geom, _ in lines)
    assert inp.factor(f) is not None and len(inp.route_lines()) == len(lines)     # cached, not recomputed


def test_map_embeds_the_routes_layer_only_when_there_is_one(tmp_path):
    import json
    from crownscout import mapview
    g = Grid(0, 0, 100, 100, 10)
    fc = {"type": "FeatureCollection", "features": []}
    layers = {"crown_cluster_outline": fc, "access": fc, "roads": fc, "spots": fc}
    scores = {"deer": np.zeros(g.shape, "float32")}
    def embedded(extra):
        mapview.write(tmp_path, g, {**layers, **extra}, scores, {})
        html = (tmp_path / "map.html").read_text()
        data = html[html.index("const D = ") + len("const D = "):]
        return json.loads(data[:data.index(";\nconst map")])["layers"]
    assert "routes" not in embedded({})
    routes = {"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]}}]}
    assert embedded({"routes": routes})["routes"] == routes
