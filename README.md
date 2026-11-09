# 3Danyplace

Select a rectangle on a satellite map, download USGS 3DEP LiDAR points, and
build a Digital Surface Model (DSM) GeoTIFF. This is the existing LiDAR Studio
backend and map/viewer UI organized inside GameMeteo. It runs independently of
the React stadium app; no changes to `src/App.jsx` are needed.

## Run on this machine

From the GameMeteo directory:

```bash
cd lidar2dsm
./run.sh
```

Open **http://127.0.0.1:8000**. Keep the terminal running while processing.
Press Ctrl+C to stop. Restart with the same command; jobs persist on disk.
For another port, run `./run.sh --port 8001` and open port 8001 instead.

The reorganization includes local copies of the existing configuration and
built viewer assets. They are ignored by Git. The sibling `lidar-studio`
project and its old jobs remain intact. If the copied configuration sets
`LIDAR_STUDIO_DATA`, it continues to use that directory; otherwise new jobs
are stored in `lidar2dsm/data/jobs/`.

## Setup on another machine

Install the geospatial environment (PDAL and GDAL need native libraries):

```bash
conda create -n geospatial -c conda-forge python=3.11 python-pdal pdal gdal geopandas shapely pyproj rasterio numpy scipy
conda activate geospatial
cd lidar2dsm
python -m pip install -r requirements.txt
cp .env.example .env
```

Set `MAPBOX_TOKEN` in `.env` to your Mapbox public token. Do not overwrite an
existing `.env` when retaining configuration. The map and address search need
this token; fetching USGS point data does not require a USGS login.

Install viewer assets from a built LiDAR Studio Potree distribution:

```bash
./setup_vendor.sh /path/to/lidar-studio/vendor/potree-src
```

With the original sibling directory present, `./setup_vendor.sh` finds it
automatically. The distribution must include `build/`, `libs/`, and the custom
`libs/copc/` extension. These generated third-party assets are not committed;
a stock Potree checkout alone does not include this project's COPC extension.

Start with your environment's interpreter:

```bash
LIDAR_PYTHON="$(command -v python)" ./run.sh
```

Without this override, the launcher uses
`/opt/anaconda3/envs/geospatial/bin/python` for compatibility with this machine.
No Vite or npm process is needed to run this tool.

## Rectangle → point cloud → DSM

1. Search for a stadium or address, or pan and zoom to it.
2. Click **Draw rectangle** and drag a box around the area. Start with a small
   area such as one stadium to keep processing time and memory manageable.
3. Select an overlapping USGS 3DEP survey. **High** is the default detail;
   **Full** requests native detail and can be much larger. Coverage varies.
4. Click **Download point cloud**. Wait until the job finishes. Optional NAIP
   imagery is a separate download and is not required for DSM generation.
5. In the completed job, choose **DSM** and click **Build 3D**. You can also
   build it from the **Build mesh** panel after opening **Open 3D / View 3D**.
   Downloading and building are separate steps: reuse the same points to rebuild.
6. Open the 3D viewer. When the DSM build finishes, use its **GeoTIFF** link
   to download **`surface_dsm_grid.tif`**. PLY/GLB links download meshes;
   COPC/LAZ links download point clouds.

The default DSM takes the maximum return per cell, then applies light median
filtering and fills holes. Target cell size is 0.3 m; the worker increases it
for large areas to cap mesh size. Set `LIDAR_SURFACE_SAMPLE_M` and
`LIDAR_SURFACE_MEDIAN` in `.env` before starting to change defaults. Actual
resolution is recorded in the surface metadata. A DSM has one height per XY
cell and includes roofs and tree canopy; it is not a bare-earth DTM and cannot
represent stacked decks or roof undersides.

## Outputs

By default each job is in `data/jobs/<job-id>/`:

| File | Purpose |
| --- | --- |
| `points.laz` | Plain compressed point cloud |
| `points.copc.laz` | Cloud optimized point cloud for streaming |
| `surface_dsm_grid.tif` | Georeferenced DSM raster for GIS / analysis |
| `surface_dsm.ply`, `surface_dsm.glb` | DSM surface meshes |
| `meta.json` | CRS, bounds, surface resolution, and local mesh origin |
| `job.json`, `status.json`, `log.txt` | Request, progress, and diagnostics |
| `naip_rgb.tif` | Optional aerial imagery, separate from the DSM |

Point clouds and the DSM use the job's local UTM projection; meshes use local
coordinates with their origin recorded in `meta.json`. Inspect metadata for
survey and alignment settings before combining with other GIS data.
Set `LIDAR_STUDIO_DATA` in `.env` to choose another storage directory, preferably
outside Dropbox for large jobs. Existing sibling jobs are not copied. To reuse
them, point this setting at the old data directory and run only one server
against it at a time.

These outputs do not automatically replace `mapdata/` or `public/data/`.
GameMeteo's `prep_phillies_site.py` and `prep_phillies_cloud.py` are separate,
site-specific conversion scripts with additional GIS/imagery inputs.

## Layout and troubleshooting

- `backend/`: FastAPI API, USGS catalogue, persistent jobs, PDAL workers, DSM generation.
- `frontend/`: rectangle map and point/surface viewer, served by FastAPI.
- `vendor/`: ignored built Potree assets (installed with `setup_vendor.sh`).
- `data/`: ignored downloads and catalogue cache.
- `run.sh`: launcher; `.env.example`: configuration template.

If the map is blank, check `MAPBOX_TOKEN`. If the viewer is blank or returns
404 for `/potree/`, run `setup_vendor.sh`. For a failed job, expand its log or
read `data/jobs/<job-id>/log.txt`. A Python/PDAL import error means the launcher
is using the wrong environment or dependencies are missing. If no surveys
appear, check network access and try a location with USGS coverage. The optional
City3D reconstruction method needs its external native binary and is not part
of the DSM setup. Run this local tool on its default loopback address.

## Repair a geometry runtime

If catalogue loading raises `RecursionError` in `shapely.from_wkb`, test a
simple rectangle: a broken binary environment can import successfully while
failing every geometry operation. A clean project-local NumPy/Shapely pair
resolved this on the existing Python 3.10 environment. The launcher automatically
uses `.runtime/python<major>.<minor>/` when present, including in worker processes.
These files are ignored by Git and do not modify the shared conda environment.

To recreate the verified repair, from `lidar2dsm/`:

```bash
/opt/anaconda3/envs/geospatial/bin/python -m pip install --upgrade --no-deps \
  --target .runtime/python3.10 'numpy==1.26.4' 'shapely==2.0.7'
./run.sh
```

Stop the previous server with Ctrl+C before restarting. This repair is specific
to the existing Python 3.10 stack; for a different interpreter, use a consistent
geospatial environment rather than copying these binary wheels. The launcher
checks rectangle creation before starting the server.
