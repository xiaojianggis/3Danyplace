# 3Danyplace deployment

The full LiDAR download and DSM application needs a running Python/PDAL server.
GitHub Pages serves static files and cannot run this backend. Publishing the
current frontend alone would leave its API, job processing, and downloads broken.

## Protect the implementation

Keep `xiaojianggis/3Danyplace` private before pushing backend source. Do not commit
`.env`, `.runtime/`, downloaded jobs, cache files, or native binary environments.
Keep the processing method in the backend; do not publish Python source as a
Pages artifact. Every HTML/CSS/JavaScript asset sent to a browser can be inspected.
Minification or obfuscation cannot guarantee protection against reverse engineering.
A private repository does not make a published Pages site private automatically.

## Deploy the complete application

1. Provision a server with sufficient RAM and persistent storage for the intended
   job sizes. Choose a host and budget before provisioning paid resources.
2. Clone the private repository using access restricted to that repository.
3. Follow README.md to create a consistent geospatial environment and install
   the built Potree/COPC viewer assets. The existing local repair wheels must
   not be copied to a different OS or Python version.
4. Supply MAPBOX_TOKEN and LIDAR_STUDIO_DATA through server configuration,
   outside source control. Store jobs on persistent disk.
5. Run the backend under a service manager and put an HTTPS reverse proxy in
   front of it. Keep the backend bound to loopback.
6. Add server-side authentication and authorization before exposing job APIs or
   downloads publicly. The current local tool does not isolate users or their
   jobs. A shared public endpoint could expose results and allow strangers to
   consume processing/storage resources.
7. Verify survey lookup, one small point download, DSM generation, GeoTIFF
   export, viewer assets, and persistence after restarting the service.

Serving the frontend and backend through the same HTTPS origin works with the
current relative API URLs. A GitHub Pages frontend requires a separately hosted
HTTPS API, explicit frontend URL configuration, cross-origin policy, and an
authentication design. Those changes need the actual backend destination first.

## Current deployment status

Local application only. No production backend URL has been configured. GitHub
Pages alone cannot provide the full working application.
