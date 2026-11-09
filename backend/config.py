"""
Central configuration for LiDAR Studio.

Everything that a deployment might want to change lives here and can be
overridden with an environment variable (see .env.example).
"""

from __future__ import annotations

import os
from pathlib import Path

# ── PROJ/GDAL data-path hygiene (must run before rasterio is imported) ─────────
# rasterio's pip wheel bundles a *newer* PROJ than the conda GDAL/PDAL stack.
# A conda-activated shell exports PROJ_DATA / GDAL_DATA pointing at conda's
# older proj.db (layout v2), and rasterio's PROJ rejects it with
# "DATABASE.LAYOUT.VERSION.MINOR = 2 whereas a number >= 6 is expected",
# breaking every CRS lookup (e.g. the NAIP download). Dropping these lets each
# library fall back to its own matching data dir — verified that rasterio,
# osgeo GDAL (incl. Warp/writers.gdal), pdal and pyproj all still resolve CRSs.
# This process's children (the workers) inherit the cleaned environment too.
_proj_override = os.environ.get('LIDAR_PROJ_DATA')
if _proj_override:
    # The production image has a coherent conda stack. Set GDAL's context
    # explicitly: its default search through an empty user directory can fail
    # even when the subsequent conda directory contains a readable proj.db.
    os.environ['PROJ_DATA'] = _proj_override
    os.environ['PROJ_LIB'] = _proj_override
    from osgeo import osr
    osr.SetPROJSearchPaths([_proj_override])
else:
    for _stale in ('PROJ_DATA', 'PROJ_LIB', 'GDAL_DATA'):
        os.environ.pop(_stale, None)


def _env_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


# ── Paths ──────────────────────────────────────────────────────────────────────
BASE_DIR     = Path(__file__).resolve().parent.parent
# LIDAR_STUDIO_DATA may use ~ or $VARS so a single .env works on any machine
# (e.g. "~/lidar-studio-data" → each user's own home). Unset → project-local
# "data/". Kept out of a Dropbox-synced repo on purpose: Dropbox's sync races
# with the app's atomic status writes and can corrupt job directories.
_data_env    = os.environ.get("LIDAR_STUDIO_DATA", "").strip()
DATA_DIR     = (Path(os.path.expanduser(os.path.expandvars(_data_env)))
                if _data_env else BASE_DIR / "data").resolve()
JOBS_DIR     = DATA_DIR / "jobs"
CACHE_DIR    = DATA_DIR / "cache"
EPT_CACHE    = CACHE_DIR / "ept"
FRONTEND_DIR = BASE_DIR / "frontend"
VENDOR_DIR   = BASE_DIR / "vendor"
POTREE_DIR   = VENDOR_DIR / "potree-src"

for _d in (DATA_DIR, JOBS_DIR, CACHE_DIR, EPT_CACHE):
    _d.mkdir(parents=True, exist_ok=True)

# ── USGS 3DEP entwine (EPT) catalogue ─────────────────────────────────────────
# Same public S3 bucket that download_town_lidar.py reads from.  The boundary
# index is maintained by Hobu and lists every published EPT survey.
RESOURCES_PATH = CACHE_DIR / "resources.geojson"
RESOURCES_URL  = os.environ.get(
    "LIDAR_RESOURCES_URL",
    "https://raw.githubusercontent.com/hobuinc/usgs-lidar/master/boundaries/resources.geojson",
)
EPT_BASE_URL = "https://s3-us-west-2.amazonaws.com/usgs-lidar-public"

# ── Frontend ───────────────────────────────────────────────────────────────────
MAPBOX_TOKEN = os.environ.get("MAPBOX_TOKEN", "").strip()
MAP_CENTER   = (_env_float("MAP_CENTER_LON", -75.1652),
                _env_float("MAP_CENTER_LAT", 39.9526))     # Philadelphia
MAP_ZOOM     = _env_float("MAP_ZOOM", 15.0)

# ── Download behaviour ─────────────────────────────────────────────────────────
# EPT `resolution` is roughly "closest spacing between returned points", in the
# EPT's own CRS units (metres).  Smaller = more points = slower + more RAM.
DETAIL_LEVELS = {
    "overview": 4.0,
    "standard": 1.0,
    "high":     0.35,
    "full":     0.0,       # 0 => no octree cutoff, every point in the bounds
}
DEFAULT_DETAIL = os.environ.get("LIDAR_DEFAULT_DETAIL", "high")

TILE_M          = _env_int("LIDAR_TILE_M", 1000)   # EPT is fetched one tile at a time
TILE_BUFFER_M   = _env_int("LIDAR_TILE_BUFFER_M", 25)
EPT_THREADS     = _env_int("LIDAR_EPT_THREADS", 4)
S3_THROTTLE_S   = _env_float("LIDAR_S3_THROTTLE_S", 1.5)  # pause before each S3 fetch

# ── Guard rails ────────────────────────────────────────────────────────────────
MAX_AREA_KM2    = _env_float("LIDAR_MAX_AREA_KM2", 25.0)
MAX_EST_POINTS  = _env_int("LIDAR_MAX_EST_POINTS", 120_000_000)
MAX_CONCURRENT_JOBS = _env_int("LIDAR_MAX_CONCURRENT_JOBS", 2)

# Datum alignment. USGS 3DEP EPT carries NAD83(2011) coordinate values
# tagged as WGS84/3857, so it sits ~1 m off web basemaps (Google/Bing/
# Mapbox). When true, downloads apply the NAD83→WGS84 shift so the cloud
# (and every DSM/mesh derived from it) registers to web imagery.
WGS84_ALIGN = os.environ.get("LIDAR_WGS84_ALIGN", "1").lower() not in ("0","false","no")

# ── Surface reconstruction ─────────────────────────────────────────────────────
# Two methods: "dsm" (gridded 2.5D heightfield — sharp, fast, default) and
# "poisson" (true-3D watertight — smoother, can wrap overhangs, slower).
DEFAULT_SURFACE_METHOD = os.environ.get("LIDAR_SURFACE_METHOD", "dsm").lower()
# For "dsm": target grid cell size in metres. For "poisson": normal/decimation
# spacing. Smaller = finer, both capped by SURFACE_MAX_VERTICES. 0.3 m matches
# the ~0.3 m native spacing of USGS "high" data, so the mesh keeps real detail.
SURFACE_SAMPLE_M      = _env_float("LIDAR_SURFACE_SAMPLE_M", 0.3)
SURFACE_MAX_VERTICES  = _env_int("LIDAR_SURFACE_MAX_VERTICES", 4_500_000)
# LOD building reconstruction (LiDAR-only footprint extraction).
LOD_MIN_HEIGHT        = _env_float("LIDAR_LOD_MIN_HEIGHT", 2.5)   # m above ground
LOD_ROUGHNESS         = _env_float("LIDAR_LOD_ROUGHNESS", 2.2)    # roof smoothness gate
LOD_MIN_AREA          = _env_float("LIDAR_LOD_MIN_AREA", 20.0)    # smallest building (m²)
LOD_DSM_RES           = _env_float("LIDAR_LOD_DSM_RES", 0.3)      # roof raster cell (m)
LOD_ROOF_RES          = _env_float("LIDAR_LOD_ROOF_RES", 0.5)     # roof mesh grid (m)
LOD_SIMPLIFY_TOL      = _env_float("LIDAR_LOD_SIMPLIFY_TOL", 1.0) # footprint straighten (m)
# Poisson octree depth (each step ~4× the triangles); auto-lowered for big areas.
POISSON_DEPTH         = _env_int("LIDAR_POISSON_DEPTH", 9)
POISSON_MIN_DEPTH     = _env_int("LIDAR_POISSON_MIN_DEPTH", 7)
POISSON_NORMAL_KNN    = _env_int("LIDAR_POISSON_NORMAL_KNN", 16)
# City3D per-building point cap — larger clouds are non-buildings that
# hang its SCIP optimisation (a stadium bowl, a huge complex).
CITY3D_MAX_POINTS     = _env_int("LIDAR_CITY3D_MAX_POINTS", 50_000)
CITY3D_TIMEOUT_S      = _env_int("LIDAR_CITY3D_TIMEOUT_S", 45)  # per-building SCIP cap
# Per-cell statistic for the DSM. "max" takes the highest return in each cell
# (true roof/canopy tops, crisp vertical walls — best for buildings). "idw"
# interpolates (smoother ground, but melts building edges). "mean"/"min" also.
SURFACE_DSM_STAT      = os.environ.get("LIDAR_SURFACE_DSM_STAT", "max").lower()
# Median-filter window (cells) applied to the DSM before meshing. Even a small
# window erodes real surface detail, so keep it light: 2 removes the worst
# stray-return spikes while preserving the actual structure surface; 1 (or 0)
# does no smoothing at all (maximum fidelity, some noise). Interior-hole filling
# runs regardless — it's structural, not smoothing.
SURFACE_MEDIAN        = _env_int("LIDAR_SURFACE_MEDIAN", 2)
# After meshing, collapse the raster's staircase facets into flat planes with
# straight edges via quadric edge-collapse simplification (needs trimesh +
# fast-simplification). Target face reduction 0-1; 0 disables. This both
# regularises building edges and shrinks the (un-streamed) mesh file a lot.
SURFACE_SIMPLIFY      = _env_float("LIDAR_SURFACE_SIMPLIFY", 0.9)
# The mesh is downloaded whole by the browser — unlike the COPC, there is no
# level-of-detail streaming for it — so vertices are capped and the cell size
# widened for large areas.  Draw a smaller rectangle if you want a finer surface.

# ── Output file names inside a job directory ───────────────────────────────────
F_COPC    = "points.copc.laz"     # served to Potree (HTTP range reads)
F_LAZ     = "points.laz"          # plain LAZ 1.2 download
F_SURFACE = "surface.ply"         # legacy single-surface name (still readable)
F_GLB     = "surface.glb"

# Surfaces are saved per method so several can coexist per download.
SURFACE_METHODS = ("dsm", "lod2", "lod1", "poisson", "city3d")


def surface_files(method: str) -> tuple[str, str]:
    """(ply, glb) filenames for a method, e.g. surface_dsm.ply / surface_dsm.glb."""
    return f"surface_{method}.ply", f"surface_{method}.glb"

# The "dsm" method rasterises the point cloud to a grid before triangulating
# it (build_surface() in worker.py); that grid is a real georeferenced
# GeoTIFF and is kept (instead of deleted as a mesh-building intermediate)
# so it can be downloaded straight from the viewer.
F_DSM_GRID_TIF = "surface_dsm_grid.tif"

# ── NAIP imagery ───────────────────────────────────────────────────────────────
F_NAIP_TIF          = "naip_rgb.tif"       # clipped RGB GeoTIFF (same CRS as points)
F_NAIP_PNG          = "naip_rgb.png"       # 8-bit web preview for viewer texture
F_NAIP_META         = "naip_meta.json"     # bounds, CRS, dimensions
F_NAIP_STATUS       = "naip_status.json"   # download progress
F_NAIP_PAINT_STATUS = "naip_paint_status.json"  # point-painting progress
F_NAIP_COPC         = "points.naip.copc.laz"    # NAIP-colorized COPC for Potree

F_META    = "meta.json"
F_STATUS  = "status.json"
F_JOB     = "job.json"
F_LOG     = "log.txt"
F_CANCEL  = "CANCEL"
F_OSM_META   = "osm_meta.json"      # OSM vector download metadata
F_OSM_STATUS = "osm_status.json"    # OSM download progress
F_OSM_ZIP    = "osm_vectors.zip"    # bundle: roads/polygons geojson + shapefiles
F_SURFACE_REQ    = "surface_request.json"   # requested surface method + options
F_SURFACE_STATUS = "surface_status.json"    # progress of the surface build
