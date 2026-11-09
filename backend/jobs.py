"""
Job store.

A job is just a directory under data/jobs/<id> containing:

    job.json     the immutable request (bbox, survey, options)
    status.json  progress, rewritten atomically by the worker
    log.txt      append-only human-readable log
    meta.json    results (point count, CRS, bounds, file list)
    points.copc.laz / points.laz / surface.ply

Keeping all state on disk means the API process holds no in-memory job table:
status survives a server restart, and the worker can be a separate OS process
(PDAL allocates large C++ buffers and is happiest when the process that ran it
eventually exits).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from . import config

ACTIVE_STATES = {"queued", "running"}


# ─────────────────────────────────────────────────────────────────────────────
# Atomic small-file IO
# ─────────────────────────────────────────────────────────────────────────────
def write_json(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2))
    tmp.replace(path)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def append_log(job_dir: Path, message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    with open(job_dir / config.F_LOG, "a") as f:
        f.write(f"[{stamp}] {message}\n")


# ─────────────────────────────────────────────────────────────────────────────
# Lifecycle
# ─────────────────────────────────────────────────────────────────────────────
def job_dir(job_id: str) -> Path:
    # job ids are generated here, but never trust one that arrived over HTTP
    safe = "".join(c for c in job_id if c.isalnum() or c in "-_")
    if not safe or safe != job_id:
        raise ValueError(f"invalid job id: {job_id!r}")
    return config.JOBS_DIR / safe


def create(request: dict) -> str:
    job_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    d = job_dir(job_id)
    d.mkdir(parents=True)
    request = {**request, "id": job_id, "created": time.time()}
    write_json(d / config.F_JOB, request)
    write_json(d / config.F_STATUS, {
        "id": job_id,
        "state": "queued",
        "step": "queued",
        "progress": 0.0,
        "message": "Waiting for a worker slot",
        "created": request["created"],
        "updated": time.time(),
    })
    append_log(d, f"Job created for bbox {request.get('bbox')}")
    return job_id


def _spawn(job_id: str, mode: str, status_file: str, claim: str) -> bool:
    """Spawn a worker (download or surface). Returns False if already claimed.

    The claim is an O_EXCL file, not a status check: a freshly spawned worker
    needs a second to import PDAL and write `state: running`, and without the
    claim the next pump tick sees the job still "queued" and starts a second
    worker on the same directory.
    """
    d = job_dir(job_id)
    try:
        os.close(os.open(str(d / claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False

    status = read_json(d / status_file, {}) or {}
    status.update({"state": "running", "step": "starting",
                   "message": "Starting worker…", "updated": time.time()})
    write_json(d / status_file, status)

    argv = [sys.executable, "-m", "backend.worker", job_id]
    if mode == "surface":
        argv.append("surface")
    log_fh = open(d / "worker.out", "ab")
    proc = subprocess.Popen(
        argv, cwd=str(config.BASE_DIR), stdout=log_fh, stderr=subprocess.STDOUT,
        start_new_session=True,   # so cancelling one job can't signal the server
    )
    status = read_json(d / status_file, {}) or {}
    status.update({"pid": proc.pid, "updated": time.time()})
    write_json(d / status_file, status)
    return True


def start(job_id: str) -> bool:
    """Spawn the download worker for a job."""
    return _spawn(job_id, "download", config.F_STATUS, ".started")


def start_surface(job_id: str) -> bool:
    """Spawn the surface-build worker for a job."""
    return _spawn(job_id, "surface", config.F_SURFACE_STATUS, ".started_surface")


def request_surface(job_id: str, params: dict) -> bool:
    """Queue a surface build (re-runnable with a different method)."""
    d = job_dir(job_id)
    if not d.is_dir():
        return False
    # Clear any previous claim + terminal status so a new method can build.
    (d / ".started_surface").unlink(missing_ok=True)
    (d / config.F_CANCEL).unlink(missing_ok=True)
    write_json(d / config.F_SURFACE_REQ, {**params, "requested": time.time()})
    write_json(d / config.F_SURFACE_STATUS, {
        "id": job_id, "state": "queued", "step": "queued", "progress": 0.0,
        "method": params.get("method"),
        "message": f"Queued {params.get('method', 'surface')} build",
        "updated": time.time(),
    })
    append_log(d, f"Surface build requested: {params.get('method')}")
    return True


def status(job_id: str, with_log: bool = False, log_lines: int = 200) -> dict | None:
    d = job_dir(job_id)
    if not d.is_dir():
        return None
    st = read_json(d / config.F_STATUS)
    if st is None:
        return None
    st = _reconcile(d, st, config.F_STATUS)
    st["request"] = read_json(d / config.F_JOB, {})
    st["meta"] = read_json(d / config.F_META)
    st["files"] = _files(d)
    surf = read_json(d / config.F_SURFACE_STATUS)
    st["surface_build"] = _reconcile(d, surf, config.F_SURFACE_STATUS) if surf else None
    # Side-car download statuses, so the map listing (not just the single-job
    # endpoint) shows NAIP / OSM progress and download links on each card.
    naip = read_json(d / config.F_NAIP_STATUS)
    if naip:
        st["naip_download"] = naip
    naip_paint = read_json(d / config.F_NAIP_PAINT_STATUS)
    if naip_paint:
        st["naip_paint"] = naip_paint
    osm = read_json(d / config.F_OSM_STATUS)
    if osm:
        st["osm"] = osm
    if with_log:
        try:
            lines = (d / config.F_LOG).read_text().splitlines()
        except OSError:
            lines = []
        st["log"] = lines[-log_lines:]
    return st


def _reconcile(d: Path, st: dict, status_file: str) -> dict:
    """Detect workers that died without writing a terminal status.

    Without this a killed worker (OOM, machine sleep, kill -9) leaves the job
    stuck on "running" forever and the UI spins.
    """
    if st.get("state") not in ACTIVE_STATES:
        return st
    pid = st.get("pid")
    if not pid:
        return st
    try:
        os.kill(pid, 0)
        return st                       # still alive
    except ProcessLookupError:
        pass
    except PermissionError:
        return st                       # exists, owned by someone else
    st.update({
        "state": "failed",
        "message": "Worker process exited unexpectedly (see log.txt)",
        "updated": time.time(),
    })
    write_json(d / status_file, st)
    append_log(d, "Worker process vanished — marking job failed")
    return st


def _files(d: Path) -> list[dict]:
    out = []
    for name in (config.F_COPC, config.F_LAZ):
        p = d / name
        if p.exists():
            out.append({"name": name, "bytes": p.stat().st_size})
    # Every per-method surface (surface_dsm.ply, surface_lod2.glb, …) plus the
    # DSM method's own rasterised grid (surface_dsm_grid.tif).
    for p in (sorted(d.glob("surface_*.ply")) + sorted(d.glob("surface_*.glb"))
              + sorted(d.glob("surface_*.tif"))):
        out.append({"name": p.name, "bytes": p.stat().st_size})
    # OSM vector exports (GeoJSON + shapefile bundle).
    for name in ("osm_roads.geojson", "osm_polygons.geojson", config.F_OSM_ZIP):
        p = d / name
        if p.exists():
            out.append({"name": p.name, "bytes": p.stat().st_size})
    return out


def listing() -> list[dict]:
    jobs = []
    for d in sorted(config.JOBS_DIR.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        st = status(d.name)
        if st:
            jobs.append(st)
    return jobs


def active_count() -> int:
    return sum(1 for j in listing() if j.get("state") in ACTIVE_STATES)


def cancel(job_id: str) -> bool:
    """Cancel whichever phase is active — download or surface build."""
    d = job_dir(job_id)
    if not d.is_dir():
        return False
    (d / config.F_CANCEL).touch()
    append_log(d, "Cancellation requested")
    hit = False
    for status_file in (config.F_STATUS, config.F_SURFACE_STATUS):
        st = read_json(d / status_file, {}) or {}
        if st.get("state") not in ACTIVE_STATES:
            continue
        hit = True
        pid = st.get("pid")
        if pid:
            # SIGTERM the worker's process group; the worker also polls for the
            # CANCEL file so it can stop cleanly between tiles.
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        st.update({"state": "cancelled", "message": "Cancelled", "updated": time.time()})
        write_json(d / status_file, st)
    return hit or True


def delete(job_id: str) -> bool:
    import shutil
    d = job_dir(job_id)
    if not d.is_dir():
        return False
    st = read_json(d / config.F_STATUS, {}) or {}
    if st.get("state") in ACTIVE_STATES:
        cancel(job_id)
        time.sleep(0.4)
    shutil.rmtree(d, ignore_errors=True)
    return True
