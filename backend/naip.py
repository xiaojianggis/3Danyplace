"""
NAIP (National Agricultural Imagery Program) support.

download_naip_rgb  — stream RGB tiles from Microsoft Planetary Computer STAC,
                     clip to a bbox, reproject to the job's UTM CRS, and save
                     naip_rgb.tif + naip_rgb.png + naip_meta.json.

paint_points_naip  — use PDAL filters.colorization to colour every LAZ point
                     with the NAIP pixel at its (X, Y) position, then convert
                     the result to a COPC so Potree can stream it.

Both functions are called from background threads in app.py.
"""

from __future__ import annotations

import gc
import json
import math
import subprocess
from pathlib import Path

from . import config

STAC_URL = "https://planetarycomputer.microsoft.com/api/stac/v1"
# NAIP is leaf-on/summer imagery in most states already, but a handful of
# states fly in spring/fall; when a year has a mix of acquisition months we
# still prefer the ones falling in this window.
SUMMER_MONTHS = {5, 6, 7, 8, 9}
MAX_TILES = 10


# ─────────────────────────────────────────────────────────────────────────────
# NAIP download
# ─────────────────────────────────────────────────────────────────────────────

def _pick_tiles(items: list) -> tuple[list, int | None]:
    """Choose the most-recent-year, summer-preferred tiles covering the bbox.

    Returns (chosen_items, year). Items without a usable acquisition date are
    only used as a last resort (year=None), since we can't rank them.
    """
    dated = [it for it in items if it.datetime is not None]
    if not dated:
        return items[:MAX_TILES], None

    years = sorted({it.datetime.year for it in dated}, reverse=True)
    latest_year = years[0]
    same_year = [it for it in dated if it.datetime.year == latest_year]

    summer = [it for it in same_year if it.datetime.month in SUMMER_MONTHS]
    chosen = summer if summer else same_year
    return chosen[:MAX_TILES], latest_year


def _image_href(item) -> str:
    asset = item.assets.get("image")
    if asset is None:
        # Fall back to any GeoTIFF-like asset if the schema ever changes.
        for a in item.assets.values():
            if "tiff" in (a.media_type or "").lower():
                asset = a
                break
    if asset is None:
        raise ValueError(f"NAIP item {item.id} has no readable image asset")
    return asset.href


def download_naip_rgb(
    w: float, s: float, e: float, n: float,
    job_dir: Path,
    target_crs: str | None = None,
    datum_shift: tuple[float, float] | None = None,
) -> dict:
    """Download NAIP RGB (bands 1–3 only) for a WGS84 bounding box.

    Queries the Planetary Computer STAC catalogue, picks the most recent
    year's tiles (preferring summer/leaf-on acquisitions when a year has a
    mix of dates), mosaics them directly into *target_crs* via WarpedVRT (so
    there is exactly one reprojection, not a chain of them), clips to *bbox*,
    and writes three files to *job_dir*:
        naip_rgb.tif   clipped 3-band GeoTIFF (LZW compressed)
        naip_rgb.png   8-bit preview (percentile-stretched for web display)
        naip_meta.json bounds (in target_crs), image size, year, tile count

    Returns the meta dict (identical to what is written to naip_meta.json).
    """
    try:
        import numpy as np
        import rasterio
        import rasterio.crs as rio_crs
        from rasterio.merge import merge
        from rasterio.vrt import WarpedVRT
        from rasterio.warp import transform_bounds, reproject
        from rasterio.enums import Resampling
        from affine import Affine
        import pystac_client
        import planetary_computer
    except ImportError as exc:
        raise RuntimeError(
            f"Missing dependency ({exc}). "
            "Install with: pip install planetary-computer pystac-client rasterio"
        ) from exc

    # ── 1. Query STAC ────────────────────────────────────────────────────────
    catalog = pystac_client.Client.open(STAC_URL, modifier=planetary_computer.sign_inplace)
    search = catalog.search(collections=["naip"], bbox=[w, s, e, n], max_items=60)
    items = list(search.items())
    if not items:
        raise ValueError(
            "No NAIP imagery found for this area. "
            "NAIP covers only the contiguous United States."
        )

    chosen, year = _pick_tiles(items)
    if not chosen:
        raise ValueError("No usable NAIP tiles for this area.")

    # ── 2. Destination CRS + bbox, computed once, directly from WGS84 ────────
    if target_crs:
        dst_crs = rio_crs.CRS.from_string(
            target_crs if ":" in target_crs else f"EPSG:{target_crs}"
        )
    else:
        with rasterio.open(_image_href(chosen[0])) as probe:
            dst_crs = probe.crs

    xmin, ymin, xmax, ymax = transform_bounds("EPSG:4326", dst_crs, w, s, e, n, densify_pts=21)
    if not all(math.isfinite(v) for v in (xmin, ymin, xmax, ymax)) or xmin >= xmax or ymin >= ymax:
        raise ValueError("Could not project this bounding box into the NAIP CRS.")

    # ── 3. Wrap every source tile in a WarpedVRT so it reads *already* in
    #      dst_crs — merge() then just mosaics matching-CRS rasters, with no
    #      further reprojection math needed. ─────────────────────────────────
    datasets: list = []
    vrts: list = []
    try:
        for item in chosen:
            ds = rasterio.open(_image_href(item))
            datasets.append(ds)
            vrts.append(WarpedVRT(ds, crs=dst_crs, resampling=Resampling.bilinear))

        mosaic, mosaic_tf = merge(
            vrts, bounds=(xmin, ymin, xmax, ymax), indexes=[1, 2, 3], nodata=0,
        )
    finally:
        for v in vrts:
            v.close()
        for ds in datasets:
            ds.close()

    final_h, final_w = mosaic.shape[1], mosaic.shape[2]
    if final_h == 0 or final_w == 0:
        raise ValueError("NAIP mosaic came back empty for this area — try a different rectangle.")
    if mosaic.dtype.kind == "f" and not np.isfinite(mosaic).all():
        raise ValueError("NAIP mosaic contains invalid pixel values for this area.")

    final, final_tf, final_crs = mosaic, mosaic_tf, dst_crs

    # ── 4. Cap output at 4096×4096 (browser texture size) — plain affine
    #      rescale, no calculate_default_transform (that's for CRS changes,
    #      not resampling within one CRS, and is what produced NaN before). ──
    if final_h > 4096 or final_w > 4096:
        scale = min(4096 / final_h, 4096 / final_w)
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError("Invalid NAIP mosaic dimensions — try a smaller rectangle.")
        new_h = max(1, round(final_h * scale))
        new_w = max(1, round(final_w * scale))
        new_tf = final_tf * Affine.scale(final_w / new_w, final_h / new_h)

        resized = np.zeros((3, new_h, new_w), dtype=final.dtype)
        for i in range(3):
            reproject(
                source=final[i], destination=resized[i],
                src_transform=final_tf, src_crs=final_crs,
                dst_transform=new_tf, dst_crs=final_crs,
                resampling=Resampling.bilinear,
            )
        final, final_tf, final_h, final_w = resized, new_tf, new_h, new_w

    # NAIP is NAD83-based imagery reprojected into the (WGS84-labelled) job CRS,
    # so it carries the same ~1 m NAD83 offset as the raw LiDAR. Apply the job's
    # datum shift to the raster origin so the imagery stays registered to the
    # datum-aligned point cloud (and to web basemaps).
    if datum_shift and (datum_shift[0] or datum_shift[1]):
        from affine import Affine
        dx, dy = datum_shift
        final_tf = Affine(final_tf.a, final_tf.b, final_tf.c + dx,
                          final_tf.d, final_tf.e, final_tf.f + dy)

    # ── 5. Write GeoTIFF ─────────────────────────────────────────────────────
    tif_path = job_dir / config.F_NAIP_TIF
    with rasterio.open(
        tif_path, "w",
        driver="GTiff", count=3,
        height=final_h, width=final_w,
        dtype=final.dtype,
        crs=final_crs, transform=final_tf,
        compress="lzw",
    ) as dst:
        dst.write(final)

    # Bounds in the output CRS  (left, bottom, right, top)
    bounds_tuple = rasterio.transform.array_bounds(final_h, final_w, final_tf)

    # ── 6. Write 8-bit PNG for viewer texture ─────────────────────────────────
    def _to_u8(arr: "np.ndarray") -> "np.ndarray":
        valid = arr[arr > 0]
        if valid.size == 0:
            return arr.clip(0, 255).astype(np.uint8)
        lo, hi = np.percentile(valid, [2, 98])
        return np.clip((arr.astype(np.float32) - lo) / max(hi - lo, 1.0) * 255,
                       0, 255).astype(np.uint8)

    rgb_u8 = np.stack([_to_u8(final[i]) for i in range(3)], axis=0)
    png_path = job_dir / config.F_NAIP_PNG
    with rasterio.open(
        png_path, "w",
        driver="PNG", count=3,
        height=final_h, width=final_w,
        dtype=np.uint8,
    ) as dst:
        dst.write(rgb_u8)

    # ── 7. Write metadata ────────────────────────────────────────────────────
    epsg = final_crs.to_epsg()
    months = sorted({it.datetime.month for it in chosen if it.datetime})
    meta = {
        "tif":    config.F_NAIP_TIF,
        "png":    config.F_NAIP_PNG,
        "crs":    f"EPSG:{epsg}" if epsg else str(final_crs),
        "width":  final_w,
        "height": final_h,
        "year":   year,
        "months": months,
        "summer": bool(months) and all(m in SUMMER_MONTHS for m in months),
        "tiles":  len(chosen),
        "bounds": {
            "minx": bounds_tuple[0],
            "miny": bounds_tuple[1],
            "maxx": bounds_tuple[2],
            "maxy": bounds_tuple[3],
        },
    }
    (job_dir / config.F_NAIP_META).write_text(json.dumps(meta))
    return meta


# ─────────────────────────────────────────────────────────────────────────────
# Point-cloud colorization
# ─────────────────────────────────────────────────────────────────────────────

def paint_points_naip(job_dir: Path) -> str:
    """Colour every point in the job's LAZ with its NAIP RGB pixel.

    Uses PDAL's filters.colorization, which samples a raster at each point's
    (X, Y) and writes the value into the Red/Green/Blue fields.  The raster
    (naip_rgb.tif) must already be in the same CRS as the point cloud — the
    download step reprojects it there.

    Output: points.naip.copc.laz   (COPC so Potree can stream it)
    Returns the output filename.
    """
    import pdal

    laz = job_dir / config.F_LAZ
    tif = job_dir / config.F_NAIP_TIF

    if not laz.exists():
        raise FileNotFoundError(
            "LAZ file not found. Enable 'Keep plain .laz' when downloading."
        )
    if not tif.exists():
        raise FileNotFoundError("NAIP GeoTIFF not found. Download NAIP imagery first.")

    painted_laz  = job_dir / "points.naip.laz"
    painted_copc = job_dir / config.F_NAIP_COPC

    # filters.colorization samples raster bands at each point's XY.
    # Scale 8-bit NAIP (0-255) → 16-bit LAS RGB (0-65535) with ×256.
    pipeline_json = json.dumps({"pipeline": [
        {
            "type": "readers.las",
            "filename": str(laz),
        },
        {
            "type": "filters.colorization",
            "raster": str(tif),
            "dimensions": "Red:1:256.0, Green:2:256.0, Blue:3:256.0",
        },
        {
            "type": "writers.las",
            "filename": str(painted_laz),
            "compression": "true",
            "minor_version": "2",
            "dataformat_id": "3",   # format 3 = XYZ + GPS time + RGB
        },
    ]})

    pipe = pdal.Pipeline(pipeline_json)
    pipe.execute()
    del pipe
    gc.collect()

    # Convert intermediate LAZ to COPC so Potree can stream it via HTTP ranges
    result = subprocess.run(
        ["pdal", "translate",
         str(painted_laz), str(painted_copc),
         "--writers.copc.forward=all"],
        capture_output=True, text=True,
    )
    painted_laz.unlink(missing_ok=True)

    if result.returncode != 0:
        raise RuntimeError(
            f"COPC conversion failed: {result.stderr or result.stdout}"
        )

    return config.F_NAIP_COPC
