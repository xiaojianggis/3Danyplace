"""
Job worker — runs as its own process: `python -m backend.worker <job_id>`.

Pipeline, in order:

  1. pick a local UTM CRS for the rectangle the user drew
  2. tile the rectangle (EPT reads are memory-hungry; one tile at a time)
  3. per tile: readers.ept -> denoise -> reproject to UTM -> crop -> LAZ
  4. merge the tiles into points.laz, then rewrite as points.copc.laz
     (COPC is what Potree streams over HTTP range requests)
  5. optional: decimate + Delaunay -> surface.ply, the solid surface mesh

Steps 1-3 are the approach from download_town_lidar.py — EPT bounds in the
survey's own CRS, PDAL reprojection to UTM, a throttle between S3 fetches, and
an explicit del + gc after every tile so PDAL's C++ buffers are released.
"""

from __future__ import annotations

import gc
import json
import math
import signal
import sys
import time
import traceback
from pathlib import Path

import pdal
from pyproj import Transformer
from pyproj.aoi import AreaOfInterest
from pyproj.database import query_utm_crs_info
from shapely.geometry import box
from shapely.ops import transform as shp_transform

from . import config, jobs, patches


class Cancelled(Exception):
    pass


# ─────────────────────────────────────────────────────────────────────────────
# Status / logging
# ─────────────────────────────────────────────────────────────────────────────
class Reporter:
    def __init__(self, job_dir: Path, job_id: str,
                 status_file: str = config.F_STATUS):
        self.dir = job_dir
        self.id = job_id
        self.status_file = status_file
        self._pid = None

    def log(self, msg: str) -> None:
        jobs.append_log(self.dir, msg)
        print(msg, flush=True)

    def update(self, **fields) -> None:
        st = jobs.read_json(self.dir / self.status_file, {}) or {}
        st.update(fields)
        st["id"] = self.id
        st["updated"] = time.time()
        jobs.write_json(self.dir / self.status_file, st)

    def step(self, step: str, progress: float, message: str) -> None:
        self.update(step=step, progress=round(progress, 4), message=message)
        self.log(message)

    def check_cancel(self) -> None:
        if (self.dir / config.F_CANCEL).exists():
            raise Cancelled()


# ─────────────────────────────────────────────────────────────────────────────
# Geometry helpers
# ─────────────────────────────────────────────────────────────────────────────
def utm_epsg_for(lon: float, lat: float) -> int:
    """WGS 84 / UTM zone containing this point."""
    infos = query_utm_crs_info(
        datum_name="WGS 84",
        area_of_interest=AreaOfInterest(lon, lat, lon, lat),
    )
    if not infos:
        raise RuntimeError(f"no UTM zone for lon={lon} lat={lat}")
    return int(infos[0].code)


def reproject(geom, src_epsg: int, dst_epsg: int):
    tr = Transformer.from_crs(src_epsg, dst_epsg, always_xy=True)
    return shp_transform(tr.transform, geom)


def bounds_in(src_epsg: int, dst_epsg: int, minx, miny, maxx, maxy) -> tuple:
    """Reproject a bounding box, densifying the edges.

    Densification matters: a UTM square is a curved quadrilateral in Web
    Mercator, so transforming only two corners (as a naive conversion does)
    can clip a sliver off the north or south edge of a tile.
    """
    tr = Transformer.from_crs(src_epsg, dst_epsg, always_xy=True)
    return tr.transform_bounds(minx, miny, maxx, maxy, densify_pts=21)


def tile_grid(minx, miny, maxx, maxy, tile_m: int) -> list[tuple]:
    """Cover [minx,maxx]x[miny,maxy] with at most tile_m-sized tiles."""
    nx = max(1, math.ceil((maxx - minx) / tile_m))
    ny = max(1, math.ceil((maxy - miny) / tile_m))
    dx = (maxx - minx) / nx
    dy = (maxy - miny) / ny
    return [
        (minx + i * dx, miny + j * dy, minx + (i + 1) * dx, miny + (j + 1) * dy)
        for i in range(nx) for j in range(ny)
    ]


# ─────────────────────────────────────────────────────────────────────────────
# PDAL stages
# ─────────────────────────────────────────────────────────────────────────────
NOISE_LIMITS = "Classification![7:7],Classification![18:18]"


def wgs84_datum_shift(lon: float, lat: float) -> tuple[float, float]:
    """NAD83(2011) → WGS84(G2139) horizontal shift in metres (east, north) at
    (lon, lat).

    USGS 3DEP data is NAD83(2011), but the public Entwine EPT tags it as
    EPSG:3857 (WGS84) without applying the datum shift — so it lands ~1 m off
    web basemaps (Google/Bing/Mapbox, which are true WGS84/ITRF). Adding this
    shift re-registers the cloud to WGS84. It varies slowly (mm/km), so one
    value at the AOI centre is accurate to well under a centimetre across a tile.
    """
    tr = Transformer.from_crs("EPSG:6318", "EPSG:9755", always_xy=True)
    lon2, lat2 = tr.transform(lon, lat)
    dx = (lon2 - lon) * 111320.0 * math.cos(math.radians(lat))
    dy = (lat2 - lat) * 110540.0
    return dx, dy


def tile_pipeline(surveys: list[dict], bounds_src: tuple, out_laz: str,
                  utm_epsg: int, crop_wkt: str, resolution: float,
                  denoise: bool, dataformat_id: int, threads: int,
                  datum_shift: tuple[float, float] | None = None) -> str:
    """EPT -> (denoise) -> reproject to UTM -> (datum shift) -> crop -> LAZ."""
    xmin, ymin, xmax, ymax = bounds_src
    stages: list[dict] = []
    for s in surveys:
        stage = {
            "type":       "readers.ept",
            "filename":   s["url"],
            "bounds":     f"([{xmin},{xmax}],[{ymin},{ymax}])",
            "threads":    threads,
        }
        # resolution 0 means "give me every point"; PDAL wants the key omitted.
        if resolution > 0:
            stage["resolution"] = resolution
        stages.append(stage)

    if len(stages) > 1:
        stages.append({"type": "filters.merge"})
    if denoise:
        stages.append({"type": "filters.range", "limits": NOISE_LIMITS})

    # Every survey in a job shares one source CRS (enforced in run()).
    stages.append({"type": "filters.reprojection",
                   "in_srs": f"EPSG:{surveys[0]['srs_epsg']}",
                   "out_srs": f"EPSG:{utm_epsg}"})
    # NAD83→WGS84 re-registration (before the crop, so the drawn WGS84 rectangle
    # still clips the same ground once the points are moved into WGS84).
    if datum_shift and (datum_shift[0] or datum_shift[1]):
        dx, dy = datum_shift
        stages.append({"type": "filters.transformation",
                       "matrix": f"1 0 0 {dx}  0 1 0 {dy}  0 0 1 0  0 0 0 1"})
    stages.append({"type": "filters.crop", "polygon": crop_wkt})
    stages.append({"type": "writers.las", "filename": out_laz,
                   "compression": "true", "minor_version": "2",
                   "dataformat_id": str(dataformat_id),
                   "a_srs": f"EPSG:{utm_epsg}"})
    return json.dumps({"pipeline": stages})


def run_tile(pipeline_json: str, out_laz: Path) -> tuple[str, int]:
    """Execute one tile. Returns (status, point_count)."""
    if out_laz.exists():
        return "cached", 0
    pipe = None
    try:
        pipe = pdal.Pipeline(pipeline_json)
        count = pipe.execute()
        if count == 0:
            out_laz.unlink(missing_ok=True)
            return "empty", 0
        return "ok", count
    except RuntimeError as e:
        out_laz.unlink(missing_ok=True)
        # An EPT read that misses the survey entirely raises rather than
        # returning zero points; that is an empty tile, not a failure.
        if "no points" in str(e).lower() or "not found" in str(e).lower():
            return "empty", 0
        raise
    finally:
        del pipe
        gc.collect()


def quickinfo(path: Path, reader: str) -> dict:
    p = pdal.Pipeline(json.dumps({"pipeline": [
        {"type": reader, "filename": str(path)}]}))
    qi = p.quickinfo
    return qi.get(reader, {}) or next(iter(qi.values()), {})


def z_percentiles(copc: Path, probs: tuple[float, ...],
                  resolution: float = 1.0, cap: int = 900_000) -> list[float] | None:
    """Robust elevation range, read from a decimated pass over the COPC.

    The raw min/max are useless for shading: even after dropping the noise
    classes a few returns sit tens of metres below ground or high in the sky,
    which flattens the whole colour ramp onto a couple of stops.

    The sample goes out through writers.text rather than pipeline.arrays on
    purpose — the NumPy-backed array interface needs python-pdal and NumPy to
    have been built against the same ABI, which is not true of every conda
    env.  A CSV of one column costs a fraction of a second and always works.
    COPC nodes stream coarsest-first, so `count` truncates to a spatially
    even sample rather than to one corner of the tile.

    The same noise-class + statistical-outlier filtering the mesh uses is
    applied here, so the returned max is the true highest *structure* (a spire,
    an antenna) and not a stray high return.  That matters because the caller
    uses this max as the top of the elevation range — clipping any lower would
    lop the tops off tall thin buildings.
    """
    tmp = copc.with_suffix(".zsample.csv")
    try:
        p = pdal.Pipeline(json.dumps({"pipeline": [
            {"type": "readers.copc", "filename": str(copc),
             "resolution": resolution, "count": cap},
            {"type": "filters.range", "limits": NOISE_LIMITS},
            {"type": "filters.outlier", "method": "statistical",
             "mean_k": 8, "multiplier": 2.5},
            {"type": "filters.range", "limits": NOISE_LIMITS},
            {"type": "writers.text", "filename": str(tmp), "format": "CSV",
             "order": "Z", "keep_unspecified": "false", "precision": 2},
        ]}))
        p.execute()
        del p
        gc.collect()

        with open(tmp) as f:
            next(f, None)                              # header
            zs = sorted(float(line) for line in f if line.strip())
    except Exception:                                  # noqa: BLE001
        return None
    finally:
        tmp.unlink(missing_ok=True)

    if len(zs) < 32:
        return None
    last = len(zs) - 1
    return [round(zs[min(last, max(0, int(round(pr / 100.0 * last))))], 2)
            for pr in probs]


NODATA = -9999.0


def _finalize_mesh(raw_ply: Path, ply: Path, glb: Path | None,
                   reduction: float, rep: Reporter) -> int:
    """Simplify the raw Delaunay mesh, then write the viewer PLY and the GLB.

    Quadric edge-collapse merges the DSM's staircase facets into flat planes
    with straight edges — a building wall stops being a corrugated ribbon of
    grid-sized steps and becomes a clean plane — and shrinks the file several
    fold. The PLY is Z-up (what the viewer loads); the GLB is rotated to the
    Y-up glTF convention so it opens upright in Blender / the drag-drop viewer.
    """
    import numpy as np
    import trimesh

    m = trimesh.load(str(raw_ply), process=False)
    n0 = len(m.vertices)
    if reduction and reduction > 0 and len(m.faces) > 5000:
        import fast_simplification
        v, f = fast_simplification.simplify(
            np.asarray(m.vertices, dtype=np.float64),
            np.asarray(m.faces, dtype=np.int64),
            target_reduction=float(reduction))
        m = trimesh.Trimesh(vertices=v, faces=f, process=False)
        rep.log(f"Regularised mesh edges: {n0:,} → {len(m.vertices):,} vertices "
                f"(quadric simplify {reduction:.0%}, straighter walls)")

    m.export(str(ply))                              # Z-up, for the viewer
    if glb is not None:
        gm = m.copy()
        gm.apply_transform(
            trimesh.transformations.rotation_matrix(-np.pi / 2, [1, 0, 0]))
        gm.export(str(glb))                         # Y-up glTF
    return len(m.vertices)


def _smooth_dsm(src_tif: Path, dst_tif: Path, size: int) -> bool:
    """Median-filter a DSM GeoTIFF in place-ish (src → dst).

    A median window flattens noisy roofs and erases isolated spikes (light
    poles, antenna returns) while keeping building edges crisp — exactly what
    turns the raw DSM's "bumpy roofs and dripping walls" into clean planes.

    Uses GDAL's raw ReadRaster/WriteRaster (byte buffers) rather than
    ReadAsArray, so it doesn't touch the gdal_array↔NumPy bridge that the
    env's NumPy 2.x / GDAL build can't import. NoData is filled from the
    nearest valid cell first so the filter near the data edge isn't dragged
    down toward the sentinel, then re-masked afterwards.
    """
    import numpy as np
    from osgeo import gdal
    from scipy import ndimage

    gdal.UseExceptions()
    ds = gdal.Open(str(src_tif))
    band = ds.GetRasterBand(1)
    xs, ys = ds.RasterXSize, ds.RasterYSize
    nod = band.GetNoDataValue()
    raw = np.frombuffer(
        band.ReadRaster(0, 0, xs, ys, buf_type=gdal.GDT_Float32),
        dtype=np.float32).reshape(ys, xs).copy()

    mask = (raw == nod) if nod is not None else np.zeros(raw.shape, bool)
    if mask.any():
        idx = ndimage.distance_transform_edt(
            mask, return_distances=False, return_indices=True)
        filled = raw[tuple(idx)]
    else:
        filled = raw
    # Median only if asked (size >= 2); it removes stray-return spikes, but even
    # a small window erodes real surface detail, so the default is light. Hole
    # filling below always runs — that's structural, not cosmetic.
    smoothed = (ndimage.median_filter(filled, size=size, mode="nearest")
                if size and size >= 2 else filled)

    # With the MAX statistic a roof cell that caught no return is nodata, so
    # naively restoring every nodata cell punches holes through the building.
    # Instead keep *only the exterior void* (the border outside the data) as
    # nodata; interior holes — gaps enclosed by roof/ground — stay filled, so
    # buildings come out solid. binary_fill_holes marks exactly the enclosed
    # ones as data.
    if mask.any():
        exterior = ~ndimage.binary_fill_holes(~mask)
        smoothed[exterior] = nod if nod is not None else NODATA
    else:
        exterior = np.zeros(smoothed.shape, bool)

    # Actual height range of the finished surface — used for the colour ramp so
    # it spans exactly ground → tallest structure (spire and all), no guessing.
    keep = smoothed[~exterior]
    zspan = (float(keep.min()), float(keep.max())) if keep.size else None

    out = gdal.GetDriverByName("GTiff").Create(
        str(dst_tif), xs, ys, 1, gdal.GDT_Float32)
    out.SetGeoTransform(ds.GetGeoTransform())
    out.SetProjection(ds.GetProjection())
    ob = out.GetRasterBand(1)
    if nod is not None:
        ob.SetNoDataValue(nod)
    ob.WriteRaster(0, 0, xs, ys, smoothed.astype(np.float32).tobytes())
    out.FlushCache()
    return zspan or True


# ─────────────────────────────────────────────────────────────────────────────
# Solid surface mesh (gridded DSM → triangles)
# ─────────────────────────────────────────────────────────────────────────────
def build_surface(copc: Path, ply: Path, origin: list[float],
                  z_keep: list[float] | None, bounds: dict, cell: float,
                  utm_epsg: int, rep: Reporter, glb: Path | None = None) -> dict:
    """Reconstruct a solid surface as a gridded DSM, then triangulate it.

    Delaunay straight over the raw returns fans every thin tall feature — a
    light pole, a stand railing — down to the ground as a spray of spikes.
    Rasterising to a regular DSM first gives each ground cell exactly one
    height, so those spikes collapse and small gaps fill; a median pass then
    flattens the remaining roof/ground noise, and triangulating the grid yields
    a clean two-triangles-per-cell surface.

    PDAL's writer/reader are C++, and the median pass uses GDAL byte buffers,
    so nothing here touches the env's NumPy/PDAL ABI mismatch:

      1. readers.copc → denoise → outlier → writers.gdal  (MAX DSM, GeoTIFF)
      2. median-filter the DSM (kill isolated spikes, keep edges)
      3. readers.gdal → drop nodata → shift to origin → delaunay → PLY (+ GLB)
    """
    ox, oy, oz = origin
    dsm = ply.with_suffix(".dsm.tif")
    dsm_sm = ply.with_suffix(".dsm_sm.tif")
    rep.step("surface", 0.86,
             f"Rasterising a {cell:.2f} m DSM for the surface model")

    # Pass 1 — points to a DSM using the MAX return per cell: each cell gets the
    # true highest surface (roof, canopy) straight from the cloud, so building
    # tops stay flat and walls stay vertical.  IDW was smooth but interpolated
    # every roof edge down to the ground — the "melting building" look.  A small
    # fallback window fills only tiny holes; big point-shadow gaps at building
    # faces stay nodata and become clean vertical wall triangles, not ramps.
    dsm_stages: list[dict] = [{"type": "readers.copc", "filename": str(copc)}]
    if z_keep:
        dsm_stages.append({"type": "filters.range",
                           "limits": f"Z[{z_keep[0]}:{z_keep[1]}]"})
    dsm_stages += [
        {"type": "filters.range", "limits": NOISE_LIMITS},
        {"type": "filters.outlier", "method": "statistical",
         "mean_k": 8, "multiplier": 2.5},
        # filters.outlier only *marks* stray returns as class 7; drop them here
        # or writers.gdal's max would still pick up the noise it just flagged
        # (that stray high return is exactly what puts a spike above the roofs).
        {"type": "filters.range", "limits": "Classification![7:7]"},
        {"type": "writers.gdal", "filename": str(dsm),
         "resolution": cell, "output_type": config.SURFACE_DSM_STAT,
         "window_size": 3, "nodata": NODATA},
    ]
    p = pdal.Pipeline(json.dumps({"pipeline": dsm_stages}))
    p.execute()
    del p
    gc.collect()

    # Pass 2 — fill interior holes (always) + optional light median.  This is
    # what makes buildings solid; it falls back to the raw DSM only if GDAL or
    # SciPy can't be imported, so a hiccup never sinks the whole surface.
    grid = dsm
    med = config.SURFACE_MEDIAN
    zspan = None
    rep.step("surface", 0.9,
             "Filling interior holes"
             + (f" + {med}-cell median" if med and med >= 2 else " (keeping full detail)"))
    try:
        res = _smooth_dsm(dsm, dsm_sm, med)
        if res:
            grid = dsm_sm
            if isinstance(res, tuple):
                zspan = res
    except Exception as ex:                           # noqa: BLE001
        rep.log(f"DSM post-process skipped ({str(ex)[:160]}) — using raw grid")

    # Pass 3 — DSM grid back to a mesh.  readers.gdal emits one point per cell
    # (nodata cells included), so a Z range drops the -9999 border before the
    # triangulation and the mesh doesn't get a floor at the nodata value.
    lo = z_keep[0] if z_keep else bounds.get("minz", NODATA + 1) - 1.0
    hi = z_keep[1] if z_keep else bounds.get("maxz", 0.0) + 1.0
    rep.step("surface", 0.93, "Triangulating the DSM into a solid surface")
    raw_ply = ply.with_suffix(".raw.ply")
    mesh_stages = [
        {"type": "readers.gdal", "filename": str(grid), "header": "Z"},
        {"type": "filters.range", "limits": f"Z[{lo}:{hi}]"},
        # Shift to a local origin so the PLY/GLB vertices stay small and
        # survive a float32 round-trip; the viewer puts it back at `origin`.
        {"type": "filters.transformation",
         "matrix": f"1 0 0 {-ox}  0 1 0 {-oy}  0 0 1 {-oz}  0 0 0 1"},
        {"type": "filters.delaunay"},
        {"type": "writers.ply", "filename": str(raw_ply),
         "faces": True, "storage_mode": "little endian", "dims": "X,Y,Z"},
    ]
    p = pdal.Pipeline(json.dumps({"pipeline": mesh_stages}))
    p.execute()
    del p
    gc.collect()

    # Simplify (regularise edges) + write viewer PLY and GLB.  If trimesh /
    # fast-simplification aren't importable, fall back to the raw PDAL mesh and
    # a plain PDAL GLB, so the surface is always produced.
    rep.step("surface", 0.96, "Regularising edges and writing the model")
    try:
        _finalize_mesh(raw_ply, ply, glb, config.SURFACE_SIMPLIFY, rep)
    except Exception as ex:                           # noqa: BLE001
        rep.log(f"Mesh simplification unavailable ({str(ex)[:140]}) — "
                f"writing the un-simplified mesh")
        raw_ply.replace(ply)
        if glb is not None:
            p = pdal.Pipeline(json.dumps({"pipeline": [
                {"type": "readers.ply", "filename": str(ply)},
                {"type": "writers.gltf", "filename": str(glb)}]}))
            p.execute()
            del p
            gc.collect()
    finally:
        raw_ply.unlink(missing_ok=True)

    # Keep the final DSM grid (whichever pass produced it — raw or
    # median-smoothed) as a downloadable GeoTIFF; drop the other intermediate
    # raster plus GDAL's .aux.xml stats sidecars for both original names.
    dsm_grid_tif = ply.parent / config.F_DSM_GRID_TIF
    grid.replace(dsm_grid_tif)
    for f in (dsm, dsm_sm):
        f.unlink(missing_ok=True)
        f.with_suffix(f.suffix + ".aux.xml").unlink(missing_ok=True)

    result = {"file": ply.name, "origin": origin,
              "sample_m": cell, "method": "dsm",
              "median": config.SURFACE_MEDIAN,
              "z_range": list(zspan) if zspan else None,
              "bytes": ply.stat().st_size,
              "dsm_tif": dsm_grid_tif.name,
              "dsm_tif_bytes": dsm_grid_tif.stat().st_size}
    if glb is not None and glb.exists():
        result["glb"] = glb.name
        result["glb_bytes"] = glb.stat().st_size
    rep.log(f"Solid surface written ({ply.stat().st_size / 1e6:.1f} MB PLY"
            + (f" + {glb.stat().st_size / 1e6:.1f} MB GLB" if glb and glb.exists() else "")
            + f", {cell:.2f} m grid, {config.SURFACE_MEDIAN}-cell median)")
    return result


def build_surface_poisson(copc: Path, ply: Path, origin: list[float],
                          z_keep: list[float] | None, sample_m: float,
                          depth: int, rep: Reporter, glb: Path | None = None) -> dict:
    """Reconstruct a true-3D watertight surface with Poisson.

    Unlike the DSM this is not a heightfield — Poisson fits a smooth closed
    surface through oriented points, so it can wrap curved and (partially)
    overhanging structure a one-height-per-XY grid can't. The trade-offs are
    the usual ones: it rounds off sharp detail, can balloon outward where the
    data thins at the edges, and is markedly slower.

    Normals come first (`filters.normal`, forced upward so the surface faces
    the sky); `depth` is the octree depth — each step roughly quadruples the
    triangle count, so it is the main size/detail knob.
    """
    ox, oy, oz = origin
    rep.step("surface", 0.86, "Estimating point normals for Poisson")
    stages: list[dict] = [{"type": "readers.copc", "filename": str(copc)}]
    if z_keep:
        stages.append({"type": "filters.range",
                       "limits": f"Z[{z_keep[0]}:{z_keep[1]}]"})
    stages += [
        {"type": "filters.range", "limits": NOISE_LIMITS},
        {"type": "filters.outlier", "method": "statistical",
         "mean_k": 8, "multiplier": 2.5},
        {"type": "filters.range", "limits": "Classification![7:7]"},   # drop marked outliers
        # Thin the cloud so normal estimation and the octree solve stay quick;
        # Poisson interpolates, so it doesn't need every return.
        {"type": "filters.sample", "radius": max(sample_m, 0.4)},
        {"type": "filters.normal", "knn": config.POISSON_NORMAL_KNN,
         "always_up": True},
    ]
    rep.step("surface", 0.9,
             f"Solving Poisson surface (octree depth {depth}) — this is the slow one")
    stages += [
        {"type": "filters.poisson", "depth": depth},
        # Poisson runs in world coordinates; shift to the local origin only
        # after solving so the PLY/GLB vertices survive the float32 round-trip.
        {"type": "filters.transformation",
         "matrix": f"1 0 0 {-ox}  0 1 0 {-oy}  0 0 1 {-oz}  0 0 0 1"},
        {"type": "writers.ply", "filename": str(ply),
         "faces": True, "storage_mode": "little endian", "dims": "X,Y,Z"},
    ]
    if glb is not None:
        stages.append({"type": "writers.gltf", "filename": str(glb)})
    p = pdal.Pipeline(json.dumps({"pipeline": stages}))
    p.execute()
    del p
    gc.collect()

    result = {"file": ply.name, "origin": origin,
              "sample_m": sample_m, "method": "poisson", "depth": depth,
              "bytes": ply.stat().st_size}
    if glb is not None and glb.exists():
        result["glb"] = glb.name
        result["glb_bytes"] = glb.stat().st_size
    rep.log(f"Solid surface written ({ply.stat().st_size / 1e6:.1f} MB PLY"
            + (f" + {glb.stat().st_size / 1e6:.1f} MB GLB" if glb and glb.exists() else "")
            + f", Poisson depth {depth})")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Download job — fetch the LiDAR into a point cloud (no meshing)
# ─────────────────────────────────────────────────────────────────────────────
def run_download(job_dir: Path, req: dict, rep: Reporter) -> None:
    w, s, e, n = req["bbox"]
    detail     = req.get("detail", config.DEFAULT_DETAIL)
    resolution = config.DETAIL_LEVELS.get(detail, config.DETAIL_LEVELS["high"])
    denoise    = bool(req.get("denoise", True))
    want_laz   = bool(req.get("keep_plain_laz", True))
    wgs84_align = bool(req.get("wgs84_align", config.WGS84_ALIGN))

    rep.update(state="running")
    rep.step("prepare", 0.02, f"Preparing download — detail '{detail}' (EPT resolution {resolution} m)")

    # ── 1. Local metric CRS ────────────────────────────────────────────────
    utm_epsg = utm_epsg_for((w + e) / 2, (s + n) / 2)
    rect_4326 = box(w, s, e, n)
    rect_utm = reproject(rect_4326, 4326, utm_epsg)
    minx, miny, maxx, maxy = rect_utm.bounds
    area_km2 = rect_utm.area / 1e6
    rep.log(f"Rectangle {area_km2:.2f} km² → EPSG:{utm_epsg} "
            f"({maxx - minx:.0f} m × {maxy - miny:.0f} m)")

    # ── 1b. Datum alignment: USGS EPT ships NAD83 values tagged WGS84, so it
    # sits ~1 m off web basemaps. Re-register to true WGS84 unless opted out.
    datum_shift = (0.0, 0.0)
    if wgs84_align:
        datum_shift = wgs84_datum_shift((w + e) / 2, (s + n) / 2)
        rep.log(f"Datum alignment (NAD83→WGS84): shift "
                f"dx={datum_shift[0]:+.2f} m, dy={datum_shift[1]:+.2f} m "
                f"(so the cloud registers to Google/Bing/Mapbox)")

    # ── 2. Surveys ─────────────────────────────────────────────────────────
    names = req.get("surveys") or []
    if not names:
        raise RuntimeError("no survey selected")
    surveys = []
    for name in names:
        info = patches.ept_info(name, patches.ept_url(name))
        surveys.append({**info, "url": patches.ept_url(name)})
    src_epsgs = {s_["srs_epsg"] for s_ in surveys}
    if len(src_epsgs) > 1:
        raise RuntimeError(
            "selected surveys use different CRSs "
            f"({sorted(src_epsgs)}) — download them as separate jobs")

    has_rgb = all(s_["has_rgb"] for s_ in surveys)
    dataformat_id = 3 if has_rgb else 1     # 3 = xyz + gps time + RGB
    rep.log(f"Surveys: {', '.join(names)} "
            f"(source EPSG:{surveys[0]['srs_epsg']}, RGB={'yes' if has_rgb else 'no'})")

    # ── 3. Tiles ───────────────────────────────────────────────────────────
    work = job_dir / "tiles"
    work.mkdir(exist_ok=True)
    tiles = tile_grid(minx, miny, maxx, maxy, config.TILE_M)
    rep.step("download", 0.05, f"Downloading {len(tiles)} tile(s) from USGS 3DEP")

    crop_wkt = rect_utm.wkt
    buf = config.TILE_BUFFER_M
    tile_files: list[Path] = []
    total_points = 0
    t0 = time.time()

    for i, (tx0, ty0, tx1, ty1) in enumerate(tiles, 1):
        rep.check_cancel()
        out = work / f"tile_{i:03d}.laz"
        src_bounds = bounds_in(utm_epsg, surveys[0]["srs_epsg"],
                               tx0 - buf, ty0 - buf, tx1 + buf, ty1 + buf)
        pj = tile_pipeline(surveys, src_bounds, str(out), utm_epsg,
                           crop_wkt, resolution, denoise, dataformat_id,
                           config.EPT_THREADS, datum_shift=datum_shift)
        if not out.exists() and config.S3_THROTTLE_S > 0 and i > 1:
            # USGS throttles rapid-fire S3 reads; a short pause between tiles
            # is much cheaper than retrying a failed fetch.
            time.sleep(config.S3_THROTTLE_S)

        status, count = run_tile(pj, out)
        if status in ("ok", "cached"):
            tile_files.append(out)
            total_points += count
        rep.step("download", 0.05 + 0.65 * i / len(tiles),
                 f"Tile {i}/{len(tiles)}: {status}"
                 + (f" — {count:,} points" if count else "")
                 + f"  ({time.time() - t0:.0f}s elapsed)")

    if not tile_files:
        raise RuntimeError(
            "No LiDAR points in this rectangle. The survey footprint overlaps "
            "the area but contains no data here — try a different survey or "
            "move the rectangle.")

    # ── 4. Merge + COPC ────────────────────────────────────────────────────
    rep.check_cancel()
    merged = job_dir / config.F_LAZ
    rep.step("merge", 0.74, f"Merging {len(tile_files)} tile(s) → {config.F_LAZ}")
    merge_stages = [{"type": "readers.las", "filename": str(p)} for p in tile_files]
    merge_stages.append({"type": "filters.merge"})
    merge_stages.append({"type": "writers.las", "filename": str(merged),
                         "compression": "true", "minor_version": "2",
                         "dataformat_id": str(dataformat_id),
                         "a_srs": f"EPSG:{utm_epsg}"})
    p = pdal.Pipeline(json.dumps({"pipeline": merge_stages}))
    merged_points = p.execute()
    del p
    gc.collect()
    rep.log(f"Merged {merged_points:,} points")

    rep.check_cancel()
    copc = job_dir / config.F_COPC
    rep.step("copc", 0.82, "Building COPC octree for the 3D viewer")
    p = pdal.Pipeline(json.dumps({"pipeline": [
        {"type": "readers.las", "filename": str(merged)},
        {"type": "writers.copc", "filename": str(copc),
         "a_srs": f"EPSG:{utm_epsg}"},
    ]}))
    p.execute()
    del p
    gc.collect()

    info = quickinfo(copc, "readers.copc")
    b = info.get("bounds", {}) or {}
    origin = [b.get("minx", minx), b.get("miny", miny), b.get("minz", 0.0)]

    # A robust colour range for the point cloud on its own: p0.5 floor (drops
    # underground noise) up to the header max. A surface build later refines it.
    pct = z_percentiles(copc, (0.5, 0.1))
    z_display = [pct[0], b.get("maxz", pct[0] + 1)] if pct \
        else [b.get("minz", 0.0), b.get("maxz", 0.0)]

    # ── 5. Clean up + point-cloud meta ─────────────────────────────────────
    if not want_laz:
        merged.unlink(missing_ok=True)
    for f in tile_files:
        f.unlink(missing_ok=True)
    try:
        work.rmdir()
    except OSError:
        pass

    centre = rect_4326.centroid
    meta = {
        "id":          req["id"],
        "name":        req.get("name") or req["id"],
        "bbox":        [w, s, e, n],
        "centre":      [centre.x, centre.y],
        "area_km2":    round(area_km2, 3),
        "crs":         f"EPSG:{utm_epsg}",
        "wgs84_aligned": wgs84_align,
        "datum_shift": [round(datum_shift[0], 3), round(datum_shift[1], 3)],
        "detail":      detail,
        "ept_resolution": resolution,
        "surveys":     names,
        "has_rgb":     has_rgb,
        "denoised":    denoise,
        "points":      int(info.get("num_points", merged_points)),
        "bounds_utm":  b,
        "z_display":   z_display,
        "origin":      origin,
        "copc":        config.F_COPC,
        "laz":         config.F_LAZ if want_laz else None,
        "surfaces":    {},             # method -> surface record, built on demand
        "surface":     None,
        "surface_method": None,
        "finished":    time.time(),
    }
    jobs.write_json(job_dir / config.F_META, meta)
    rep.update(state="done", step="done", progress=1.0,
               message=f"Point cloud ready — {meta['points']:,} points")
    rep.log(f"Download done in {time.time() - t0:.0f}s")


# ─────────────────────────────────────────────────────────────────────────────
# Surface build — reconstruct a mesh from an already-downloaded point cloud
# ─────────────────────────────────────────────────────────────────────────────
def run_surface(job_dir: Path, sreq: dict, rep: Reporter) -> None:
    """Build one surface method from the job's existing COPC. Re-runnable."""
    method = str(sreq.get("method", config.DEFAULT_SURFACE_METHOD)).lower()
    if method not in ("dsm", "poisson", "lod1", "lod2", "city3d"):
        method = "dsm"
    surf_r = float(sreq.get("surface_sample_m", config.SURFACE_SAMPLE_M))

    meta = jobs.read_json(job_dir / config.F_META) or {}
    copc = job_dir / config.F_COPC
    if not copc.exists():
        raise RuntimeError("Point cloud not found — download the area first.")

    rep.update(state="running", method=method)
    rep.step("prepare", 0.03, f"Reconstructing surface — method '{method}'")

    info = quickinfo(copc, "readers.copc")
    b = info.get("bounds", {}) or meta.get("bounds_utm", {}) or {}
    origin = meta.get("origin") or [b.get("minx", 0), b.get("miny", 0), b.get("minz", 0)]
    utm_epsg = int(str(meta.get("crs", "EPSG:0")).split(":")[-1]) or None
    area_km2 = float(meta.get("area_km2") or 0.0)
    area_m2 = area_km2 * 1e6

    pct = z_percentiles(copc, (0.5, 0.1))
    z_display = meta.get("z_display") or [b.get("minz", 0.0), b.get("maxz", 0.0)]
    # Bottom clip only; the DSM's own outlier filter caps the top (keeps spires).
    z_keep = [pct[1], 1e5] if pct else None

    # Each method saves to its own file so several can coexist per download.
    ply_name, glb_name = config.surface_files(method)
    ply = job_dir / ply_name
    glb = job_dir / glb_name
    if method in ("lod1", "lod2"):
        from . import buildings
        surface = buildings.build(copc, ply, glb, origin, method, rep)
    elif method == "city3d":
        # TU Delft City3D — hypothesis-and-selection LOD2 (CGAL + SCIP). Slow
        # (~1 min/building), so this can take a while on dense scenes.
        from . import city3d_export
        surface = city3d_export.build(job_dir, ply, glb, rep)
    elif method == "poisson":
        depth = config.POISSON_DEPTH
        while depth > config.POISSON_MIN_DEPTH and \
                area_m2 * (2 ** (2 * (depth - 9))) / 3.0e5 > config.SURFACE_MAX_VERTICES:
            depth -= 1
        if depth < config.POISSON_DEPTH:
            rep.log(f"Poisson depth lowered {config.POISSON_DEPTH} → {depth} "
                    f"to keep the mesh browser-sized")
        surface = build_surface_poisson(copc, ply, origin, z_keep,
                                        surf_r, depth, rep, glb=glb)
    else:
        cell = max(surf_r, math.sqrt(max(area_m2, 1) / max(config.SURFACE_MAX_VERTICES, 1)))
        if cell > surf_r:
            rep.log(f"Surface cell size raised {surf_r} m → {cell:.2f} m to stay "
                    f"under {config.SURFACE_MAX_VERTICES:,} vertices")
        surface = build_surface(copc, ply, origin, z_keep, b, cell,
                                utm_epsg, rep, glb=glb)

    # Stamp the method and a build time onto the surface record, and keep it in
    # the per-method `surfaces` map so the viewer can list and switch between
    # every mesh built from this one download.
    if surface:
        surface["method"] = method
        surface["built"] = time.time()
    surfaces = meta.get("surfaces") or {}
    surfaces[method] = surface
    meta["surfaces"] = surfaces
    meta["surface"] = surface            # last-built, for convenience
    meta["surface_method"] = method
    jobs.write_json(job_dir / config.F_META, meta)
    rep.update(state="done", step="done", progress=1.0, method=method,
               message=f"{method.upper()} surface ready")
    rep.log("Surface build complete")


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: python -m backend.worker <job_id> [surface]", file=sys.stderr)
        return 2
    job_id = sys.argv[1]
    mode = sys.argv[2] if len(sys.argv) > 2 else "download"
    d = jobs.job_dir(job_id)

    if mode == "surface":
        sreq = jobs.read_json(d / config.F_SURFACE_REQ)
        if sreq is None:
            print(f"no surface request in {d}", file=sys.stderr)
            return 2
        rep = Reporter(d, job_id, status_file=config.F_SURFACE_STATUS)
        run_fn, req = run_surface, sreq
    else:
        req = jobs.read_json(d / config.F_JOB)
        if req is None:
            print(f"no job.json in {d}", file=sys.stderr)
            return 2
        rep = Reporter(d, job_id)
        run_fn = run_download

    def _term(signum, _frame):
        raise Cancelled()

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    try:
        run_fn(d, req, rep)
        return 0
    except Cancelled:
        rep.update(state="cancelled", message="Cancelled")
        rep.log("Cancelled")
        return 130
    except Exception as ex:                            # noqa: BLE001
        rep.log(traceback.format_exc())
        rep.update(state="failed", message=str(ex)[:500] or ex.__class__.__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
