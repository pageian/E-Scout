# Run format (v1)

A run is one directory. The map (and later the backend and Claude) read from
this directory and nothing else. Raw downloads live in the shared cache, never
in a run.

```
runs/<run-id>/
  manifest.json        inputs, cluster, access, grid, scoring config used, cache entries used, caveats
  spots.json           {"deer": [...], "bear": [...]}  ranked spots with per-factor breakdown
  layers/*.geojson     vectors, EPSG:4326 (RFC 7946); `routes` (deer bedding-to-food lines, shown in `map.html` as an off-by-default layer) is there when a travel factor is configured
  rasters/*.tif        EPSG:2961 GeoTIFF (deflate, 256 px tiles), one band
  map.html             static Leaflet view (convenience, optional)
  score_*.png          overlays used by map.html
```

## CRS
- Analysis and rasters: **EPSG:2961**, NAD83(CSRS) / UTM 20N, the CRS every NS GIS service publishes in.
- GeoJSON layers and all lat/lon in JSON: **EPSG:4326**.

## manifest.json
| key | meaning |
|---|---|
| `format_version` | `1` |
| `inputs.point` | `--point` as given; `null` for a polygon run |
| `inputs.radius_m` | `--radius-m` as given, else `null` |
| `study_area` | `kind` (`crown`, `polygon` or `radius`), `hectares`, `note` (e.g. a MultiPolygon part was dropped), `centroid`, and the `geometry` (GeoJSON, EPSG:4326) |
| `inputs.access_selectors` | `near:LAT,LON`, `route:N`, `class:XX`; empty = default road set |
| `cluster` | parcel count, hectares (clipped to search radius), PGPI ids, how far the point was snapped. Zero parcels for a polygon or radius run |
| `access` | what each selector matched |
| `grid` | CRS, resolution, bounds, size |
| `lidar` | `requested_year` (null = automatic), `acquisitions` (the map sheet, year and project used for each sheet), `skipped_sheets` (sheets left out because they had no DEM + CHM pair, with the reason; each leaves a hole in the rasters) and `study_area_gap_fraction` (share of the study area with no DEM; also added to `caveats` when above 0) |
| `scoring.config` | the full, merged scoring config used; `override_file` if one was applied |
| `sources` | every cache entry the run used: kind, path (relative to `cache_root`), source URL, `fetched_at`, cache hit or not |
| `layers`, `rasters` | name → relative path |
| `caveats` | data limitations to show next to results |

## spots.json
Each spot:
```json
{
  "id": "D1", "species": "deer", "tier": "tier1",
  "lat": 44.86674, "lon": -64.20848, "score": 71.2,
  "access_m": 310, "haul_m": 420, "slope_deg": 6.1, "canopy_height_m": 11.4, "canopy_frac": 0.62,
  "elevation_m": 182.3, "water_m": 140, "loss_year": null,
  "factors": {"cut_edge": {"value": 0.8, "weight": 25, "points": 20.0}, "...": {}}
}
```
A bonus factor shows `bonus` (its maximum points) instead of `weight`. `points` is the factor's contribution to the 0–100 score, so the factor
points add up to `score` within rounding (each is rounded to 0.1), except for a cell whose score hit the cap of 100. Deer spots carry `tier`: `tier1`, `tier2` or `between`.

## Layers
`crown_cluster` (parcels; empty for polygon and radius runs), `crown_cluster_outline` (the outline of the study area, whatever its kind), `access`, `roads`, `forest_stands`, `spots`, and `routes` (deer bedding-to-food lines, only when a travel factor is configured).

## Rasters
`dem`, `chm`, `canopy_frac`, `slope_deg`, `loss_year` (calendar year, 0 = none),
`access_dist`, `haul_dist` (flat-equivalent metres), `water_dist`,
`score_deer`, `score_bear`, and `factor_<species>_<name>` (0–1) for every factor.
The factor rasters are kept so any point, not only the top spots, can be explained without re-running.

## Cache
```
cache/
  lidar/{dem,chm}/<sheet>_<project>.tif     immutable, never refreshed
  hansen/<version>/<tile>/<window-key>.tif  immutable
  ns/<layer>/<extent-key>.geojson           NS vector layers; .meta.json holds fetched_at
```
`--refresh` re-fetches the NS vector layers (they change); LiDAR and Hansen are never re-downloaded.
Location: `--cache-dir`, else `$CROWNSCOUT_CACHE`, else `./cache`.
