"""crownscout command line."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import requests
from rasterio.errors import RasterioError

from . import __version__
from .geo import parse_latlon


def _run(ns: argparse.Namespace) -> int:
    from .run import RunArgs, run

    if (ns.point is None) == (ns.polygon is None):
        raise ValueError("give exactly one of --point or --polygon")
    if ns.radius_m is not None and ns.point is None:
        raise ValueError("--radius-m goes with --point")
    lat = lon = polygon = None
    if ns.polygon is not None:
        from .area import load_polygon
        polygon = load_polygon(ns.polygon)
    else:
        lat, lon = parse_latlon(ns.point)
    selectors = [f"near:{p}" for p in ns.access_road_near] + list(ns.only_access)
    for s in selectors:
        if s.startswith("near:"):
            parse_latlon(s[5:])
    out = run(RunArgs(
        lat=lat, lon=lon, polygon=polygon, radius_m=ns.radius_m, access_selectors=selectors, out_dir=Path(ns.out), cache_dir=ns.cache_dir,
        scoring=ns.scoring, refresh=ns.refresh, run_id=ns.run_id, write_map=not ns.no_map,
    ))
    print(out)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="crownscout", description="Deer and bear habitat scouting on Nova Scotia Crown land.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the full pipeline for a point or a polygon")
    r.add_argument("--point", metavar="LAT,LON",
                   help="a point on (or within 500 m of) Crown land; the study area is the Crown block around it")
    r.add_argument("--polygon", metavar="FILE",
                   help="GeoJSON file with one Polygon (lon,lat); the study area is that polygon, Crown or private land")
    r.add_argument("--radius-m", type=float, metavar="M",
                   help="with --point: use a circle of this radius as the study area instead of the Crown block")
    r.add_argument("--access-road-near", action="append", default=[], metavar="LAT,LON",
                   help="use the road nearest this point as access (repeatable); same as --only-access near:LAT,LON")
    r.add_argument("--only-access", action="append", default=[], metavar="SEL",
                   help="access selector (repeatable): near:LAT,LON | route:N | class:XX. "
                        "If any access option is given, only those roads count as access.")
    r.add_argument("--scoring", metavar="FILE", help="scoring TOML override (default: $CROWNSCOUT_SCORING)")
    r.add_argument("--cache-dir", metavar="DIR", help="download cache (default: $CROWNSCOUT_CACHE or ./cache)")
    r.add_argument("--out", default="runs", metavar="DIR", help="parent directory for run output (default: ./runs)")
    r.add_argument("--run-id", help="name of the run directory (default: timestamp + point)")
    r.add_argument("--refresh", action="store_true", help="re-fetch NS vector layers instead of using the cache")
    r.add_argument("--no-map", action="store_true", help="skip writing map.html")
    r.set_defaults(func=_run)

    ns = p.parse_args(argv)
    try:
        return ns.func(ns)
    except (ValueError, RuntimeError, OSError, requests.RequestException, RasterioError) as e:
        print(f"crownscout: error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
