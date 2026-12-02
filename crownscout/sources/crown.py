"""Crown Land parcels from the NS open data portal (Socrata dataset 3nka-59nz)."""

from __future__ import annotations

import time

from ..cache import Cache

DATASET = "3nka-59nz"
URL = f"https://data.novascotia.ca/resource/{DATASET}.json"
FIELDS = "the_geom,dnr_id,pgpi,fcode,partialown,hectares,symbol"
PAGE = 5000
EMPTY_RETRIES = 2   # extra tries when the first page comes back empty
EMPTY_WAIT_S = 1.5


def fetch(cache: Cache, bbox_lonlat: tuple[float, float, float, float],
          retries: int = EMPTY_RETRIES, wait_s: float = EMPTY_WAIT_S) -> dict:
    """GeoJSON FeatureCollection (EPSG:4326) of Crown parcels intersecting the bbox."""
    w, s, e, n = (round(v, 4) for v in bbox_lonlat)
    wkt = f"POLYGON(({w} {s},{e} {s},{e} {n},{w} {n},{w} {s}))"

    def _fetch() -> dict:
        def page(offset: int) -> list:
            rows = _page_json(offset)
            if not isinstance(rows, list):  # Socrata reports errors as a JSON object
                raise RuntimeError(f"Crown Land service error: {str(rows)[:200]}")
            return rows

        def _page_json(offset: int):
            return cache.http_get(
                URL,
                {
                    "$where": f"intersects(the_geom,'{wkt}')",
                    "$select": FIELDS,
                    "$order": "dnr_id",
                    "$limit": PAGE,
                    "$offset": offset,
                },
            ).json()

        feats, offset = [], 0
        while True:
            rows = page(offset)
            if offset == 0 and not rows:
                # Socrata sometimes answers an intersects query over Crown land with an empty page.
                # Retry before believing it, and never let an unconfirmed empty result be cached.
                for _ in range(retries):
                    time.sleep(wait_s)
                    rows = page(0)
                    if rows:
                        break
                if not rows:
                    raise RuntimeError(
                        f"The Crown Land service returned no parcels for this area after {retries + 1} tries. "
                        "Either there is no Crown land here or the service is flaky: try again, or use "
                        "--polygon / --radius-m to scout without Crown data.")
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
