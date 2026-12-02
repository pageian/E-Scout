"""Tests for spot picking, access selection, cluster finding, and the fetchers' failure paths.
No network: HTTP is replaced by small fakes."""

import io
from pathlib import Path
import zipfile

import numpy as np
import pytest
from shapely.geometry import LineString, Point, box, mapping

from crownscout import access, cluster, config
from crownscout.cache import Cache
from crownscout.factors import Inputs
from crownscout.geo import Grid, lonlat_to_xy
from crownscout.score import SpeciesScore, bear_spots, deer_spots, score_species
from crownscout.sources import arcgis, crown, lidar

LAT, LON = 44.87, -64.21


# -- spot picking on deer_spots / bear_spots ------------------------------------------------

def make_inputs(grid=None):
    g = grid or Grid(0, 0, 3000, 1000, 10)          # 100 x 300 cells, access along x = 0
    z = np.zeros(g.shape, dtype="float32")
    cfg, _ = config.load(None)
    return Inputs(
        grid=g, dem=z, chm=z, canopy_frac=z, loss_year=np.zeros(g.shape, dtype="int16"),
        stands=[], water=[], access=[LineString([(0, 0), (0, 1000)])],
        cluster=box(*g.bounds), latest_loss_year=2024, haul_cfg=cfg["haul"],
    )


def species_score(inp, cells):
    s = np.zeros(inp.grid.shape, dtype="float32")
    for (r, c), v in cells.items():
        s[r, c] = v
    return SpeciesScore("deer", s, {"f": np.ones(inp.grid.shape, dtype="float32")}, {"f": 1.0})


def deer_rules(**over):
    cfg, _ = config.load(None)
    return {**cfg["deer"], **over}


# col 10 -> ~100 m from access (tier1), col 100 -> 1 km (between), col 200 -> 2 km (tier2)
CELLS = {(50, 10): 90, (50, 100): 65, (50, 200): 80}


def test_deer_spots_tier_order_labels_and_order():
    inp = make_inputs()
    spots = deer_spots(inp, species_score(inp, CELLS), deer_rules(rank="tier_order"))
    assert [s["tier"] for s in spots] == ["tier1", "between", "tier2"]
    assert [s["id"] for s in spots] == ["D1", "D2", "D3"]


def test_deer_spots_score_rank_ignores_tier_order():
    inp = make_inputs()
    spots = deer_spots(inp, species_score(inp, CELLS), deer_rules(rank="score"))
    assert [s["score"] for s in spots] == [90.0, 80.0, 65.0]
    assert [s["tier"] for s in spots] == ["tier1", "tier2", "between"]


def test_deer_spots_omitted_tier_is_never_picked():
    inp = make_inputs()
    spots = deer_spots(inp, species_score(inp, CELLS), deer_rules(rank="tier_order", tier_order=["tier2", "tier1"]))
    assert [s["tier"] for s in spots] == ["tier2", "tier1"]


def test_deer_spots_below_score_threshold_not_eligible():
    inp = make_inputs()
    spots = deer_spots(inp, species_score(inp, {(50, 10): 54}), deer_rules())
    assert spots == []


def test_bear_spots_haul_cutoff_and_score_floor():
    inp = make_inputs()
    cfg, _ = config.load(None)
    rules = {**cfg["bear"], "min_score": 50}
    cells = {(50, 20): 80, (50, 250): 95}            # 200 m (ok) and 2.5 km (beyond max_haul_m)
    ss = species_score(inp, cells)
    ss.species = "bear"
    spots = bear_spots(inp, ss, rules)
    assert [s["id"] for s in spots] == ["B1"]
    assert spots[0]["score"] == 80.0


@pytest.mark.parametrize("order", [[], ["tier1", "tier1"], ["tier3"]])
def test_tier_order_contract(tmp_path, order):
    f = tmp_path / "s.toml"
    f.write_text(f"[deer]\ntier_order = {order!r}\n".replace("'", '"'))
    with pytest.raises(ValueError):
        config.load(f)


def test_tier_order_may_omit_tiers(tmp_path):
    f = tmp_path / "s.toml"
    f.write_text('[deer]\ntier_order = ["tier1"]\n')
    cfg, _ = config.load(f)
    assert cfg["deer"]["tier_order"] == ["tier1"]


# -- access.select --------------------------------------------------------------------------

def _road(coords, **props):
    return (LineString(coords), {"ROADCLASS": "DW", "STREET": "", "RTE_NO": None, **props})


def test_access_near_grows_along_same_class_and_name():
    x, y = lonlat_to_xy(LON, LAT)
    roads = [
        _road([(x, y), (x + 100, y)]),
        _road([(x + 100, y), (x + 200, y)]),                 # connected, same class: included
        _road([(x + 200, y), (x + 300, y)], ROADCLASS="TK"),  # connected, other class: excluded
        _road([(x, y + 5000), (x + 100, y + 5000)]),          # same class, not connected: excluded
    ]
    got, report = access.select(roads, [f"near:{LAT},{LON}"], [], tol=1.0)
    assert len(got) == 2
    assert report[0]["segments"] == 2 and report[0]["snap_m"] == 0.0


def test_access_default_excludes_classes():
    roads = [_road([(0, 0), (1, 0)]), _road([(0, 1), (1, 1)], ROADCLASS="TK")]
    got, report = access.select(roads, [], ["TK"], tol=1.0)
    assert len(got) == 1 and report[0]["selector"] == "default"


def test_access_route_and_class_selectors():
    roads = [_road([(0, 0), (1, 0)], RTE_NO=14, ROADCLASS="AR"), _road([(0, 1), (1, 1)])]
    assert len(access.select(roads, ["route:14"], [], 1.0)[0]) == 1
    assert len(access.select(roads, ["class:dw"], [], 1.0)[0]) == 1


def test_access_unknown_selector_and_no_match():
    roads = [_road([(0, 0), (1, 0)])]
    with pytest.raises(ValueError):
        access.select(roads, ["bogus:1"], [], 1.0)
    with pytest.raises(RuntimeError):
        access.select(roads, ["route:99"], [], 1.0)


# -- cluster.find ---------------------------------------------------------------------------

def _parcel(dlon, dlat, size=0.005):
    w, s = LON + dlon, LAT + dlat
    return {"type": "Feature", "geometry": mapping(box(w, s, w + size, s + size)), "properties": {"dnr_id": f"{dlon}{dlat}"}}


def test_cluster_groups_parcels_within_gap_and_drops_far_ones():
    x, y = lonlat_to_xy(LON + 0.001, LAT + 0.001)
    fc = {"features": [
        _parcel(0, 0),             # contains the point
        _parcel(0.0052, 0),        # ~40 m east of the first: within a 100 m gap
        _parcel(0.2, 0),           # far away
    ]}
    cl = cluster.find(fc, x, y, search_radius_m=5000, gap_m=100, snap_m=500)
    assert len(cl.parcels) == 2
    assert cl.snapped_m == 0
    assert cl.hectares > 0


def test_cluster_snap_limit_and_empty():
    x, y = lonlat_to_xy(LON, LAT)
    with pytest.raises(RuntimeError, match="No Crown land"):
        cluster.find({"features": []}, x, y, 1000, 100, 500)
    far = {"features": [_parcel(0.1, 0.1)]}
    with pytest.raises(RuntimeError, match="nearest Crown parcel"):
        cluster.find(far, x, y, 1000, 100, 500)


# -- fetchers, with fake HTTP ---------------------------------------------------------------

class Resp:
    def __init__(self, payload=None, chunks=()):
        self._p, self._chunks = payload, chunks

    def json(self):
        return self._p

    def iter_content(self, n):
        return iter(self._chunks)


class FakeCache(Cache):
    def __init__(self, root, handler):
        super().__init__(root)
        self.handler, self.calls = handler, []

    def http_get(self, url, params=None, **kw):
        self.calls.append(params)
        return self.handler(url, params or {}, kw)


def _feat(i):
    return {"type": "Feature", "geometry": None, "properties": {"OBJECTID": i}}


def test_arcgis_pages_past_a_server_cap_below_page_size(tmp_path):
    """Server returns 10 per page, never sets exceededTransferLimit; all 25 must still arrive."""
    total, cap = 25, 10

    def handler(url, p, kw):
        if p.get("returnCountOnly"):
            return Resp({"count": total})
        off = p["resultOffset"]
        return Resp({"features": [_feat(i) for i in range(off, min(off + cap, total))]})

    fc = arcgis.fetch(FakeCache(tmp_path, handler), "roads", (0, 0, 1000, 1000), page=1000)
    assert [f["properties"]["OBJECTID"] for f in fc["features"]] == list(range(total))


def test_arcgis_empty_first_page_with_nonzero_count_fails(tmp_path):
    def handler(url, p, kw):
        return Resp({"count": 7}) if p.get("returnCountOnly") else Resp({"features": []})

    with pytest.raises(RuntimeError, match="0 of 7"):
        arcgis.fetch(FakeCache(tmp_path, handler), "roads", (0, 0, 1000, 1000))


def test_arcgis_genuinely_empty_area_is_fine(tmp_path):
    def handler(url, p, kw):
        return Resp({"count": 0}) if p.get("returnCountOnly") else Resp({"features": []})

    assert arcgis.fetch(FakeCache(tmp_path, handler), "roads", (0, 0, 1000, 1000))["features"] == []


def test_crown_row_without_geometry_fails_loudly(tmp_path):
    rows = [{"dnr_id": "1", "the_geom": mapping(box(0, 0, 1, 1))}, {"dnr_id": "2"}]
    with pytest.raises(RuntimeError, match="no geometry"):
        crown.fetch(FakeCache(tmp_path, lambda u, p, k: Resp(rows)), (-64.3, 44.8, -64.2, 44.9))


def test_crown_keeps_all_rows_with_geometry(tmp_path):
    rows = [{"dnr_id": str(i), "the_geom": mapping(box(0, 0, 1, 1))} for i in range(3)]
    fc = crown.fetch(FakeCache(tmp_path, lambda u, p, k: Resp(rows)), (-64.3, 44.8, -64.2, 44.9))
    assert len(fc["features"]) == 3


def _zip_bytes(names):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n in names:
            z.writestr(n, b"x")
    return b.getvalue()


@pytest.mark.parametrize("payload,msg", [(b"not a zip at all", "not a valid zip"), (_zip_bytes(["readme.txt"]), "no .tif")])
def test_lidar_bad_download_raises_runtime_error_and_leaves_no_files(tmp_path, payload, msg):
    cache = FakeCache(tmp_path, lambda u, p, k: Resp(chunks=[payload]))
    with pytest.raises(RuntimeError, match=msg):
        lidar.download(cache, "DEM", "sheet", 1)
    assert list((tmp_path / "lidar" / "dem").iterdir()) == []


def test_lidar_download_failure_midstream_cleans_temp(tmp_path):
    def chunks():
        yield b"abc"
        raise OSError("connection reset")

    class R(Resp):
        def iter_content(self, n):
            return chunks()

    cache = FakeCache(tmp_path, lambda u, p, k: R())
    with pytest.raises(OSError):
        lidar.download(cache, "DEM", "sheet", 1)
    assert list((tmp_path / "lidar" / "dem").iterdir()) == []


def test_cli_turns_network_errors_into_exit_1(monkeypatch, capsys):
    import requests
    from crownscout import cli, run as run_mod

    def boom(args):
        raise requests.ConnectionError("no network")

    monkeypatch.setattr(run_mod, "run", boom)
    assert cli.main(["run", "--point", f"{LAT},{LON}"]) == 1
    assert "no network" in capsys.readouterr().err


# -- study areas: polygon and radius ----------------------------------------------------------

import json

from crownscout import area


def _ring(w, s, e, n):
    return [[w, s], [e, s], [e, n], [w, n], [w, s]]


SQUARE = {"type": "Polygon", "coordinates": [_ring(LON, LAT, LON + 0.02, LAT + 0.02)]}   # ~ 2 km square


def test_polygon_area_is_projected_and_has_no_parcels():
    cl = area.from_polygon(SQUARE, max_hectares=20000)
    assert cl.kind == "polygon" and cl.parcels == [] and cl.snapped_m == 0
    assert 300 < cl.hectares < 400          # ~1.6 km x 2.2 km


def test_polygon_over_max_hectares_refused():
    with pytest.raises(ValueError, match="over the"):
        area.from_polygon(SQUARE, max_hectares=100)


def test_polygon_outside_nova_scotia_refused_and_hints_at_lonlat():
    swapped = {"type": "Polygon", "coordinates": [_ring(LAT, LON, LAT + 0.02, LON + 0.02)]}   # lat,lon by mistake
    with pytest.raises(ValueError, match="not in Nova Scotia"):
        area.from_polygon(swapped, 20000)


def test_multipolygon_keeps_largest_part_and_says_so():
    big = _ring(LON, LAT, LON + 0.02, LAT + 0.02)
    small = _ring(LON + 0.1, LAT, LON + 0.11, LAT + 0.01)
    cl = area.from_polygon({"type": "MultiPolygon", "coordinates": [[big], [small]]}, 20000)
    assert cl.geom.geom_type == "Polygon"
    assert "kept the largest of 2 parts" in cl.note


def test_self_intersecting_polygon_is_repaired():
    bowtie = {"type": "Polygon", "coordinates": [[[LON, LAT], [LON + 0.02, LAT + 0.02], [LON + 0.02, LAT], [LON, LAT + 0.02], [LON, LAT]]]}
    cl = area.from_polygon(bowtie, 20000)
    assert cl.geom.is_valid and cl.hectares > 0


def test_radius_area():
    x, y = lonlat_to_xy(LON, LAT)
    cl = area.from_radius(x, y, 1000, 20000)
    assert cl.kind == "radius"
    assert cl.hectares == pytest.approx(314, rel=0.02)
    with pytest.raises(ValueError):
        area.from_radius(x, y, 0, 20000)
    with pytest.raises(ValueError, match="over the"):
        area.from_radius(x, y, 10000, 20000)


@pytest.mark.parametrize("doc", [
    {"type": "Polygon", "coordinates": SQUARE["coordinates"]},
    {"type": "Feature", "properties": {}, "geometry": SQUARE},
    {"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {}, "geometry": SQUARE}]},
])
def test_load_polygon_accepts_geometry_feature_and_collection(tmp_path, doc):
    f = tmp_path / "a.geojson"
    f.write_text(json.dumps(doc))
    assert area.load_polygon(f)["type"] == "Polygon"


@pytest.mark.parametrize("doc", [
    {"type": "Point", "coordinates": [LON, LAT]},
    {"type": "FeatureCollection", "features": []},
    {"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": SQUARE}, {"type": "Feature", "geometry": SQUARE}]},
])
def test_load_polygon_rejects_other_shapes(tmp_path, doc):
    f = tmp_path / "a.geojson"
    f.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        area.load_polygon(f)


def test_cli_point_xor_polygon(capsys, tmp_path):
    from crownscout import cli
    assert cli.main(["run"]) == 1
    assert "exactly one of --point or --polygon" in capsys.readouterr().err
    f = tmp_path / "a.geojson"
    f.write_text(json.dumps(SQUARE))
    assert cli.main(["run", "--point", f"{LAT},{LON}", "--polygon", str(f)]) == 1
    assert cli.main(["run", "--polygon", str(f), "--radius-m", "500"]) == 1
    assert "--radius-m goes with --point" in capsys.readouterr().err


def test_run_rejects_polygon_with_point():
    from crownscout.run import RunArgs, run
    with pytest.raises(ValueError, match="takes no point"):
        run(RunArgs(access_selectors=[], lat=LAT, lon=LON, polygon=SQUARE), log=lambda *_: None)
    with pytest.raises(ValueError, match="point or a polygon"):
        run(RunArgs(access_selectors=[]), log=lambda *_: None)


def test_bowtie_repair_is_noted():
    bowtie = {"type": "Polygon", "coordinates": [[[LON, LAT], [LON + 0.02, LAT + 0.02], [LON + 0.02, LAT], [LON, LAT + 0.02], [LON, LAT]]]}
    assert "repaired" in area.from_polygon(bowtie, 20000).note
    assert area.from_polygon(SQUARE, 20000).note is None


def test_nan_and_inf_radius_refused():
    for bad in (float("nan"), float("inf"), -5):
        with pytest.raises(ValueError, match="positive number"):
            area.from_radius(0, 0, bad, 20000)


def test_empty_polygon_path_is_an_error_not_a_crash(capsys):
    from crownscout import cli
    assert cli.main(["run", "--polygon", ""]) == 1
    assert "crownscout: error" in capsys.readouterr().err


def test_polygon_centroid_is_lonlat_ordered():
    from crownscout.geo import xy_to_lonlat
    cl = area.from_polygon(SQUARE, 20000)
    lon0, lat0 = xy_to_lonlat(cl.geom.centroid.x, cl.geom.centroid.y)
    assert lon0 == pytest.approx(LON + 0.01, abs=0.005) and lat0 == pytest.approx(LAT + 0.01, abs=0.005)


def test_run_validates_arguments_before_creating_the_cache(tmp_path):
    from crownscout.run import RunArgs, run
    with pytest.raises(ValueError):
        run(RunArgs(access_selectors=[], lat=LAT, lon=LON, polygon=SQUARE, cache_dir=str(tmp_path / "c")), log=lambda *_: None)
    assert not (tmp_path / "c").exists()


# -- study-area hardening ------------------------------------------------------------------------

def test_long_thin_polygon_refused_by_extent_even_if_small_in_hectares():
    thin = {"type": "Polygon", "coordinates": [_ring(-64.8, 44.8, -63.6, 44.801)]}   # ~95 km x 110 m
    cl_ha = area.from_polygon(thin, max_hectares=1e9).hectares
    assert cl_ha < 20000                         # would pass the hectare cap
    with pytest.raises(ValueError, match="spans .* km"):
        area.from_polygon(thin, max_hectares=20000, max_extent_m=20000)


def test_radius_extent_limit():
    with pytest.raises(ValueError, match="spans"):
        area.from_radius(0, 0, 6000, max_hectares=1e9, max_extent_m=10000)


@pytest.mark.parametrize("doc", [
    [],                                                        # top level is a list
    "polygon",
    {"type": "Polygon", "coordinates": [[[LON, LAT]]]},        # ring too short for shapely
    {"type": "Polygon", "coordinates": "nope"},
    {"type": "Polygon"},
    {"type": "FeatureCollection", "features": None},
    {"type": "FeatureCollection", "features": ["x", 3, None]},
    {"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": "polygon"}]},
    {"type": "Feature", "geometry": ["a"]},
    {"type": "Feature"},
])
def test_odd_polygon_inputs_are_value_errors(tmp_path, doc):
    f = tmp_path / "a.geojson"
    f.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        area.from_polygon(area.load_polygon(f), 20000)


def test_invalid_json_file_is_value_error_and_cli_exit_1(tmp_path, capsys):
    from crownscout import cli
    f = tmp_path / "a.geojson"
    f.write_text("{not json")
    with pytest.raises(ValueError):
        area.load_polygon(f)
    assert cli.main(["run", "--polygon", str(f)]) == 1
    assert "crownscout: error" in capsys.readouterr().err


def test_default_config_has_area_limits_and_validates_them(tmp_path, monkeypatch):
    monkeypatch.delenv(config.ENV_VAR, raising=False)
    cfg, _ = config.load(None)
    assert cfg["area"]["max_hectares"] > 0 and cfg["area"]["max_extent_m"] > 0
    f = tmp_path / "s.toml"
    f.write_text("[area]\nmax_extent_m = 0\n")
    with pytest.raises(ValueError, match="area.max_extent_m"):
        config.load(f)


# -- config validation: bad overrides are ValueErrors, not KeyError/AttributeError ---------------------

def _load_text(tmp_path, text):
    f = tmp_path / "s.toml"
    f.write_text(text)
    return config.load(f)


@pytest.mark.parametrize("text,match", [
    ("area = 3\n", r"\[area\] must be a table"),
    ("deer = 1\n", r"\[deer\] must be a table"),
    ('[deer]\ntop_n = "five"\n', "deer.top_n must be a number"),
    ("[deer]\ntop_n = 0\n", "deer.top_n"),
    ("[deer]\ntop_n = 2.5\n", "whole number"),
    ("[bear]\nmin_separation_m = -1\n", "must not be negative"),
    ("[grid]\nresolution_m = 0\n", "grid.resolution_m must be positive"),
    ("[grid]\nresolution_m = nan\n", "grid.resolution_m must be a number"),
    ('[cuts]\nhansen_version = ""\n', "hansen_version"),
    ('[access]\ndefault_exclude_classes = "TK"\n', "default_exclude_classes"),
    ("[deer.factors.water]\nnear_m = 'x'\n", "water.near_m must be a number"),
    ("[deer.factors.cut_edge]\ninside_value = 'x'\n", "inside_value"),
    ("[deer.factors.mast]\nspecies = []\n", "non-empty list of species codes"),
    ("[deer.factors.mast]\nfull_at = 0\n", "full_at must be a positive number"),
    ('[deer.factors.water]\nweight = "heavy"\n', "weight must be a number"),
    ("[deer.factors]\nwater = 3\n", "must be a table"),
    ('[deer]\ntier_order = [["tier1"]]\n', "tier_order"),
    ("[deer]\ntier_order = [1, 2]\n", "tier_order"),
    ('[deer]\ntier_order = "tier1"\n', "tier_order"),
])
def test_bad_overrides_are_clean_value_errors(tmp_path, monkeypatch, text, match):
    monkeypatch.delenv(config.ENV_VAR, raising=False)
    with pytest.raises(ValueError, match=match):
        _load_text(tmp_path, text)


@pytest.mark.parametrize("ftype,missing", [
    ("water", "near_m"), ("slope", "bad_deg"), ("canopy", "full_to"), ("cut_edge", "max_age"), ("species", "species"),
])
def test_factor_missing_a_required_parameter_is_a_value_error(ftype, missing):
    cfg, _ = config.load(None)
    cfg["deer"]["factors"] = {"x": {"type": ftype, "weight": 1, **{
        p: 1 for p in config.FACTOR_PARAMS[ftype] if p != missing}, **({"species": ["RO"]} if ftype == "species" and missing != "species" else {})}}
    with pytest.raises(ValueError, match="needs|species"):
        config.validate(cfg)


def test_missing_section_key_is_a_value_error():
    cfg, _ = config.load(None)
    del cfg["haul"]["flat_slope_deg"]
    with pytest.raises(ValueError, match="haul.flat_slope_deg is missing"):
        config.validate(cfg)


def test_default_config_is_valid():
    cfg, _ = config.load(None)
    config.validate(cfg)


# -- crown: empty Socrata pages ------------------------------------------------------------------

def _crown_rows(n):
    return [{"dnr_id": str(i), "the_geom": mapping(box(0, 0, 1, 1))} for i in range(n)]


def test_crown_empty_first_page_is_retried_then_used(tmp_path):
    answers = [[], [], _crown_rows(3)]            # two empties, then the real answer
    cache = FakeCache(tmp_path, lambda u, p, k: Resp(answers.pop(0)))
    fc = crown.fetch(cache, (-64.3, 44.8, -64.2, 44.9), wait_s=0)
    assert len(fc["features"]) == 3 and answers == []


def test_crown_all_empty_raises_and_caches_nothing(tmp_path):
    cache = FakeCache(tmp_path, lambda u, p, k: Resp([]))
    with pytest.raises(RuntimeError, match="after 3 tries"):
        crown.fetch(cache, (-64.3, 44.8, -64.2, 44.9), wait_s=0)
    assert len(cache.calls) == 3
    assert not list(tmp_path.rglob("*.geojson"))          # an unconfirmed empty result is never cached


def test_crown_retry_count_is_configurable(tmp_path):
    cache = FakeCache(tmp_path, lambda u, p, k: Resp([]))
    with pytest.raises(RuntimeError, match="after 1 tries"):
        crown.fetch(cache, (-64.3, 44.8, -64.2, 44.9), retries=0, wait_s=0)
    assert len(cache.calls) == 1


def test_crown_empty_later_page_is_the_normal_end(tmp_path, monkeypatch):
    monkeypatch.setattr(crown, "PAGE", 2)
    answers = [_crown_rows(2), []]                # a full page, then nothing: done, no retry
    cache = FakeCache(tmp_path, lambda u, p, k: Resp(answers.pop(0)))
    assert len(crown.fetch(cache, (-64.3, 44.8, -64.2, 44.9), wait_s=0)["features"]) == 2
    assert len(cache.calls) == 2


def test_crown_error_object_is_a_runtime_error(tmp_path):
    cache = FakeCache(tmp_path, lambda u, p, k: Resp({"error": True, "message": "query timed out"}))
    with pytest.raises(RuntimeError, match="service error"):
        crown.fetch(cache, (-64.3, 44.8, -64.2, 44.9), wait_s=0)


# -- housekeeping ----------------------------------------------------------------------------------

def test_dds_key_env_override(tmp_path, monkeypatch):
    seen = []

    def handler(url, p, kw):
        seen.append(p["tkey"])
        return Resp(chunks=[b"not a zip"])

    monkeypatch.delenv(lidar.DDS_KEY_ENV, raising=False)
    assert lidar.dds_key() == lidar.DDS_KEY
    for key in (None, "other-key"):
        if key:
            monkeypatch.setenv(lidar.DDS_KEY_ENV, key)
        with pytest.raises(RuntimeError):
            lidar.download(FakeCache(tmp_path, handler), "DEM", "s", 1)
    assert seen == [lidar.DDS_KEY, "other-key"]


def test_gitignore_data_dirs_are_anchored():
    import subprocess
    root = Path(__file__).resolve().parents[1]
    def ignored(p):
        return subprocess.run(["git", "check-ignore", "-q", p], cwd=root).returncode == 0
    assert ignored("data/x.geojson") and ignored("cache/a") and ignored("runs/r/manifest.json") and ignored("dist/x")
    assert not ignored("app/lib/data/model.dart") and not ignored("backend/cache/store.py") and not ignored("client/dist/x.js")


# -- LiDAR year selection ---------------------------------------------------------------------------

def _idx(*rows):
    """Fake LiDAR index features: (sheet, product, year, project)."""
    return {"features": [{"properties": {
        "MapSheets_10K.SHEETNUMB": s, "LIDAR_Derived_Products.PRODTYPE": pt,
        "LIDAR_Projects.YEARDATE": y, "LIDAR_Derived_Products.PROJNUMB": pr}} for s, pt, y, pr in rows]}


def _plan(monkeypatch, tmp_path, rows, year=0):
    monkeypatch.setattr(arcgis, "fetch", lambda cache, name, bounds: _idx(*rows))
    return lidar.plan(Cache(tmp_path), Grid(0, 0, 100, 100, 5), year)


def both(sheet, year, proj):
    return [(sheet, "DEM", year, proj), (sheet, "CHM", year, proj)]


def test_plan_takes_the_newest_year_that_has_both_products(monkeypatch, tmp_path):
    rows = both("A", 2016, 1) + both("A", 2018, 2) + both("A", 2019, 3)
    assert _plan(monkeypatch, tmp_path, rows) == [("A", 2019, 3)]


def test_plan_ignores_a_newer_year_that_only_has_a_dem(monkeypatch, tmp_path):
    rows = both("A", 2018, 2) + [("A", "DEM", 2019, 3)]            # 2019 has no CHM: canopy would not match
    assert _plan(monkeypatch, tmp_path, rows) == [("A", 2018, 2)]


def test_plan_works_per_sheet_so_years_can_differ(monkeypatch, tmp_path):
    rows = both("A", 2018, 2) + both("B", 2019, 5)
    assert _plan(monkeypatch, tmp_path, rows) == [("A", 2018, 2), ("B", 2019, 5)]


def test_plan_2019_only_area_works_which_the_old_hardcoded_2018_did_not(monkeypatch, tmp_path):
    assert _plan(monkeypatch, tmp_path, both("A", 2019, 7)) == [("A", 2019, 7)]


def test_plan_forced_year(monkeypatch, tmp_path):
    rows = both("A", 2016, 1) + both("A", 2019, 3)
    assert _plan(monkeypatch, tmp_path, rows, year=2016) == [("A", 2016, 1)]
    with pytest.raises(RuntimeError, match="No 2018 LiDAR.*2016, 2019"):
        _plan(monkeypatch, tmp_path, rows, year=2018)


def test_plan_no_coverage_says_so(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="outside the LiDAR footprint"):
        _plan(monkeypatch, tmp_path, [])
    with pytest.raises(RuntimeError, match="No LiDAR DEM \\+ CHM coverage"):
        _plan(monkeypatch, tmp_path, [("A", "DEM", 2019, 3)])      # a DEM alone is not usable


def test_plan_reports_skipped_sheets_instead_of_dropping_them_silently(monkeypatch, tmp_path):
    rows = both("A", 2019, 3) + [("B", "DEM", 2019, 4)] + both("C", 2016, 5)
    monkeypatch.setattr(arcgis, "fetch", lambda cache, name, bounds: _idx(*rows))
    skipped = []
    chosen = lidar.plan(Cache(tmp_path), Grid(0, 0, 100, 100, 5), 0, skipped)
    assert [c[0] for c in chosen] == ["A", "C"]
    assert [s["sheet"] for s in skipped] == ["B"] and "CHM none" in skipped[0]["reason"]
    skipped = []
    chosen = lidar.plan(Cache(tmp_path), Grid(0, 0, 100, 100, 5), 2019, skipped)       # forced year: C has only 2016
    assert [c[0] for c in chosen] == ["A"]
    assert {s["sheet"] for s in skipped} == {"B", "C"}
    assert "no 2019 DEM + CHM (has 2016)" in [s for s in skipped if s["sheet"] == "C"][0]["reason"]


def test_load_logs_a_warning_for_each_skipped_sheet(monkeypatch, tmp_path):
    rows = both("A", 2019, 3) + [("B", "DEM", 2019, 4)]
    monkeypatch.setattr(arcgis, "fetch", lambda cache, name, bounds: _idx(*rows))
    monkeypatch.setattr(lidar, "download", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop after the plan")))
    msgs = []
    with pytest.raises(RuntimeError, match="stop after the plan"):
        lidar.load(Cache(tmp_path), Grid(0, 0, 100, 100, 5), 2.0, 0, log=msgs.append)
    assert any("WARNING" in m and "B" in m and "hole" in m for m in msgs)


def test_plan_mismatched_projects_fail_loudly(monkeypatch, tmp_path):
    rows = [("A", "DEM", 2019, 3), ("A", "CHM", 2019, 4)]
    with pytest.raises(RuntimeError, match="different projects"):
        _plan(monkeypatch, tmp_path, rows)


def test_lidar_year_config_validation(tmp_path):
    cfg, _ = config.load(None)
    assert cfg["lidar"]["year"] == 0
    for bad in (-1, 2018.5, "2018"):
        cfg["lidar"]["year"] = bad
        with pytest.raises(ValueError, match="lidar.year"):
            config.validate(cfg)
    cfg["lidar"]["year"] = 2019
    config.validate(cfg)


# -- LiDAR coverage gaps and cache-key safety ------------------------------------------------------------

def test_available_refuses_a_project_listed_under_two_years(monkeypatch, tmp_path):
    rows = [("A", "DEM", 2018, 201801), ("A", "CHM", 2018, 201801), ("B", "DEM", 2019, 201801)]
    monkeypatch.setattr(arcgis, "fetch", lambda cache, name, bounds: _idx(*rows))
    with pytest.raises(RuntimeError, match="project 201801 under two years"):
        lidar.available(Cache(tmp_path), Grid(0, 0, 100, 100, 5))


def test_available_non_numeric_year_is_a_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(arcgis, "fetch", lambda cache, name, bounds: _idx(("A", "DEM", "n/a", 1)))
    with pytest.raises(RuntimeError, match="non-numeric"):
        lidar.available(Cache(tmp_path), Grid(0, 0, 100, 100, 5))


def test_coverage_gap_and_check():
    dem = np.ones((10, 10), "float32")
    mask = np.ones((10, 10), bool)
    assert lidar.coverage_gap(dem, mask) == 0
    assert lidar.coverage_warning(0.0, []) is None
    dem[:, :3] = np.nan                                     # 30% of the area has no DEM
    gap = lidar.coverage_gap(dem, mask)
    assert gap == pytest.approx(0.3)
    half = mask.copy(); half[:, 5:] = False                 # only the left half is the study area: 60% missing
    assert lidar.coverage_gap(dem, half) == pytest.approx(0.6)
    outside = mask.copy(); outside[:, :3] = False           # holes outside the study area do not count
    assert lidar.coverage_gap(dem, outside) == 0
    msg = lidar.coverage_warning(gap, [{"sheet": "B", "reason": "x"}])      # a warning, never an error
    assert "30.0% of the study area has no LiDAR DEM" in msg and "B" in msg
    assert lidar.coverage_gap(dem, np.zeros((10, 10), bool)) == 1.0       # empty study area: treat as no coverage


# -- bonus factors --------------------------------------------------------------------------

class StubInputs:
    """score_species only needs a grid and a factor() that returns each factor's values."""
    def __init__(self, values):
        self.grid = Grid(0, 0, 40, 10, 10)
        self._values = values

    def factor(self, f):
        return self._values[f["name"]]


def _bonus_cfg(**over):
    return {"deer": {"factors": {
        "a": {"name": "a", "weight": 30}, "b": {"name": "b", "weight": 10},
        "rare": {"name": "rare", "bonus": 10, **over}}}}


def test_bonus_adds_points_and_does_not_lower_other_cells():
    vals = {"a": np.array([[1, 1, 0.5, 1]], "float32"), "b": np.array([[1, 0, 0.5, 1]], "float32"),
            "rare": np.array([[0, 0, 0, 1]], "float32")}
    ss = score_species(StubInputs(vals), "deer", _bonus_cfg())
    # base = 100 * (30a + 10b) / 40; the bonus factor is not in the divisor
    assert ss.score[0].tolist() == pytest.approx([100, 75, 50, 100])        # last: 100 + 10 capped at 100
    assert ss.weights == {"a": 30.0, "b": 10.0} and ss.bonuses == {"rare": 10.0}
    vals["rare"] = np.array([[0, 0, 0, 0.5]], "float32")
    no_bonus = score_species(StubInputs(vals), "deer", {"deer": {"factors": {k: v for k, v in _bonus_cfg()["deer"]["factors"].items() if k != "rare"}}})
    with_bonus = score_species(StubInputs(vals), "deer", _bonus_cfg())
    assert with_bonus.score[0, :3].tolist() == pytest.approx(no_bonus.score[0, :3].tolist())   # cells without it are untouched
    assert (with_bonus.score >= no_bonus.score).all()


def test_bonus_partial_value_and_cap():
    vals = {"a": np.array([[0.5, 0, 0, 0]], "float32"), "b": np.zeros((1, 4), "float32"),
            "rare": np.array([[0.5, 1, 0, 0]], "float32")}
    ss = score_species(StubInputs(vals), "deer", _bonus_cfg())
    assert ss.score[0, :2].tolist() == pytest.approx([100 * 15 / 40 + 5, 10])
    assert ss.score.max() <= 100


def test_bonus_spot_record_points_add_up():
    inp = make_inputs()
    ss = species_score(inp, {(50, 10): 90})
    ss.factors["rare"] = np.full(inp.grid.shape, 0.5, "float32")
    ss.bonuses["rare"] = 10.0
    spots = deer_spots(inp, ss, deer_rules(rank="tier_order"))
    f = spots[0]["factors"]
    assert f["rare"] == {"value": 0.5, "bonus": 10.0, "points": 5.0}
    assert f["f"]["weight"] == 1.0 and "bonus" not in f["f"]


def test_bonus_config_validation():
    cfg, _ = config.load(None)
    assert "bonus" in cfg["deer"]["factors"]["funnel"] and "weight" not in cfg["deer"]["factors"]["funnel"]
    config.validate(cfg)
    for bad, msg in ((-1, "bonus must be"), (101, "bonus must be"), ("x", "bonus must be")):
        cfg["deer"]["factors"]["funnel"]["bonus"] = bad
        with pytest.raises(ValueError, match=msg):
            config.validate(cfg)
    cfg["deer"]["factors"]["funnel"]["bonus"] = 10
    cfg["deer"]["factors"]["funnel"]["weight"] = 5
    with pytest.raises(ValueError, match="either weight or bonus"):
        config.validate(cfg)
    del cfg["deer"]["factors"]["funnel"]["weight"]
    cfg["deer"]["factors"] = {"funnel": cfg["deer"]["factors"]["funnel"]}     # only a bonus left: nothing to normalise by
    with pytest.raises(ValueError, match="weights sum to zero"):
        config.validate(cfg)
