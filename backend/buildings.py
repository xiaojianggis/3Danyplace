"""
LiDAR-only LOD building reconstruction.

No external footprints (no OSM) — everything comes from the point cloud:

  1. DSM (max surface) and DTM (SMRF ground) rasters
  2. Height-above-ground + roughness → a building mask
     (tall AND smooth: excludes ground, excludes rough tree canopy)
  3. Vectorise the mask → per-building footprint polygons, regularised
     (simplified, and snapped to a rectangle when nearly rectangular)
  4. Reconstruct each building:
        LOD1 — extrude the footprint from ground to a single roof height
               (flat roof, clean vertical facades)
        LOD2 — clean vertical walls up to the real roof, capped with the
               actual roof surface sampled from the DSM
  5. Drop the buildings onto a ground plane, write PLY (+ GLB)

The output is untextured 3D building blocks — footprint, height and (LOD2)
roof surface — the classic city-model look, far lighter than the DSM mesh.
"""

from __future__ import annotations

import gc
import json
from pathlib import Path

import numpy as np
import pdal
import trimesh
from osgeo import gdal, ogr
from scipy import ndimage
from scipy.spatial import Delaunay, QhullError
import shapely.vectorized as sv
from shapely import wkb
from shapely.geometry import Polygon

from . import config

gdal.UseExceptions()

NODATA = -9999.0
NOISE_LIMITS = "Classification![7:7],Classification![18:18]"


# ─────────────────────────────────────────────────────────────────────────────
# Rasters
# ─────────────────────────────────────────────────────────────────────────────
def _pdal(stages: list[dict]) -> None:
    p = pdal.Pipeline(json.dumps({"pipeline": stages}))
    p.execute()
    del p
    gc.collect()


def build_rasters(copc: Path, work: Path, res_dsm: float,
                  res_dtm: float = 1.0) -> tuple[Path, Path]:
    """Write a max-return DSM and an SMRF ground DTM, the DTM aligned to the DSM grid."""
    dsm = work / "dsm.tif"
    dtm0 = work / "dtm0.tif"
    dtm = work / "dtm.tif"

    _pdal([
        {"type": "readers.copc", "filename": str(copc)},
        {"type": "filters.range", "limits": NOISE_LIMITS},
        {"type": "filters.outlier", "method": "statistical",
         "mean_k": 8, "multiplier": 2.5},
        {"type": "filters.range", "limits": "Classification![7:7]"},
        {"type": "writers.gdal", "filename": str(dsm), "resolution": res_dsm,
         "output_type": "max", "window_size": 6, "nodata": NODATA},
    ])
    _pdal([
        {"type": "readers.copc", "filename": str(copc)},
        {"type": "filters.range", "limits": NOISE_LIMITS},
        # EPT tiles sometimes carry ReturnNumber/NumberOfReturns == 0, which
        # SMRF rejects — normalise them to 1 first.
        {"type": "filters.assign",
         "value": ["ReturnNumber = 1 WHERE ReturnNumber == 0",
                   "NumberOfReturns = 1 WHERE NumberOfReturns == 0"]},
        {"type": "filters.smrf"},
        {"type": "filters.range", "limits": "Classification[2:2]"},
        {"type": "writers.gdal", "filename": str(dtm0), "resolution": res_dtm,
         "output_type": "idw", "window_size": 40, "nodata": NODATA},
    ])

    d = gdal.Open(str(dsm))
    gt = d.GetGeoTransform()
    w, h = d.RasterXSize, d.RasterYSize
    gdal.Warp(str(dtm), str(dtm0), width=w, height=h,
              outputBounds=[gt[0], gt[3] + gt[5] * h, gt[0] + gt[1] * w, gt[3]],
              resampleAlg="bilinear")
    return dsm, dtm


def _load(path: Path):
    ds = gdal.Open(str(path))
    b = ds.GetRasterBand(1)
    w, h = ds.RasterXSize, ds.RasterYSize
    arr = np.frombuffer(
        b.ReadRaster(0, 0, w, h, buf_type=gdal.GDT_Float32),
        dtype=np.float32).reshape(h, w).copy()
    return arr, ds.GetGeoTransform(), b.GetNoDataValue()


# ─────────────────────────────────────────────────────────────────────────────
# Footprint extraction
# ─────────────────────────────────────────────────────────────────────────────
def extract_footprints(dsm, dtm, gt, nod_d, nod_t, work: Path,
                       min_area: float | None = None) -> list[Polygon]:
    if min_area is None:
        min_area = config.LOD_MIN_AREA
    """Buildings = tall (height-above-ground) AND smooth (low roughness).

    The roughness gate is what separates buildings from trees: a roof is locally
    planar, a tree canopy is not.
    """
    valid = (dsm != nod_d) & (dtm != nod_t)
    hag = np.where(valid, dsm - dtm, 0.0)

    win = 5
    m1 = ndimage.uniform_filter(dsm, win)
    m2 = ndimage.uniform_filter(dsm * dsm, win)
    rough = np.sqrt(np.clip(m2 - m1 * m1, 0, None))

    mask = (hag > config.LOD_MIN_HEIGHT) & (rough < config.LOD_ROUGHNESS) & valid
    mask = ndimage.binary_closing(mask, np.ones((3, 3)), iterations=2)
    mask = ndimage.binary_opening(mask, np.ones((3, 3)), iterations=1)

    lbl, n = ndimage.label(mask)
    if n == 0:
        return []
    sizes = ndimage.sum(np.ones_like(lbl), lbl, range(1, n + 1))
    cell_area = abs(gt[1] * gt[5])
    keep = np.nonzero(sizes >= min_area / cell_area)[0] + 1
    mask = np.isin(lbl, list(keep))

    # Vectorise the mask (GDAL Polygonize — C++, no numpy bridge needed).
    mds = gdal.GetDriverByName("GTiff").Create(
        str(work / "mask.tif"), dsm.shape[1], dsm.shape[0], 1, gdal.GDT_Byte)
    mds.SetGeoTransform(gt)
    mband = mds.GetRasterBand(1)
    mband.WriteRaster(0, 0, dsm.shape[1], dsm.shape[0],
                      mask.astype(np.uint8).tobytes())
    vds = ogr.GetDriverByName("Memory").CreateDataSource("m")
    lyr = vds.CreateLayer("p")
    lyr.CreateField(ogr.FieldDefn("v", ogr.OFTInteger))
    gdal.Polygonize(mband, mband, lyr, 0, [])

    polys = []
    for feat in lyr:
        if feat.GetField("v") != 1:
            continue
        g = wkb.loads(bytes(feat.GetGeometryRef().ExportToWkb()))
        if g.area >= min_area:
            polys.append(_regularize(g))
    return [p for p in polys if p is not None and p.area >= min_area]


def _regularize(poly: Polygon, tol: float | None = None) -> Polygon | None:
    """Straighten a traced outline: Douglas-Peucker, then snap to a rectangle
    when the footprint is nearly rectangular (most buildings are)."""
    if tol is None:
        tol = config.LOD_SIMPLIFY_TOL
    reg = poly.simplify(tol, preserve_topology=True)
    if reg.is_empty or reg.geom_type != "Polygon":
        return reg if (not reg.is_empty and reg.geom_type == "Polygon") else None
    try:
        rect = reg.minimum_rotated_rectangle
        if rect.area > 0 and reg.area / rect.area > 0.90:
            return rect            # near-rectangular → clean box
    except Exception:              # noqa: BLE001
        pass
    return reg


# ─────────────────────────────────────────────────────────────────────────────
# Per-building geometry
# ─────────────────────────────────────────────────────────────────────────────
def _window(poly, gt, shape, step=1):
    x0, y0, x1, y1 = poly.bounds
    c0 = max(0, int((x0 - gt[0]) / gt[1]))
    c1 = min(shape[1], int((x1 - gt[0]) / gt[1]) + 1)
    r0 = max(0, int((y1 - gt[3]) / gt[5]))
    r1 = min(shape[0], int((y0 - gt[3]) / gt[5]) + 1)
    return c0, c1, r0, r1


def _sample(poly, arr, gt, nod, pct):
    c0, c1, r0, r1 = _window(poly, gt, arr.shape)
    if c1 <= c0 or r1 <= r0:
        return None
    xs = gt[0] + (np.arange(c0, c1) + 0.5) * gt[1]
    ys = gt[3] + (np.arange(r0, r1) + 0.5) * gt[5]
    XX, YY = np.meshgrid(xs, ys)
    m = sv.contains(poly, XX, YY)
    v = arr[r0:r1, c0:c1][m]
    v = v[v != nod]
    return float(np.percentile(v, pct)) if v.size >= 3 else None


def _z_at(x, y, dsm, gt, nod, fallback):
    c = int((x - gt[0]) / gt[1])
    r = int((y - gt[3]) / gt[5])
    if 0 <= r < dsm.shape[0] and 0 <= c < dsm.shape[1] and dsm[r, c] != nod:
        return float(dsm[r, c])
    return fallback


def _lod1(poly, ground, roof):
    m = trimesh.creation.extrude_polygon(poly, height=roof - ground)
    m.apply_translation([0, 0, ground])
    return m


def _lod2(poly, ground, dsm, gt, nod):
    """Vertical walls up to the real roof, capped with the DSM roof surface."""
    c0, c1, r0, r1 = _window(poly, gt, dsm.shape)
    step = max(1, int(round(config.LOD_ROOF_RES / gt[1])))   # roof mesh grid
    xs = gt[0] + (np.arange(c0, c1, step) + 0.5) * gt[1]
    ys = gt[3] + (np.arange(r0, r1, step) + 0.5) * gt[5]
    XX, YY = np.meshgrid(xs, ys)
    m = sv.contains(poly, XX, YY)
    ix, iy = XX[m], YY[m]
    iz = np.array([_z_at(x, y, dsm, gt, nod, np.nan) for x, y in zip(ix, iy)])
    good = ~np.isnan(iz)
    ix, iy, iz = ix[good], iy[good], iz[good]

    bnd = np.array(poly.exterior.coords[:-1])
    bz = np.array([_z_at(x, y, dsm, gt, nod, ground + 3.0) for x, y in bnd])

    pts = np.vstack([np.c_[ix, iy], bnd])
    zz = np.concatenate([iz, bz])
    if len(pts) < 4:
        return None
    try:
        tri = Delaunay(pts)
    except (QhullError, ValueError):
        return None
    cen = pts[tri.simplices].mean(axis=1)
    roof_faces = tri.simplices[sv.contains(poly, cen[:, 0], cen[:, 1])]
    v_roof = np.c_[pts, zz]

    nb = len(bnd)
    base = len(v_roof)
    v_wall = np.array([[x, y, bz[i]] for i, (x, y) in enumerate(bnd)]
                      + [[x, y, ground] for x, y in bnd])
    wall_faces = []
    for i in range(nb):
        j = (i + 1) % nb
        t0, t1, b0, b1 = base + i, base + j, base + nb + i, base + nb + j
        wall_faces += [[t0, b0, b1], [t0, b1, t1]]

    floor_base = base + 2 * nb
    try:
        fv, ff = trimesh.creation.triangulate_polygon(poly, engine="earcut")
        v_floor = np.c_[fv, np.full(len(fv), ground)]
        floor_faces = ff[:, ::-1] + floor_base
    except Exception:              # noqa: BLE001
        v_floor = np.zeros((0, 3))
        floor_faces = np.zeros((0, 3), int)

    V = np.vstack([v_roof, v_wall, v_floor])
    F = np.vstack([roof_faces, np.array(wall_faces, dtype=np.int64), floor_faces])
    return trimesh.Trimesh(vertices=V, faces=F.astype(np.int64), process=False)


# ─────────────────────────────────────────────────────────────────────────────
# Assembly + IO
# ─────────────────────────────────────────────────────────────────────────────
def build(copc: Path, ply: Path, glb: Path | None, origin: list[float],
          level: str, rep) -> dict:
    """Reconstruct LOD1 or LOD2 buildings and write PLY (+ GLB)."""
    work = ply.parent / "_lod"
    work.mkdir(exist_ok=True)
    ox, oy, oz = origin
    res_dsm = max(0.25, config.LOD_DSM_RES)

    rep.step("surface", 0.84, "Rasterising DSM + ground DTM for building extraction")
    dsm_p, dtm_p = build_rasters(copc, work, res_dsm)
    dsm, gt, nod_d = _load(dsm_p)
    dtm, _, nod_t = _load(dtm_p)

    rep.step("surface", 0.88, "Detecting building footprints from the LiDAR")
    polys = extract_footprints(dsm, dtm, gt, nod_d, nod_t, work)
    rep.log(f"Found {len(polys)} building footprints")
    if not polys:
        raise RuntimeError("No buildings detected in this area "
                           "(nothing tall and flat enough).")

    rep.step("surface", 0.92,
             f"Reconstructing {len(polys)} buildings ({level.upper()})")
    meshes = []
    zmin, zmax = np.inf, -np.inf
    for poly in polys:
        parts = [poly] if poly.geom_type == "Polygon" else list(poly.geoms)
        for g in parts:
            if g.area < config.LOD_MIN_AREA or len(g.exterior.coords) < 4:
                continue
            ground = _sample(g, dtm, gt, nod_t, 25)
            roof = _sample(g, dsm, gt, nod_d, 85)
            if ground is None or roof is None or not (2.5 <= roof - ground <= 400):
                continue
            try:
                m = _lod1(g, ground, roof) if level == "lod1" \
                    else _lod2(g, ground, dsm, gt, nod_d)
            except Exception:      # noqa: BLE001
                m = None
            if m is None or len(m.faces) == 0:
                continue
            meshes.append(m)
            zmin, zmax = min(zmin, ground), max(zmax, roof)

    if not meshes:
        raise RuntimeError("Buildings were detected but none could be reconstructed.")

    # Ground plane at street level.
    gvals = dtm[dtm != nod_t]
    gmin = float(np.percentile(gvals, 20)) if gvals.size else zmin
    bx = [p.bounds for p in polys]
    minx = min(b[0] for b in bx); maxx = max(b[2] for b in bx)
    miny = min(b[1] for b in bx); maxy = max(b[3] for b in bx)
    ground_plane = trimesh.creation.box(
        extents=[maxx - minx + 120, maxy - miny + 120, 0.5])
    ground_plane.apply_translation([(minx + maxx) / 2, (miny + maxy) / 2, gmin - 0.25])
    meshes.append(ground_plane)
    zmin = min(zmin, gmin)

    scene = trimesh.util.concatenate(meshes)
    scene.apply_translation([-ox, -oy, -oz])        # local coords for the viewer
    n_buildings = len(meshes) - 1
    # No mesh simplification here: the footprints are already regularised (so
    # walls are straight) and the model is small; quadric collapse on the thin
    # wall shells would flatten buildings into sheets.
    scene.export(str(ply))
    if glb is not None:
        gm = scene.copy()
        gm.apply_transform(
            trimesh.transformations.rotation_matrix(-np.pi / 2, [1, 0, 0]))
        gm.export(str(glb))

    # tidy raster work dir
    for f in work.glob("*"):
        f.unlink(missing_ok=True)
    work.rmdir()

    z_range = [round(float(zmin), 2), round(float(zmax), 2)] \
        if np.isfinite(zmin) and np.isfinite(zmax) else None
    rep.log(f"{level.upper()} model: {n_buildings} buildings, "
            f"{len(scene.vertices):,} vertices "
            f"({ply.stat().st_size / 1e6:.1f} MB PLY"
            + (f" + {glb.stat().st_size / 1e6:.1f} MB GLB" if glb and glb.exists() else "")
            + ")")
    result = {"file": ply.name, "origin": origin,
              "method": level, "buildings": n_buildings,
              "z_range": z_range, "bytes": ply.stat().st_size}
    if glb is not None and glb.exists():
        result["glb"] = glb.name
        result["glb_bytes"] = glb.stat().st_size
    return result
