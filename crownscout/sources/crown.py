"""Crown Land parcels from the NS open data portal (Socrata dataset 3nka-59nz)."""

from __future__ import annotations

from ..cache import Cache

DATASET = "3nka-59nz"
URL = f"https://data.novascotia.ca/resource/{DATASET}.json"
FIELDS = "the_geom,dnr_id,pgpi,fcode,partialown,hectares,symbol"
PAGE = 5000


def fetch(cache: Cache, bbox_lonlat: tuple[float, float, float, float]) -> dict:
    """GeoJSON FeatureCollection (EPSG:4326) of Crown parcels intersecting the bbox."""
    w, s, e, n = (round(v, 4) for v in bbox_lonlat)
    wkt = f"POLYGON(({w} {s},{e} {s},{e} {n},{w} {n},{w} {s}))"

    def _fetch() -> dict:
        feats, offset = [], 0
        while True:
            rows = cache.http_get(
                URL,
                {
                    "$where": f"intersects(the_geom,'{wkt}')",
                    "$select": FIELDS,
                    "$order": "dnr_id",
                    "$limit": PAGE,
                    "$offset": offset,
                },
            ).json()
            for r in rows:
                geom = r.pop("the_geom", None)
                if not geom:
                    # the query is a spatial intersect on the_geom, so a row without one is unexpected;
                    # dropping it would silently change the cluster
                    raise RuntimeError(f"Crown parcel {r.get('dnr_id')!r} has no geometry")
                feats.append({"type": "Feature", "geometry": geom, "properties": r})
            if len(rows) < PAGE:
                break
            offset += PAGE
        return {"type": "FeatureCollection", "features": feats}

    key = Cache.key(DATASET, w, s, e, n)
    return cache.get_json("crown_land", f"ns/crown_land/{key}.geojson", f"{URL} ({DATASET})", _fetch)
