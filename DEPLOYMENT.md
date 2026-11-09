# 3Danything — Biometeors deployment

Public tool: **https://www.biometeors.com/3Danything/**
Private source: **https://github.com/xiaojianggis/3Danyplace**

The tool runs on the existing Biometeors AWS server. CloudFront routes only
`/3Danything` and `/3Danything/*` to its private port 8081. The S3 homepage and
existing analytics routes retain their original configuration. Python source,
credentials, and processing jobs are not published as website assets.

## Using the tool

1. Search for a location in the United States with USGS 3DEP coverage.
2. Click **Draw rectangle**, then drag a box (or click four corners).
3. Select a survey and detail level; click **Download point cloud**.
4. When complete, click **View 3D**, select **DSM**, and click **Build**.
5. Export **LAZ/COPC** points, **GeoTIFF** DSM, or **PLY/GLB** meshes using
   the download links. NAIP imagery is optional and is not required for a DSM.

Public limits: 0.5 km² per rectangle, an estimated 2 million points, one active
processing worker, and up to three queued/running point-download jobs. Each
browser can retain ten jobs; delete an old job before creating more. The
processing container is capped at 2 GB RAM and one CPU; large areas are rejected.
The public service offers DSM reconstruction. Local mode retains other methods.

Jobs belong to a signed, HTTP-only browser cookie. Visitors cannot list, change,
or download other sessions' jobs. There is no account login or cross-device
job recovery. Keep the same browser session and download outputs to keep copies.
The server's persistent data directory survives container restarts. Session
signing keys must also be preserved across deployments.

## Server and routing

- Region: `us-east-1`; existing server: `i-0a363a98839a05626`.
- Application directory: `/srv/3danything/source`.
- Container: `biometeors-3danything`; image tag: `biometeors-3danything:20261109`.
- Data: `/srv/3danything/data`, mounted at `/data`.
- Configuration and session secret: `/srv/3danything/public.env` (mode 600).
- CloudFront distribution: `E3AGIRZEM95HDQ`.
- Private origin: `vo_7qTNXht2K5CEMNYdAIzphr`, port 8081.
- Port 8081 accepts only the CloudFront VPC service security group.
- Health check on the server: `http://127.0.0.1:8081/healthz`.

Use AWS Systems Manager for administrative commands; the server has no public IP.
Inspect service logs with `docker logs --tail 100 biometeors-3danything`.
Inspect processing logs inside `/srv/3danything/data/jobs/<job-id>/`.
Docker's restart policy is `unless-stopped`; logs rotate at 10 MB, three files.

`deploy/Dockerfile` builds the native geospatial environment. The image sets
`LIDAR_PROJ_DATA=/opt/conda/share/proj`; configuration explicitly initializes
GDAL's PROJ search path so EPSG lookup works in this environment. Local macOS
mode retains its existing mixed-library path handling.

## Redeployment and rollback

Build the image with `docker build -f deploy/Dockerfile -t <new-tag> .` from the
source directory. The build context needs the ignored Potree/COPC assets. Keep
`public.env`, its session secret, and the data directory outside the build.
Record the running image ID before replacing a container. Stop/remove only
`biometeors-3danything`, then run `deploy/start-server.sh <new-tag>`; it refuses
to replace an existing container automatically. Restart the prior image tag to
roll back application code while preserving the data and configuration.

Private deployment artifacts are stored under
`s3://biometeors-pilot-339851289029-us-east-1/deploy/3danything/`.
The full `release-20261109.tgz` includes built viewer assets, source, and
instructions, excluding credentials and job data. The pre-change CloudFront
configuration is `cloudfront-before-20261109.json` in the same prefix.

Use a current boto3 release for CloudFront configuration edits: the installed
AWS CLI version predates VPC-origin support and omits those fields when reading
configuration. `deploy/connect_cloudfront.py` preserves existing behaviors and
uses the current ETag. To roll back routing, restore the saved DistributionConfig
using the distribution's current ETag; do not restore a stale ETag blindly.

## Verification

Deployment checks cover the live HTTPS page, all HTML script/stylesheet paths,
map token access, survey lookup, a real small LiDAR download, DSM generation,
LAZ/COPC and GeoTIFF exports, and HTTP range requests. Regression tests in
`tests/test_website.py` cover subpath assets, browser job isolation, cross-origin
write rejection, and public processing capabilities. The homepage and analytics
still return HTTP 200; Python source and `.env` URLs return HTTP 404.

The Python method remains on the private server and in the private repository.
HTML and JavaScript sent to visitors remain inspectable. No browser-based
interface can guarantee protection against inference from its inputs and outputs.
