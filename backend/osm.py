"""
OSM vector download for the drawn rectangle.

Fetches OpenStreetMap features inside the AOI straight from Overpass (osmnx's
2.x geometry consolidation is incompatible with this env's shapely, so we parse
the raw Overpass JSON ourselves) and writes them as both GeoJSON and ESRI
Shapefile:

  * roads  — every `highway` way as a LineString  (the "street map")
  * areas  — every polygonal feature (building, landuse, natural, leisure,
             amenity, water, railway, …) as a Polygon/MultiPolygon

Everything is WGS-84 (EPSG:4326). Shapefile field names are limited to 10
characters and can't hold lists, so the shapefile carries a curated attribute
subset; the GeoJSON keeps the full tag set.
"""

from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path

import geopandas as gpd
import requests
from shapely.geometry import LineString, MultiPolygon, Polygon
from shapely.ops import polygonize, unary_union

from . import config, jobs

OVERPASS_MIRRORS = [
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

# Way/relation tag keys that denote a polygonal (area) feature.
AREA_KEYS = ["building", "landuse", "natural", "leisure", "amenity", "water",
             "waterway", "railway", "man_made", "aeroway", "boundary", "place"]
# Curated attribute columns kept in the shapefile (≤10 chars, scalar values).
ROAD_COLS = ["name", "highway", "surface", "oneway", "maxspeed", "lanes", "osmid"]
AREA_COLS = ["name", "category", "value", "osmid"]


def _query(w: float, s: float, e: float, n: float) -> str:
    bb = f"{s},{w},{n},{e}"                      # Overpass order: S,W,N,E
    keys = "".join(f'way["{k}"]({bb});rel["{k}"]({bb});' for k in AREA_KEYS)
    return (f"[out:json][timeout:180];("
            f'way["highway"]({bb});'
            f"{keys});out geom;")


def _fetch(w, s, e, n, rep=None) -> dict:
    q = {"data": _query(w, s, e, n)}
    last = None
    for url in OVERPASS_MIRRORS:
        try:
            r = requests.post(url, data=q,
                              headers={"User-Agent": "LiDAR-Studio/1.0 (research)"},
                              timeout=180)
            r.raise_for_status()
            return r.json()
        except Exception as ex:                   # noqa: BLE001
            last = ex
            if rep:
                rep.log(f"OSM mirror {url.split('/')[2]} failed: {str(ex)[:80]}")
    raise RuntimeError(f"All Overpass mirrors failed: {last}")


def _way_coords(el) -> list[tuple]:
    return [(p["lon"], p["lat"]) for p in el.get("geometry", []) if "lon" in p]


def _area_category(tags: dict) -> tuple[str, str] | None:
    for k in AREA_KEYS:
        if k in tags:
            return k, str(tags[k])
    return None


def _parse(data: dict):
    """Split Overpass elements into road LineStrings and area Polygons."""
    roads, areas = [], []
    for el in data.get("elements", []):
        tags = el.get("tags", {}) or {}
        if el.get("type") == "way" and el.get("geometry"):
            coords = _way_coords(el)
            if len(coords) < 2:
                continue
            if "highway" in tags:
                roads.append((LineString(coords), tags, el.get("id")))
            elif coords[0] == coords[-1] and len(coords) >= 4 and _area_category(tags):
                try:
                    poly = Polygon(coords)
                    if poly.is_valid or (poly := poly.buffer(0)).is_valid:
                        areas.append((poly, tags, el.get("id")))
                except Exception:                 # noqa: BLE001
                    pass
        elif el.get("type") == "relation" and _area_category(tags):
            # Multipolygon: polygonise all member way geometries; subtract inner
            # rings by role when present.
            outer, inner = [], []
            for m in el.get("members", []):
                if m.get("type") != "way" or not m.get("geometry"):
                    continue
                c = _way_coords(m)
                if len(c) < 2:
                    continue
                (inner if m.get("role") == "inner" else outer).append(LineString(c))
            if not outer:
                continue
            try:
                shell = unary_union(list(polygonize(unary_union(outer))))
                if inner:
                    holes = unary_union(list(polygonize(unary_union(inner))))
                    shell = shell.difference(holes)
                if not shell.is_empty:
                    areas.append((shell, tags, el.get("id")))
            except Exception:                     # noqa: BLE001
                pass
    return roads, areas


def _to_gdf(rows, curated_cols, kind: str) -> gpd.GeoDataFrame:
    """Build a GeoDataFrame; full tags as columns, geometry in EPSG:4326."""
    records, geoms = [], []
    for geom, tags, osmid in rows:
        rec = dict(tags)
        rec["osmid"] = osmid
        if kind == "area":
            cat = _area_category(tags)
            rec["category"], rec["value"] = (cat if cat else ("", ""))
        records.append(rec)
        geoms.append(geom)
    gdf = gpd.GeoDataFrame(records, geometry=geoms, crs="EPSG:4326")
    return gdf


def _write_layer(gdf: gpd.GeoDataFrame, curated_cols, stem: str,
                 out_dir: Path, shp_dir: Path) -> None:
    """GeoJSON (full attributes) + Shapefile (curated, scalar, ≤10-char cols)."""
    gdf.to_file(out_dir / f"{stem}.geojson", driver="GeoJSON")

    cols = [c for c in curated_cols if c in gdf.columns]
    shp = gdf[cols + ["geometry"]].copy()
    for c in cols:                                # shapefile: scalar strings only
        shp[c] = shp[c].apply(lambda v: "" if v is None else str(v)[:254])
    shp.to_file(shp_dir / f"{stem}.shp", driver="ESRI Shapefile", encoding="utf-8")


def download_osm(w: float, s: float, e: float, n: float,
                 job_dir: Path, rep=None) -> dict:
    log = (rep.log if rep else print)
    if rep:
        rep.step("osm", 0.1, "Querying OpenStreetMap (Overpass)…")
    data = _fetch(w, s, e, n, rep)
    roads, areas = _parse(data)
    log(f"OSM: {len(roads)} roads, {len(areas)} polygon features")
    if not roads and not areas:
        raise RuntimeError("No OpenStreetMap features found in this rectangle.")

    if rep:
        rep.step("osm", 0.6, "Writing GeoJSON + Shapefile…")
    shp_dir = job_dir / "_osm_shp"
    shp_dir.mkdir(exist_ok=True)
    counts = {}
    if roads:
        _write_layer(_to_gdf(roads, ROAD_COLS, "road"), ROAD_COLS,
                     "osm_roads", job_dir, shp_dir)
        counts["roads"] = len(roads)
    if areas:
        _write_layer(_to_gdf(areas, AREA_COLS, "area"), AREA_COLS,
                     "osm_polygons", job_dir, shp_dir)
        counts["polygons"] = len(areas)

    # One convenience bundle: both GeoJSONs + both shapefile sets.
    bundle = job_dir / config.F_OSM_ZIP
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("osm_roads.geojson", "osm_polygons.geojson"):
            p = job_dir / name
            if p.exists():
                z.write(p, name)
        for p in sorted(shp_dir.glob("*")):
            z.write(p, f"shapefiles/{p.name}")

    meta = {
        "bbox": [w, s, e, n],
        "crs": "EPSG:4326",
        "counts": counts,
        "files": {
            "roads_geojson": "osm_roads.geojson" if roads else None,
            "polygons_geojson": "osm_polygons.geojson" if areas else None,
            "bundle_zip": config.F_OSM_ZIP,
        },
        "finished": time.time(),
    }
    jobs.write_json(job_dir / config.F_OSM_META, meta)
    log(f"OSM vectors ready ({bundle.stat().st_size / 1e6:.1f} MB bundle)")
    return meta
