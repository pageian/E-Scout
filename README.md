# E-Scout / crownscout

Deer and bear habitat scouting for Nova Scotia, built from free provincial GIS
data. Give it a point (it finds the surrounding block of Crown parcels), a point
and a radius, or a polygon you drew (Crown or private land). It pulls the layers,
scores the ground for deer and bear, and writes a run directory with ranked
spots, rasters and a map.

Roadmap and design discussion live in the GitHub issues (#1 pipeline, #2 run
format, #3 backend, #4 Flutter client).

## Install

Python 3.11+.

```bash
pip install -r requirements.txt
pip install -e .
```

## Run

```bash
crownscout run --point 44.874363,-64.212509 \
    --access-road-near 44.874363,-64.212509 \
    --only-access route:14
```

| option | meaning |
|---|---|
| `--point LAT,LON` | a point on (or within 500 m of) Crown land; the study area is the Crown block around it |
| `--radius-m M` | with `--point`: a circle of this radius instead of the Crown block (works on private land) |
| `--polygon FILE` | GeoJSON file with one Polygon (coordinates are **lon,lat**): that polygon is the study area, Crown or private. Use instead of `--point`. A MultiPolygon keeps its largest part and says so in the manifest. |
| `--access-road-near LAT,LON` | the road nearest this point counts as access, grown along connected segments of the same class/name. Repeatable. |
| `--only-access SEL` | access selector, repeatable: `near:LAT,LON`, `route:N` (numbered highway), `class:XX` (NSRN road class, e.g. `DW` dry-weather resource road) |
| `--scoring FILE` | scoring override TOML (else `$CROWNSCOUT_SCORING`) |
| `--cache-dir DIR` | shared download cache (else `$CROWNSCOUT_CACHE`, else `./cache`) |
| `--out DIR` | where run directories go (default `./runs`) |
| `--run-id NAME` | run directory name (default timestamp + point) |
| `--refresh` | re-fetch NS vector layers instead of using cached copies |
| `--no-map` | skip `map.html` |

Give exactly one of `--point` or `--polygon`. Polygon and radius areas are limited to `area.max_hectares`
(20,000 ha by default) and `area.max_extent_m` (the study area's bounding box may be at most 20 km across by default, since a long thin shape needs as much LiDAR as its bounding box; the analysis grid adds a 2 km buffer on every side), and must lie in Nova Scotia. They contain no Crown parcels, so the `crown_cluster` layer is empty.

Set `CROWNSCOUT_DDS_KEY` to use a different NSGI LiDAR download key than the built-in one.

If no access option is given, every NSRN road except tracks and driveways counts as access.

Output format: [docs/run-format.md](docs/run-format.md). Open `runs/<id>/map.html` in a browser for a quick look.

LiDAR was flown in different years in different places, so each map sheet uses the newest year that has both a DEM and a CHM (`lidar.year` in the config forces one year; the years used are in the manifest).

The first run in an area downloads LiDAR: roughly 200–250 MB per 1:10k map sheet per product (DEM and CHM).
Later runs in the same area reuse the cache.

## Data sources

| layer | source |
|---|---|
| Crown Land parcels | NS open data, Socrata dataset `3nka-59nz` (data.novascotia.ca) |
| Roads (NSRN roads + highways) | `nsgiwa.novascotia.ca` ArcGIS, `TRNS/TRNS_NSRN_Roads_UT83` layers 7, 6 |
| Forest inventory stands | `nsgiwa.novascotia.ca`, `FOR/FOR_Forest_UT83` layer 0 |
| Water (lines + lakes/swamps) | `nsgiwa.novascotia.ca`, `WTR/WTR_NSHN_UT83` layers 11, 16 |
| LiDAR tile index | `nsgiwa.novascotia.ca`, `ELEV/ELEV_LIDAR_ELEVATION_UT83` layer 3 |
| LiDAR DEM + CHM (2016–2019 depending on location, 1 m) | NSGI DDS `WSF_DDS/DDS.svc/DownloadFileByReference` (dataset 100 = DEM, 98 = CHM) |
| Cut years | Hansen Global Forest Change v1.12 loss year (2001–2024), Google Cloud Storage |

## Scoring

Scoring lives in config, not code: [`crownscout/scoring_default.toml`](crownscout/scoring_default.toml).
Point `CROWNSCOUT_SCORING` (or `--scoring`) at a TOML file to override any value;
it is deep-merged over the defaults, so it only needs the keys you change. The
merged config is saved in each run's manifest.

Each species score is `100 × Σ(weight × factor) / Σ(weight)`, where each factor
is 0–1 per 5 m cell. A factor can instead be a **bonus**: `bonus × factor` points are added on top (score capped at 100)
and it is outside the weight sum, so a feature that few cells have (the funnel) lifts the cells that have it without
lowering the rest. Factor types: stand softwood fraction, **cover** (dense softwood within 150 m, or failing that closed forest within 100 m: `max(Cd, 0.6 × clip(Cg / 0.7))`; deer use this instead of the plain softwood fraction; an override file that still sets `deer.factors.softwood_cover` now adds that factor next to `cover`), stand species
fraction (mast: red oak, beech), LiDAR canopy cover, distance to recent cuts,
slope, distance to water, and (deer) a terrain **funnel** from the LiDAR DEM: rims at the edge of steep
ground, draw heads, points, benches, saddles and gaps between two lakes (`crownscout/terrain.py`, each part
weighted by its `w_*` value in the config), and **travel** (`crownscout/travel.py`): least-cost
routes from bedding (dense softwood around the cell, on gentle ground) to food (recent cuts, mast stands), traced from a
bedding point every 100 m; cells many routes share score as travel corridors. The routes are also written to
`layers/routes.geojson`. It is a model of terrain and cover, not observed deer movement. **The default weights are a first draft and are not
field-validated.**

Rules (defaults):

- **Deer tier 1:** score ≥ 55 within 500 m of access.
- **Deer tier 2:** score ≥ 70 at least 1.5 km from access.
- Spots between 500 m and 1.5 km (score ≥ 55) are labelled **between tiers**.
- **Bear:** hard cutoff at 800 m of flat-equivalent haul from access. Haul distance is
  walking distance where each degree of slope above 6° adds 0.25× cost per metre.
- **Top 5 spots per species, at least 350 m apart**, inside the Crown cluster.
- **Deer ordering:** tier 1 first, then between tiers, then tier 2; best score first within each tier
  (`deer.rank = "tier_order"`, `deer.tier_order`). Set `deer.rank = "score"` to rank by score regardless of tier.

Distances to access are straight-line for deer tiers and slope-weighted for bear haul.

## Known caveats

- **Forest inventory is old.** Species and crown closure are photo-interpreted, mostly from ~2012 imagery. Anything cut or regrown since is wrong in the inventory.
- **LiDAR is from 2016–2019**, depending on where. Canopy height doesn't reflect harvests after the flight; the years used are in each run's manifest.
- **Roads may miss new harvest roads.** The NS Road Network lags behind new resource roads, so real access can be closer than the tool thinks, which shifts tiers and bear haul.
- Hansen loss is 30 m satellite detection. It catches clearcuts, often misses partial cuts and thinning.
- Crown Land boundaries are approximate. Confirm on the ground and check current hunting regulations.

## Tests

```bash
python -m pytest -q
```
