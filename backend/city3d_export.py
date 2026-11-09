"""
City3D bridge — reconstruct LOD2 buildings from a job's point cloud with the
TU Delft City3D tool (hypothesis-and-selection, CGAL + SCIP), for comparison
against our own DSM / LOD1 / LOD2 methods.

Pipeline:
  1. reuse buildings.py to detect per-building footprints from the LiDAR
  2. split the point cloud into one PLY per building (x,y,z + estimated normals
     + dummy RGB — the format City3D's PLY reader expects), in origin-local
     coordinates so float32 keeps precision
  3. run City3D's CLI_Example_2 over that directory
  4. merge every <name>_ReconstructedModel.obj into one mesh, write PLY (+ GLB)

Run:  python -m backend.city3d_export <job_id>
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pdal
import trimesh
from scipy.spatial import cKDTree

from . import config, buildings

CITY3D_BIN = config.VENDOR_DIR / "City3D" / "build" / "bin" / "CLI_Example_2"


def _points_in(copc: Path, bounds, csv: Path) -> None:
    """Dump x,y,z of all non-noise points in a UTM bbox to CSV (no numpy bridge)."""
    minx, miny, maxx, maxy = bounds
    pdal.Pipeline(json.dumps({"pipeline": [
        {"type": "readers.copc", "filename": str(copc),
         "bounds": f"([{minx},{maxx}],[{miny},{maxy}])"},
        {"type": "filters.range", "limits": buildings.NOISE_LIMITS},
        {"type": "writers.text", "filename": str(csv), "format": "CSV",
         "order": "X,Y,Z", "keep_unspecified": "false", "precision": 3},
    ]})).execute()


def _estimate_normals(xyz: np.ndarray, k: int = 16) -> np.ndarray:
    """Per-point normal via PCA over k neighbours, oriented upward."""
    tree = cKDTree(xyz)
    _, idx = tree.query(xyz, k=min(k, len(xyz)))
    normals = np.empty((len(xyz), 3), np.float32)
    for i, nbrs in enumerate(idx):
        c = xyz[nbrs] - xyz[nbrs].mean(0)
        w, v = np.linalg.eigh(c.T @ c)
        n = v[:, 0]
        normals[i] = -n if n[2] < 0 else n     # point up
    return normals


def _write_city3d_ply(path: Path, xyz: np.ndarray, normals: np.ndarray) -> None:
    """Binary little-endian PLY with x,y,z,nx,ny,nz,red,green,blue (City3D format)."""
    n = len(xyz)
    header = (
        "ply\nformat binary_little_endian 1.0\n"
        f"element vertex {n}\n"
        "property float x\nproperty float y\nproperty float z\n"
        "property float nx\nproperty float ny\nproperty float nz\n"
        "property uchar red\nproperty uchar green\nproperty uchar blue\n"
        "end_header\n"
    ).encode()
    body = np.empty(n, dtype=[
        ("x", "<f4"), ("y", "<f4"), ("z", "<f4"),
        ("nx", "<f4"), ("ny", "<f4"), ("nz", "<f4"),
        ("red", "u1"), ("green", "u1"), ("blue", "u1")])
    body["x"], body["y"], body["z"] = xyz[:, 0], xyz[:, 1], xyz[:, 2]
    body["nx"], body["ny"], body["nz"] = normals[:, 0], normals[:, 1], normals[:, 2]
    body["red"] = body["green"] = body["blue"] = 200
    with open(path, "wb") as f:
        f.write(header)
        f.write(body.tobytes())


def export_buildings(job_dir: Path, out_dir: Path, rep=None) -> tuple[int, list[float]]:
    """Split the cloud into per-building City3D PLYs. Returns (count, origin)."""
    log = (rep.log if rep else print)
    copc = job_dir / config.F_COPC
    meta = json.loads((job_dir / config.F_META).read_text())
    ox, oy, oz = meta["origin"]

    work = out_dir / "_rasters"
    work.mkdir(parents=True, exist_ok=True)
    dsm_p, dtm_p = buildings.build_rasters(copc, work, max(0.3, config.LOD_DSM_RES))
    dsm, gt, nod_d = buildings._load(dsm_p)
    dtm, _, nod_t = buildings._load(dtm_p)
    polys = buildings.extract_footprints(dsm, dtm, gt, nod_d, nod_t, work)
    log(f"City3D: {len(polys)} building footprints detected")

    # One cloud read for the whole tile, then split by footprint in-memory.
    minx = min(p.bounds[0] for p in polys); maxx = max(p.bounds[2] for p in polys)
    miny = min(p.bounds[1] for p in polys); maxy = max(p.bounds[3] for p in polys)
    csv = work / "cloud.csv"
    _points_in(copc, (minx - 5, miny - 5, maxx + 5, maxy + 5), csv)
    pts = np.loadtxt(csv, delimiter=",", skiprows=1)
    if pts.ndim != 2 or len(pts) == 0:
        raise RuntimeError("no points read for City3D export")

    import shapely.vectorized as sv
    kept = 0
    for i, poly in enumerate(polys):
        # ground height under this footprint, to drop ground/courtyard points
        gz = buildings._sample(poly, dtm, gt, nod_t, 25)
        if gz is None:
            continue
        inside = sv.contains(poly, pts[:, 0], pts[:, 1]) & (pts[:, 2] > gz + 1.0)
        sub = pts[inside]
        if len(sub) < 45:                      # City3D Method::min_points = 40
            continue
        # City3D is a *building* reconstructor: huge non-building structures
        # (e.g. a stadium bowl) blow up its SCIP face-selection and effectively
        # hang. Skip anything far larger than a normal building's roof cloud.
        if len(sub) > config.CITY3D_MAX_POINTS:
            log(f"City3D: skipping oversized structure #{i} "
                f"({len(sub):,} pts > {config.CITY3D_MAX_POINTS:,})")
            continue
        local = sub.copy()
        local[:, 0] -= ox; local[:, 1] -= oy; local[:, 2] -= oz   # origin-local
        normals = _estimate_normals(local.astype(np.float64))
        _write_city3d_ply(out_dir / f"bldg_{i:04d}.ply", local.astype(np.float32), normals)
        kept += 1
    log(f"City3D: wrote {kept} per-building point clouds")
    return kept, [ox, oy, oz]


def merge_results(out_dir: Path, origin: list[float], ply_out: Path,
                  glb_out: Path | None, rep=None) -> dict:
    """Merge City3D's *_ReconstructedModel.obj files into one PLY (+ GLB)."""
    log = (rep.log if rep else print)
    objs = sorted(out_dir.glob("*_ReconstructedModel.obj"))
    if not objs:
        raise RuntimeError("City3D produced no reconstructed models")
    meshes = []
    for o in objs:
        try:
            m = trimesh.load(o, process=False)
        except Exception:                      # noqa: BLE001
            continue
        if isinstance(m, trimesh.Scene):
            m = trimesh.util.concatenate(m.dump())
        if len(getattr(m, "faces", [])):
            meshes.append(m)
    if not meshes:
        raise RuntimeError("City3D OBJs had no faces")
    scene = trimesh.util.concatenate(meshes)
    scene.export(str(ply_out))
    if glb_out is not None:
        g = scene.copy()
        g.apply_transform(trimesh.transformations.rotation_matrix(-np.pi / 2, [1, 0, 0]))
        g.export(str(glb_out))
    zmin = float(scene.vertices[:, 2].min() + origin[2])
    zmax = float(scene.vertices[:, 2].max() + origin[2])
    log(f"City3D: merged {len(meshes)} buildings, {len(scene.vertices):,} vertices "
        f"({ply_out.stat().st_size / 1e6:.1f} MB)")
    return {"file": ply_out.name, "origin": origin, "method": "city3d",
            "buildings": len(meshes), "z_range": [round(zmin, 2), round(zmax, 2)],
            "bytes": ply_out.stat().st_size,
            **({"glb": glb_out.name, "glb_bytes": glb_out.stat().st_size}
               if glb_out and glb_out.exists() else {})}


def _reconstruct_one(ply: Path, timeout: int) -> bool:
    """Run City3D on a single building in isolation, bounded by a timeout.

    City3D processes a whole directory and has no per-building limit, so a
    pathological cloud (over-segmented, very noisy) can hang its SCIP solve
    indefinitely. Giving each building its own one-file directory + timeout
    means one bad building is skipped instead of stalling the entire job.
    """
    solo = ply.parent / f"_solo_{ply.stem}"
    solo.mkdir(exist_ok=True)
    link = solo / ply.name
    if not link.exists():
        link.write_bytes(ply.read_bytes())
    try:
        subprocess.run([str(CITY3D_BIN), str(solo)], check=True,
                       capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return False
    finally:
        import shutil
        out = solo / f"{ply.stem}_ReconstructedModel.obj"
        if out.exists():
            out.replace(ply.parent / out.name)
        shutil.rmtree(solo, ignore_errors=True)   # City3D drops temp dirs too
    return (ply.parent / f"{ply.stem}_ReconstructedModel.obj").exists()


def build(job_dir: Path, ply_out: Path, glb_out: Path | None, rep=None) -> dict:
    if not CITY3D_BIN.exists():
        raise RuntimeError(f"City3D binary not built at {CITY3D_BIN}")
    log = (rep.log if rep else print)
    out_dir = job_dir / "_city3d"
    out_dir.mkdir(exist_ok=True)
    for f in out_dir.glob("*.obj"):
        f.unlink()
    n, origin = export_buildings(job_dir, out_dir, rep)
    if n == 0:
        raise RuntimeError("no buildings large enough for City3D in this area")

    plys = sorted(out_dir.glob("bldg_*.ply"))
    log(f"City3D: reconstructing {len(plys)} buildings (SCIP, "
        f"{config.CITY3D_TIMEOUT_S}s each)…")
    ok = skipped = 0
    for i, ply in enumerate(plys, 1):
        if rep:
            rep.step("surface", 0.5 + 0.45 * i / len(plys),
                     f"City3D building {i}/{len(plys)} — {ok} done, {skipped} skipped")
        if _reconstruct_one(ply, config.CITY3D_TIMEOUT_S):
            ok += 1
        else:
            skipped += 1
    log(f"City3D: reconstructed {ok} buildings ({skipped} skipped as too complex)")
    return merge_results(out_dir, origin, ply_out, glb_out, rep)


if __name__ == "__main__":
    from . import jobs
    jid = sys.argv[1]
    d = jobs.job_dir(jid)
    res = build(d, d / "surface_city3d.ply", d / "surface_city3d.glb")
    print(json.dumps(res, indent=2))
