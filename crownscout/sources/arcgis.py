"""Vector layers from the NS GIS ArcGIS REST services (nsgiwa.novascotia.ca)."""

from __future__ import annotations

from ..cache import Cache
from ..geo import WORK_CRS

BASE = "https://nsgiwa.novascotia.ca/arcgis/rest/services"
EPSG = WORK_CRS.split(":")[1]

# name -> (service path, layer id, outFields)
LAYERS = {
    "roads": ("TRNS/TRNS_NSRN_Roads_UT83", 7, "OBJECTID,RTE_NO,STREET,ROADCLASS,FEAT_DESC,OWNER_DESC"),
    "highways": ("TRNS/TRNS_NSRN_Roads_UT83", 6, "OBJECTID,RTE_NO,STREET,ROADCLASS,FEAT_DESC,OWNER_DESC"),
    "forest_stands": (
        "FOR/FOR_Forest_UT83",
        0,
        "OBJECTID,ID_EFOREST,SPECIES,CRNCL,HEIGHT,COVER_TYPE,FOR_NON,LNDCLASS,PHOTOYR,HECTARES",
    ),
    "water_lines": ("WTR/WTR_NSHN_UT83", 11, "OBJECTID,FEAT_CODE,FEAT_DESC"),
    "water_polys": ("WTR/WTR_NSHN_UT83", 16, "OBJECTID,FEAT_CODE,FEAT_DESC"),
    "lidar_10k_products": (
        "ELEV/ELEV_LIDAR_ELEVATION_UT83",
        3,
        "MapSheets_10K.SHEETNUMB,LIDAR_Derived_Products.PROJNUMB,LIDAR_Derived_Products.PRODNAME,"
        "LIDAR_Derived_Products.PRODTYPE,LIDAR_Projects.YEARDATE,LIDAR_Derived_Products.COVERAGE",
    ),
}


def layer_url(name: str) -> str:
    svc, lid, _ = LAYERS[name]
    return f"{BASE}/{svc}/MapServer/{lid}"


# Index layers we only need attributes from. The LiDAR products layer is a join and
# returns an empty page when pagination is combined with returnGeometry=true.
NO_GEOMETRY = {"lidar_10k_products"}


def fetch(cache: Cache, name: str, bounds: tuple[float, float, float, float], page: int = 1000) -> dict:
    """GeoJSON FeatureCollection in WORK_CRS for features intersecting `bounds` (WORK_CRS)."""
    svc, lid, fields = LAYERS[name]
    want_geom = "false" if name in NO_GEOMETRY else "true"
    url = layer_url(name)
    b = tuple(round(v) for v in bounds)

    def _fetch() -> dict:
        feats, offset = [], 0
        while True:
            d = cache.http_get(
                f"{url}/query",
                {
                    "geometry": ",".join(map(str, b)),
                    "geometryType": "esriGeometryEnvelope",
                    "inSR": EPSG,
                    "outSR": EPSG,
                    "spatialRel": "esriSpatialRelIntersects",
                    "outFields": fields,
                    "returnGeometry": want_geom,
                    "resultOffset": offset,
                    "resultRecordCount": page,
                    "f": "geojson",
                },
                timeout=180,
            ).json()
            if "error" in d:
                raise RuntimeError(f"{url}: {d['error']}")
            batch = d.get("features", [])
            if not batch and offset == 0:
                # some services return an empty first page when paginated; confirm with a count
                n = cache.http_get(f"{url}/query", {
                    "geometry": ",".join(map(str, b)), "geometryType": "esriGeometryEnvelope", "inSR": EPSG,
                    "spatialRel": "esriSpatialRelIntersects", "returnCountOnly": "true", "f": "json",
                }).json().get("count", 0)
                if n:
                    raise RuntimeError(f"{url}: paginated query returned 0 of {n} features")
            feats.extend(batch)
            more = d.get("exceededTransferLimit") or d.get("properties", {}).get("exceededTransferLimit")
            if not batch or (not more and len(batch) < page):
                break
            offset += len(batch)
        return {"type": "FeatureCollection", "features": feats}

    key = Cache.key(svc, lid, b)
    return cache.get_json(name, f"ns/{name}/{key}.geojson", url, _fetch)
