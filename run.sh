#!/usr/bin/env bash
# Start LiDAR Studio.  Usage: ./run.sh [--port 8000] [--reload]
set -euo pipefail
cd "$(dirname "$0")"

# PDAL lives in a conda env; point LIDAR_PYTHON elsewhere if yours differs.
PY="${LIDAR_PYTHON:-/opt/anaconda3/envs/geospatial/bin/python}"
if [ ! -x "$PY" ]; then
  echo "Python not found at $PY — set LIDAR_PYTHON to an interpreter with PDAL installed." >&2
  exit 1
fi

if [ -f .env ]; then set -a; . ./.env; set +a; fi

# Prefer optional project-local binary repairs for this Python minor version.
PY_MINOR="$("$PY" -c 'import sys; print(f"python{sys.version_info.major}.{sys.version_info.minor}")')"
LOCAL_RUNTIME="$PWD/.runtime/$PY_MINOR"
if [ -d "$LOCAL_RUNTIME" ]; then
  export PYTHONPATH="$LOCAL_RUNTIME${PYTHONPATH:+:$PYTHONPATH}"
fi

# A conda-activated shell exports PROJ_DATA/GDAL_DATA at conda's old proj.db,
# which rasterio's newer bundled PROJ rejects (breaks NAIP CRS lookups). Clear
# them so each library uses its own matching data dir. (config.py also does this
# defensively, so a direct `uvicorn ...` launch is covered too.)
unset PROJ_DATA PROJ_LIB GDAL_DATA

if [ -z "${MAPBOX_TOKEN:-}" ]; then
  echo "warning: MAPBOX_TOKEN is not set — the map will not render."
  echo "         cp .env.example .env  and put your token in it."
fi

# Use LIDAR_HOST / LIDAR_PORT, not HOST / PORT: in zsh (the usual macOS shell)
# $HOST is a built-in set to the machine name — a `.local` mDNS name uvicorn
# can't bind, which surfaces as "nodename nor servname provided" at bind time.
BIND_HOST="${LIDAR_HOST:-127.0.0.1}"
BIND_PORT="${LIDAR_PORT:-${PORT:-8000}}"

# Import success alone does not detect broken NumPy/Shapely binary installs.
if ! "$PY" -c 'from shapely.geometry import box; assert box(0, 0, 1, 1).area == 1'; then
  echo "Geometry runtime check failed. See README.md: Repair a geometry runtime." >&2
  exit 1
fi

exec "$PY" -m uvicorn backend.app:app \
  --host "$BIND_HOST" --port "$BIND_PORT" "$@"
