#!/usr/bin/env bash
# Copy the built viewer assets, including the COPC extension, from LiDAR Studio.
set -euo pipefail
cd "$(dirname "$0")"
SOURCE_DIR="${1:-../../lidar-studio/vendor/potree-src}"
for required in build/potree/potree.js libs/copc/index.js libs/copc/laz-perf.wasm LICENSE; do
  if [ ! -f "$SOURCE_DIR/$required" ]; then
    echo "Missing $SOURCE_DIR/$required. Supply a built LiDAR Studio Potree directory." >&2
    exit 1
  fi
done
mkdir -p vendor/potree-src
cp -R "$SOURCE_DIR/build" "$SOURCE_DIR/libs" vendor/potree-src/
cp "$SOURCE_DIR/LICENSE" vendor/potree-src/
echo 'Viewer assets installed.'
