"""
USGS 3DEP EPT survey catalogue.

Loads resources.geojson (the same file download_town_lidar.py uses), builds a
spatial index over it, and answers two questions the UI needs:

  * which surveys cover this rectangle, and how good is each one?
  * what footprints should I draw on the map for the current viewport?
"""

from __future__ import annotations

import json
import re
import threading
from functools import lru_cache
from typing import Any

import geopandas as gpd
import pandas as pd
import requests
from shapely.geometry import box

from . import config

_LOCK = threading.Lock()
_GDF: gpd.GeoDataFrame | None = None

_YEAR_RE = re.compile(r"(19|20)\d{2}")


# ─────────────────────────────────────────────────────────────────────────────
# Catalogue loading
# ─────────────────────────────────────────────────────────────────────────────
def ensure_resources(force: bool = False) -> None:
    """Download resources.geojson into the cache if it isn't there yet."""
    path = config.RESOURCES_PATH
    if path.exists() and path.stat().st_size > 1_000_000 and not force:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with requests.get(config.RESOURCES_URL, stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    tmp.replace(path)


def catalogue() -> gpd.GeoDataFrame:
    """Lazily load + cache the survey footprints (EPSG:4326).

    Adds derived columns the UI ranks on:
      area_km2, density (points/m2), year.
    """
    global _GDF
    with _LOCK:
        if _GDF is not None:
            return _GDF
        ensure_resources()
        gdf = gpd.read_file(config.RESOURCES_PATH)
        gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].copy()
        # Repair the handful of self-intersecting footprints in the index so
        # .intersects() can never raise mid-request.
        invalid = ~gdf.geometry.is_valid
        if invalid.any():
            gdf.loc[invalid, "geometry"] = gdf.loc[invalid, "geometry"].make_valid()

        # Equal-area projection for an honest points/m2 figure.
        area_m2 = gdf.geometry.to_crs("EPSG:6933").area
        gdf["area_km2"] = (area_m2 / 1e6).round(2)
        gdf["density"] = (gdf["count"] / area_m2.where(area_m2 > 0)).round(3)
        gdf["year"] = gdf["name"].map(_year_of)
        if "url" not in gdf.columns:
            gdf["url"] = gdf["name"].map(ept_url)
        gdf["url"] = gdf["url"].fillna(gdf["name"].map(ept_url))
        gdf.sindex  # force-build the R-tree once, off the request path
        _GDF = gdf
        return _GDF


def _year_of(name: str) -> int | None:
    """Best-effort acquisition year from the survey name (used for ranking)."""
    years = [int(m.group()) for m in _YEAR_RE.finditer(name or "")]
    return max(years) if years else None


def ept_url(name: str) -> str:
    return f"{config.EPT_BASE_URL}/{name}/ept.json"


# ─────────────────────────────────────────────────────────────────────────────
# Queries
# ─────────────────────────────────────────────────────────────────────────────
def surveys_for_bbox(w: float, s: float, e: float, n: float) -> list[dict[str, Any]]:
    """Surveys intersecting the rectangle, best-first.

    "Best" = covers the most of the rectangle, then newest, then densest.
    That ordering is what the UI pre-selects, and it is almost always the
    survey a user actually wants.
    """
    gdf = catalogue()
    rect = box(w, s, e, n)
    hits = gdf.iloc[list(gdf.sindex.query(rect, predicate="intersects"))]
    if hits.empty:
        return []

    rect_area = rect.area or 1e-12
    out = []
    for _, row in hits.iterrows():
        try:
            covered = row.geometry.intersection(rect).area / rect_area
        except Exception:
            covered = 0.0
        if covered <= 0:
            continue
        out.append({
            "name":     row["name"],
            "url":      row["url"],
            "points":   int(row["count"]),
            "area_km2": float(row["area_km2"]),
            "density":  None if row["density"] != row["density"] else float(row["density"]),
            "year":     None if pd.isna(row["year"]) else int(row["year"]),
            "coverage": round(float(covered), 4),
        })

    out.sort(key=lambda p: (round(p["coverage"], 2), p["year"] or 0, p["density"] or 0),
             reverse=True)
    return out


def coverage_geojson(w: float, s: float, e: float, n: float,
                     limit: int = 400) -> dict:
    """Simplified footprints for the current viewport, for the map overlay."""
    gdf = catalogue()
    rect = box(w, s, e, n)
    hits = gdf.iloc[list(gdf.sindex.query(rect, predicate="intersects"))]
    truncated = len(hits) > limit
    if truncated:
        hits = hits.nlargest(limit, "count")

    # ~1 km tolerance in degrees — plenty for an overview outline and it keeps
    # the response small even when a whole state is in view.
    simplified = hits.copy()
    simplified["geometry"] = simplified.geometry.simplify(0.01, preserve_topology=True)

    features = []
    for _, row in simplified.iterrows():
        if row.geometry.is_empty:
            continue
        features.append({
            "type": "Feature",
            "geometry": json.loads(gpd.GeoSeries([row.geometry]).to_json())["features"][0]["geometry"],
            "properties": {
                "name":     row["name"],
                "points":   int(row["count"]),
                "year":     None if pd.isna(row["year"]) else int(row["year"]),
                "density":  None if row["density"] != row["density"] else float(row["density"]),
            },
        })
    return {"type": "FeatureCollection", "features": features,
            "properties": {"truncated": truncated, "count": len(features)}}


# ─────────────────────────────────────────────────────────────────────────────
# ept.json metadata (schema / SRS / native spacing)
# ─────────────────────────────────────────────────────────────────────────────
@lru_cache(maxsize=256)
def ept_info(name: str, url: str | None = None) -> dict:
    """Fetch and cache a survey's ept.json.

    We need three things from it: the SRS the EPT bounds must be expressed in
    (hard-coded to 3857 in download_town_lidar.py — read it here so a survey
    published in a different CRS still works), whether the survey carries RGB,
    and its point count / span.
    """
    cache_file = config.EPT_CACHE / f"{name}.json"
    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text())
        except json.JSONDecodeError:
            cache_file.unlink(missing_ok=True)

    r = requests.get(url or ept_url(name), timeout=60)
    r.raise_for_status()
    info = r.json()

    schema = {d.get("name") for d in info.get("schema", [])}
    srs = info.get("srs", {}) or {}
    horiz = srs.get("horizontal") or srs.get("authority_code") or "3857"
    summary = {
        "name":     name,
        "srs_epsg": int(str(horiz)),
        "has_rgb":  {"Red", "Green", "Blue"} <= schema,
        "has_intensity": "Intensity" in schema,
        "points":   int(info.get("points", 0)),
        "span":     int(info.get("span", 256)),
        "bounds":   info.get("bounds"),
    }
    cache_file.write_text(json.dumps(summary))
    return summary
