"""Static Leaflet map for a run (map.html). A convenience view until the real client (#4) exists.

Score overlays are reprojected to WGS84 PNGs; vector layers are embedded inline
so the page opens straight from disk.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.errors import NotGeoreferencedWarning
from rasterio.warp import calculate_default_transform, reproject

from .geo import WGS84, WORK_CRS, Grid

# score 0..100 -> transparent below 40, then yellow -> red
def _colorize(a: np.ndarray) -> np.ndarray:
    rgba = np.zeros((4, *a.shape), dtype="uint8")
    v = np.clip((np.nan_to_num(a, nan=0) - 40) / 50, 0, 1)
    rgba[0] = 255
    rgba[1] = (220 * (1 - v)).astype("uint8")
    rgba[2] = 0
    rgba[3] = np.where(np.nan_to_num(a, nan=0) >= 40, (90 + 130 * v), 0).astype("uint8")
    return rgba


def _overlay(path: Path, score: np.ndarray, grid: Grid) -> list[list[float]]:
    tr, w, h = calculate_default_transform(WORK_CRS, WGS84, grid.width, grid.height, *grid.bounds)
    dst = np.full((h, w), np.nan, dtype="float32")
    reproject(score.astype("float32"), dst, src_transform=grid.transform, src_crs=WORK_CRS, src_nodata=np.nan,
              dst_transform=tr, dst_crs=WGS84, dst_nodata=np.nan, resampling=Resampling.bilinear)
    rgba = _colorize(dst)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", NotGeoreferencedWarning)  # plain PNG, bounds go in map.html
        with rasterio.open(path, "w", driver="PNG", width=w, height=h, count=4, dtype="uint8") as f:
            f.write(rgba)
    path.with_suffix(".png.aux.xml").unlink(missing_ok=True)
    west, north = tr.c, tr.f
    east, south = west + tr.a * w, north + tr.e * h
    return [[south, west], [north, east]]


TEMPLATE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>crownscout run</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<style>html,body,#map{height:100%;margin:0}.lbl{font:12px sans-serif}</style>
</head><body><div id="map"></div><script>
const D = __DATA__;
const map = L.map('map');
const topo = L.tileLayer('https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png', {maxZoom: 17, attribution: '&copy; OpenTopoMap, OSM'}).addTo(map);
const sat = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', {maxZoom: 19, attribution: 'Esri'});
const ov = {};
for (const [sp, o] of Object.entries(D.overlays)) ov['Score: ' + sp] = L.imageOverlay(o.png, o.bounds, {opacity: 0.7});
ov['Score: deer'].addTo(map);
const outline = L.geoJSON(D.layers.crown_cluster_outline, {style: {color: '#2a7', weight: 2, fill: false}}).addTo(map);
ov['Crown cluster'] = outline;
ov['Access roads'] = L.geoJSON(D.layers.access, {style: {color: '#06f', weight: 3}}).addTo(map);
ov['All roads'] = L.geoJSON(D.layers.roads, {style: {color: '#666', weight: 1, dashArray: '3'}});
if (D.layers.routes) ov['Deer travel routes'] = L.geoJSON(D.layers.routes, {style: {color: '#a0a', weight: 2, opacity: 0.6}});
const spots = L.geoJSON(D.layers.spots, {
  pointToLayer: (f, ll) => L.circleMarker(ll, {radius: 7, color: '#000', weight: 1, fillOpacity: 0.9,
      fillColor: f.properties.species === 'deer' ? '#c60' : '#222'})
      .bindTooltip(f.properties.id, {permanent: true, direction: 'right', className: 'lbl'}),
  onEachFeature: (f, l) => { const p = f.properties; l.bindPopup(
      `<b>${p.id}</b> ${p.tier || ''}<br>score ${p.score}<br>access ${p.access_m} m, haul ${p.haul_m} m` +
      `<br>slope ${p.slope_deg}&deg;, canopy ${p.canopy_height_m} m<br>${f.geometry.coordinates[1]}, ${f.geometry.coordinates[0]}`); }
}).addTo(map);
ov['Spots'] = spots;
L.control.layers({'Topo': topo, 'Satellite': sat}, ov, {collapsed: false}).addTo(map);
map.fitBounds(outline.getBounds());
</script></body></html>
"""


def write(out: Path, grid: Grid, layers: dict, scores: dict[str, np.ndarray], spots: dict) -> str:
    overlays = {}
    for sp, arr in scores.items():
        png = f"score_{sp}.png"
        overlays[sp] = {"png": png, "bounds": _overlay(out / png, arr, grid)}
    data = {
        "overlays": overlays,
        "layers": {k: layers[k] for k in ("crown_cluster_outline", "access", "roads", "spots", "routes") if k in layers},
    }
    (out / "map.html").write_text(TEMPLATE.replace("__DATA__", json.dumps(data)))
    return "map.html"
