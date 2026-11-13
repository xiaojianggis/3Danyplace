# 3Danyplace

Biometeors' **3Danything** tool downloads USGS 3DEP LiDAR, builds a DSM, and
exports point clouds, GeoTIFF rasters, and surface meshes.

**Use the tool: https://www.biometeors.com/3Danything/**

1. Search for a place and draw a rectangle.
2. Select a survey and click **Download point cloud**.
3. Open **View 3D**, choose **DSM**, and click **Build**.
4. Download LAZ/COPC points, a GeoTIFF DSM, or PLY/GLB meshes.

The left panel starts at 480 px wide. Drag its divider to resize it, or click
the triangle to fold/reopen it. Starting a download scrolls to its progress
card; **View 3D** becomes active when the point cloud is ready. Manual scrolling
stops automatic progress following so you can keep browsing the controls.

The hosted tool supports areas up to 0.5 km² and an estimated 2 million points.
Jobs are private to the current browser session. Download outputs to retain copies.
This repository is private; the Python processing code stays on the server.

See [DEPLOYMENT.md](DEPLOYMENT.md) for architecture, operation, rollback, and verification.

## Run locally

Clone this private repository using your GitHub SSH access, then install a native
geospatial environment:

```bash
git clone git@github.com:xiaojianggis/3Danyplace.git
cd 3Danyplace
conda create -n geospatial -c conda-forge python=3.11 python-pdal pdal gdal geopandas shapely pyproj rasterio numpy scipy pip
conda activate geospatial
python -m pip install -r requirements.txt
cp .env.example .env
```

Set your Mapbox public token in `.env`. Keep existing configuration instead of
overwriting it if already installed. Install the built Potree/COPC viewer assets:

```bash
./setup_vendor.sh /path/to/lidar-studio/vendor/potree-src
LIDAR_PYTHON="$(command -v python)" ./run.sh
```

Open http://127.0.0.1:8000. Keep the terminal running; Ctrl+C stops it.
`./run.sh --port 8001` selects another port. Jobs default to `data/jobs/`;
`LIDAR_STUDIO_DATA` overrides storage. Native runtime binaries, viewer vendor
assets, credentials, and downloaded jobs are excluded from Git. The private
server release archive includes the built viewer assets (see DEPLOYMENT.md).

Local mode retains the original reconstruction options. Production runs
`backend.website:app` under `/3Danything/` with session ownership and resource
limits. `backend.app:app` is the standalone local entry point.

## Checks

With dependencies and viewer assets installed:

```bash
python -m pip install httpx
python -m unittest discover -s tests
```

`deploy/smoke_test.py` performs a real small download/DSM/export check against
a running production backend. It creates a test job and requires network access.
