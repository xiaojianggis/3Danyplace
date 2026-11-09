"""
LiDAR Studio API + static server.

    python -m uvicorn backend.app:app --reload --port 8000

Routes
    /                       map UI (draw a rectangle, queue a download)
    /viewer                 Potree viewer for a finished job
    /api/*                  JSON API
    /files/{job}/{file}     range-capable delivery of COPC / LAZ / PLY
    /potree/*               the built Potree library
"""

from __future__ import annotations

import datetime
import mimetypes
import re
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from shapely.geometry import box

from . import config, jobs, patches, public

app = FastAPI(title="LiDAR Studio", version="1.0")

RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
CHUNK = 1 << 20


# ─────────────────────────────────────────────────────────────────────────────
# Request models
# ─────────────────────────────────────────────────────────────────────────────
class BBox(BaseModel):
    bbox: list[float] = Field(..., min_length=4, max_length=4,
                              description="[west, south, east, north] in WGS84")


class QuoteRequest(BBox):
    detail: str = config.DEFAULT_DETAIL


class JobRequest(BBox):
    """A download job — fetch the LiDAR point cloud. Meshing is a separate step."""
    name: str | None = None
    surveys: list[str] = Field(default_factory=list)
    detail: str = config.DEFAULT_DETAIL
    denoise: bool = True
    keep_plain_laz: bool = True
    wgs84_align: bool = config.WGS84_ALIGN


class SurfaceRequest(BaseModel):
    """Build a 3D surface from an already-downloaded job."""
    method: str = config.DEFAULT_SURFACE_METHOD
    surface_sample_m: float = config.SURFACE_SAMPLE_M


def _validate_bbox(bbox: list[float]) -> tuple[float, float, float, float]:
    w, s, e, n = bbox
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        raise HTTPException(400, "Rectangle is degenerate or outside WGS84 bounds")
    return w, s, e, n


def _area_km2(w: float, s: float, e: float, n: float) -> float:
    import geopandas as gpd
    return float(gpd.GeoSeries([box(w, s, e, n)], crs=4326)
                 .to_crs("EPSG:6933").area.iloc[0] / 1e6)


# ─────────────────────────────────────────────────────────────────────────────
# Config + catalogue
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/api/config")
def api_config() -> dict:
    return {
        "mapbox_token":   config.MAPBOX_TOKEN,
        "has_token":      bool(config.MAPBOX_TOKEN),
        "public_mode":    public.PUBLIC,
        "map_center":     list(config.MAP_CENTER),
        "map_zoom":       config.MAP_ZOOM,
        "detail_levels":  config.DETAIL_LEVELS,
        "default_detail": config.DEFAULT_DETAIL,
        "max_area_km2":   config.MAX_AREA_KM2,
        "max_est_points": config.MAX_EST_POINTS,
        "surface_sample_m": config.SURFACE_SAMPLE_M,
        "default_surface_method": config.DEFAULT_SURFACE_METHOD,
        "surface_methods": ["dsm"] if public.PUBLIC else list(config.SURFACE_METHODS),
    }


@app.get("/api/coverage")
def api_coverage(w: float = Query(...), s: float = Query(...),
                 e: float = Query(...), n: float = Query(...)) -> dict:
    _validate_bbox([w, s, e, n])
    return patches.coverage_geojson(w, s, e, n)


@app.post("/api/quote")
def api_quote(req: QuoteRequest) -> dict:
    """What's available for this rectangle, and how big will it be?

    Called every time the user finishes drawing, so the UI can show real
    numbers before anything is downloaded.
    """
    w, s, e, n = _validate_bbox(req.bbox)
    area = _area_km2(w, s, e, n)
    surveys = patches.surveys_for_bbox(w, s, e, n)
    resolution = config.DETAIL_LEVELS.get(req.detail, config.DETAIL_LEVELS["high"])

    for sv in surveys:
        native = sv.get("density") or 2.0
        # EPT `resolution` caps the returned spacing, so effective density is
        # the lesser of the survey's own density and 1/resolution².
        capped = native if resolution <= 0 else min(native, 1.0 / (resolution ** 2))
        sv["est_points"] = int(area * 1e6 * capped * sv["coverage"])

    est = surveys[0]["est_points"] if surveys else 0
    blockers = []
    if area > config.MAX_AREA_KM2:
        blockers.append(f"Rectangle is {area:.1f} km²; the limit is "
                        f"{config.MAX_AREA_KM2:g} km². Draw a smaller area.")
    if est > config.MAX_EST_POINTS:
        blockers.append(f"Estimated {est / 1e6:.0f}M points exceeds the "
                        f"{config.MAX_EST_POINTS / 1e6:.0f}M limit. Lower the "
                        f"detail level or draw a smaller area.")
    if not surveys:
        blockers.append("No USGS 3DEP LiDAR survey covers this rectangle.")

    return {
        "area_km2":   round(area, 3),
        "detail":     req.detail,
        "resolution": resolution,
        "surveys":    surveys,
        "est_points": est,
        "blockers":   blockers,
        "ok":         not blockers,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Jobs
# ─────────────────────────────────────────────────────────────────────────────
@app.post("/api/jobs")
def api_create_job(req: JobRequest, request: Request) -> dict:
    w, s, e, n = _validate_bbox(req.bbox)
    area = _area_km2(w, s, e, n)
    if area > config.MAX_AREA_KM2:
        raise HTTPException(400, f"Rectangle is {area:.1f} km²; limit is "
                                 f"{config.MAX_AREA_KM2:g} km²")
    if req.detail not in config.DETAIL_LEVELS:
        raise HTTPException(400, f"Unknown detail level {req.detail!r}")

    surveys = req.surveys
    if not surveys:
        available = patches.surveys_for_bbox(w, s, e, n)
        if not available:
            raise HTTPException(400, "No USGS 3DEP survey covers this rectangle")
        surveys = [available[0]["name"]]

    if public.PUBLIC:
        quote = api_quote(QuoteRequest(bbox=[w, s, e, n], detail=req.detail))
        available = {sv['name']: sv for sv in quote['surveys']}
        if len(surveys) != 1 or surveys[0] not in available:
            raise HTTPException(400, 'Select one survey covering this rectangle')
        if available[surveys[0]]['est_points'] > config.MAX_EST_POINTS:
            raise HTTPException(400, 'Too many points. Draw a smaller rectangle or lower detail.')

    job_id = public.create_request(request, {**req.model_dump(), "bbox": [w, s, e, n],
                          "surveys": surveys, "area_km2": round(area, 3)})
    _pump()
    return {"id": job_id, "state": "queued", "surveys": surveys}


@app.post("/api/jobs/{job_id}/surface")
def api_build_surface(job_id: str, req: SurfaceRequest) -> dict:
    """Build (or rebuild) a 3D surface from a downloaded job's point cloud."""
    if public.PUBLIC and (req.method != 'dsm' or not 0.3 <= req.surface_sample_m <= 10):
        raise HTTPException(400, 'The public tool supports DSM surfaces at 0.3–10 metre resolution')
    if req.method not in ("dsm", "poisson", "lod1", "lod2", "city3d"):
        raise HTTPException(400, f"Unknown surface method {req.method!r}")
    try:
        st = jobs.status(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if st is None:
        raise HTTPException(404, "No such job")
    if st.get("state") != "done":
        raise HTTPException(409, "Download not finished yet")
    build = st.get("surface_build") or {}
    if build.get("state") in ("queued", "running"):
        raise HTTPException(409, "A surface build is already in progress")
    jobs.request_surface(job_id, req.model_dump())
    _pump()
    return {"ok": True, "method": req.method}


@app.get("/api/jobs")
def api_jobs(request: Request) -> list[dict]:
    listing = jobs.listing()
    if public.PUBLIC:
        listing = [j for j in listing if public.owner(j['id']) == request.state.lidar_owner]
    return listing


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str) -> dict:
    try:
        st = jobs.status(job_id, with_log=True)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if st is None:
        raise HTTPException(404, "No such job")
    # Attach NAIP download / paint status when files exist
    try:
        d = jobs.job_dir(job_id)
        naip_st = jobs.read_json(d / config.F_NAIP_STATUS)
        if naip_st:
            st["naip_download"] = naip_st
        naip_paint_st = jobs.read_json(d / config.F_NAIP_PAINT_STATUS)
        if naip_paint_st:
            st["naip_paint"] = naip_paint_st
        osm_st = jobs.read_json(d / config.F_OSM_STATUS)
        if osm_st:
            st["osm"] = osm_st
    except Exception:  # noqa: BLE001
        pass
    return st


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel(job_id: str) -> dict:
    try:
        ok = jobs.cancel(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if not ok:
        raise HTTPException(404, "No such job")
    _pump()
    return {"ok": True}


@app.delete("/api/jobs/{job_id}")
def api_delete(job_id: str) -> dict:
    try:
        ok = jobs.delete(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if not ok:
        raise HTTPException(404, "No such job")
    _pump()
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────────
# NAIP imagery — download + point-cloud colorization
# ─────────────────────────────────────────────────────────────────────────────

def _run_naip(job_id: str) -> None:
    """Background thread: download NAIP for a job's bbox."""
    try:
        d = jobs.job_dir(job_id)
    except ValueError:
        return
    status_p = d / config.F_NAIP_STATUS

    def _set(**kw: object) -> None:
        st = jobs.read_json(status_p, {}) or {}
        st.update(kw)
        st["updated"] = time.time()
        jobs.write_json(status_p, st)

    _set(state="running", message="Querying NAIP catalogue…")
    try:
        job_req  = jobs.read_json(d / config.F_JOB,  {}) or {}
        job_meta = jobs.read_json(d / config.F_META, {}) or {}
        bbox = job_meta.get("bbox") or job_req.get("bbox")
        if not bbox or len(bbox) != 4:
            raise ValueError("Job has no valid bbox")
        target_crs = job_meta.get("crs")   # e.g. "EPSG:32618"

        from . import naip as naip_mod
        _set(message="Downloading NAIP RGB tiles…")
        meta = naip_mod.download_naip_rgb(*bbox, job_dir=d, target_crs=target_crs,
                                          datum_shift=job_meta.get("datum_shift"))
        _set(state="done",
             message=f"NAIP ready · {meta.get('year', '?')} · "
                     f"{meta['width']}×{meta['height']} px",
             meta=meta)
    except Exception as exc:  # noqa: BLE001
        _set(state="failed", message=str(exc))


def _run_naip_paint(job_id: str) -> None:
    """Background thread: colour point cloud with NAIP RGB values."""
    try:
        d = jobs.job_dir(job_id)
    except ValueError:
        return
    status_p = d / config.F_NAIP_PAINT_STATUS

    def _set(**kw: object) -> None:
        st = jobs.read_json(status_p, {}) or {}
        st.update(kw)
        st["updated"] = time.time()
        jobs.write_json(status_p, st)

    _set(state="running", message="Colorizing points with NAIP RGB…")
    try:
        from . import naip as naip_mod
        copc_name = naip_mod.paint_points_naip(d)
        _set(state="done",
             message="Points painted with NAIP imagery",
             copc=copc_name)
    except Exception as exc:  # noqa: BLE001
        _set(state="failed", message=str(exc))


# ─────────────────────────────────────────────────────────────────────────────
# OSM vectors — streets + polygon features for the AOI (GeoJSON + Shapefile)
# ─────────────────────────────────────────────────────────────────────────────

def _run_osm(job_id: str) -> None:
    """Background thread: fetch OSM roads + polygons for a job's bbox."""
    try:
        d = jobs.job_dir(job_id)
    except ValueError:
        return
    status_p = d / config.F_OSM_STATUS

    class _Rep:
        def log(self, m): jobs.append_log(d, m)
        def step(self, _s, _p, m):
            st = jobs.read_json(status_p, {}) or {}
            st.update(state="running", message=m, updated=time.time())
            jobs.write_json(status_p, st)

    try:
        job_req  = jobs.read_json(d / config.F_JOB,  {}) or {}
        job_meta = jobs.read_json(d / config.F_META, {}) or {}
        bbox = job_meta.get("bbox") or job_req.get("bbox")
        if not bbox or len(bbox) != 4:
            raise ValueError("Job has no valid bbox")
        from . import osm as osm_mod
        meta = osm_mod.download_osm(*bbox, job_dir=d, rep=_Rep())
        c = meta.get("counts", {})
        jobs.write_json(status_p, {
            "state": "done",
            "message": f"OSM ready · {c.get('roads', 0)} roads · "
                       f"{c.get('polygons', 0)} polygons",
            "meta": meta, "updated": time.time(),
        })
    except Exception as exc:  # noqa: BLE001
        jobs.write_json(status_p, {
            "state": "failed", "message": str(exc), "updated": time.time()})


@app.post("/api/jobs/{job_id}/osm")
def api_osm_download(job_id: str) -> dict:
    """Fetch OSM streets + polygon features for this job's bbox."""
    try:
        d = jobs.job_dir(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if not d.is_dir():
        raise HTTPException(404, "No such job")
    status_p = d / config.F_OSM_STATUS
    current = jobs.read_json(status_p)
    if current and current.get("state") in ("running", "queued"):
        raise HTTPException(409, "OSM download already in progress")
    jobs.write_json(status_p, {"state": "queued", "message": "Queued",
                               "updated": time.time()})
    threading.Thread(target=_run_osm, args=(job_id,), daemon=True).start()
    return {"ok": True, "state": "queued"}


@app.get("/api/jobs/{job_id}/osm")
def api_osm_status(job_id: str) -> dict:
    try:
        d = jobs.job_dir(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if not d.is_dir():
        raise HTTPException(404, "No such job")
    return jobs.read_json(d / config.F_OSM_STATUS) or {"state": "none"}


@app.post("/api/jobs/{job_id}/naip")
def api_naip_download(job_id: str) -> dict:
    """Start a NAIP imagery download for this job's bbox."""
    try:
        d = jobs.job_dir(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if not d.is_dir():
        raise HTTPException(404, "No such job")

    status_p = d / config.F_NAIP_STATUS
    current = jobs.read_json(status_p)
    if current and current.get("state") in ("running", "queued"):
        raise HTTPException(409, "NAIP download already in progress")

    jobs.write_json(status_p, {
        "state": "queued", "message": "Queued", "updated": time.time()
    })
    threading.Thread(target=_run_naip, args=(job_id,), daemon=True).start()
    return {"ok": True, "state": "queued"}


@app.get("/api/jobs/{job_id}/naip")
def api_naip_status(job_id: str) -> dict:
    """Return the current NAIP download/paint status for a job."""
    try:
        d = jobs.job_dir(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if not d.is_dir():
        raise HTTPException(404, "No such job")

    st = jobs.read_json(d / config.F_NAIP_STATUS)
    paint_st = jobs.read_json(d / config.F_NAIP_PAINT_STATUS)
    return {
        "download": st or {"state": "none"},
        "paint":    paint_st or {"state": "none"},
    }


@app.post("/api/jobs/{job_id}/naip/paint")
def api_naip_paint(job_id: str) -> dict:
    """Colour this job's point cloud with NAIP RGB, write a new COPC."""
    try:
        d = jobs.job_dir(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if not d.is_dir():
        raise HTTPException(404, "No such job")
    if not (d / config.F_NAIP_TIF).exists():
        raise HTTPException(409, "Download NAIP imagery first")
    if not (d / config.F_LAZ).exists():
        raise HTTPException(409,
            "No plain LAZ file found — enable 'Keep plain .laz' when downloading")

    status_p = d / config.F_NAIP_PAINT_STATUS
    current = jobs.read_json(status_p)
    if current and current.get("state") in ("running", "queued"):
        raise HTTPException(409, "Paint job already in progress")

    jobs.write_json(status_p, {
        "state": "queued", "message": "Queued", "updated": time.time()
    })
    threading.Thread(target=_run_naip_paint, args=(job_id,), daemon=True).start()
    return {"ok": True, "state": "queued"}


# ─────────────────────────────────────────────────────────────────────────────
# Sun path — NOAA/NREL solar geometry for the 3D viewer overlay
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/api/jobs/{job_id}/solar")
def api_solar(job_id: str, date: str | None = Query(None),
              tz_offset: float | None = Query(None)) -> dict:
    """Sun-path diagram data for a job's location: reference arcs for the
    year's solstices/equinox, the selected day's arc, and (if the selected
    day is today) the current sun position."""
    try:
        st = jobs.status(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if st is None:
        raise HTTPException(404, "No such job")

    meta = st.get("meta") or {}
    centre = meta.get("centre")
    if not centre:
        raise HTTPException(409, "Job has no location yet — wait for the download to finish")
    lon, lat = centre

    elevation_m = 0.0
    b = meta.get("bounds_utm") or {}
    if b.get("minz") is not None and b.get("maxz") is not None:
        elevation_m = (b["minz"] + b["maxz"]) / 2

    parsed_date = None
    if date:
        try:
            parsed_date = datetime.date.fromisoformat(date)
        except ValueError:
            raise HTTPException(400, "date must be YYYY-MM-DD")

    from . import solar as solar_mod
    try:
        return solar_mod.sun_diagram(lat, lon, elevation_m=elevation_m,
                                     date=parsed_date, tz_offset=tz_offset)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"Solar calculation failed: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# Queue pump — keeps at most MAX_CONCURRENT_JOBS workers alive
# ─────────────────────────────────────────────────────────────────────────────
_pump_lock = threading.Lock()


def _pump() -> None:
    with _pump_lock:
        listing = jobs.listing()
        # Downloads and surface builds share the concurrency budget.
        running = sum(1 for j in listing if j.get("state") == "running") \
            + sum(1 for j in listing
                  if (j.get("surface_build") or {}).get("state") == "running")

        dl_queued = sorted((j for j in listing if j.get("state") == "queued"),
                           key=lambda j: j.get("created", 0))
        sf_queued = [j for j in listing
                     if (j.get("surface_build") or {}).get("state") == "queued"]

        for j in dl_queued:
            if running >= config.MAX_CONCURRENT_JOBS:
                return
            if jobs.start(j["id"]):
                running += 1
        for j in sf_queued:
            if running >= config.MAX_CONCURRENT_JOBS:
                return
            if jobs.start_surface(j["id"]):
                running += 1


def _pump_loop() -> None:
    while True:
        try:
            _pump()
        except Exception:                                  # noqa: BLE001
            pass
        time.sleep(3)


@app.on_event("startup")
def _startup() -> None:
    threading.Thread(target=_pump_loop, daemon=True).start()
    # Warm the catalogue in the background so the first /api/quote is instant.
    threading.Thread(target=patches.catalogue, daemon=True).start()


# ─────────────────────────────────────────────────────────────────────────────
# Range-capable file delivery (Potree streams COPC with HTTP range requests)
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/files/{job_id}/{filename}")
def api_file(job_id: str, filename: str, request: Request, download: int = 0):
    try:
        d = jobs.job_dir(job_id)
    except ValueError:
        raise HTTPException(400, "Bad job id")
    if "/" in filename or ".." in filename:
        raise HTTPException(400, "Bad file name")
    path = (d / filename).resolve()
    if not str(path).startswith(str(d.resolve())) or not path.is_file():
        raise HTTPException(404, "No such file")

    size = path.stat().st_size
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    disposition = ("attachment" if download else "inline") + f'; filename="{path.name}"'
    common = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": disposition,
        "Cache-Control": "no-cache",
    }

    range_header = request.headers.get("range")
    if not range_header:
        return FileResponse(path, media_type=media, headers=common)

    m = RANGE_RE.fullmatch(range_header.strip())
    if not m:
        raise HTTPException(416, "Malformed Range header")
    start_s, end_s = m.groups()
    if start_s:
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    else:                                   # suffix range: bytes=-N
        if not end_s:
            raise HTTPException(416, "Malformed Range header")
        start = max(0, size - int(end_s))
        end = size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})

    def body():
        remaining = end - start + 1
        with open(path, "rb") as f:
            f.seek(start)
            while remaining > 0:
                chunk = f.read(min(CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        body(), status_code=206, media_type=media,
        headers={**common,
                 "Content-Range": f"bytes {start}-{end}/{size}",
                 "Content-Length": str(end - start + 1)},
    )


# ─────────────────────────────────────────────────────────────────────────────
# Pages + static assets
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/")
def index() -> FileResponse:
    return FileResponse(config.FRONTEND_DIR / "index.html")


@app.get("/viewer")
def viewer() -> FileResponse:
    return FileResponse(config.FRONTEND_DIR / "viewer.html")


@app.get("/healthz")
def healthz() -> JSONResponse:
    return JSONResponse({"ok": True, "jobs": len(list(config.JOBS_DIR.iterdir()))})


def _mount(url: str, path: Path, name: str) -> None:
    if path.is_dir():
        app.mount(url, StaticFiles(directory=str(path)), name=name)


_mount("/static", config.FRONTEND_DIR, "static")
_mount("/potree/build", config.POTREE_DIR / "build", "potree_build")
_mount("/potree/libs", config.POTREE_DIR / "libs", "potree_libs")

public.install(app)
