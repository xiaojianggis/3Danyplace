#!/usr/bin/env bash
# Run on the Biometeors server after building the image and provisioning public.env.
set -euo pipefail
IMAGE="${1:-biometeors-3danything:20261109}"
BASE=/srv/3danything
mkdir -p "$BASE/data"
DATA_UID="$(docker run --rm --entrypoint /usr/bin/id "$IMAGE" -u)"
chown "$DATA_UID" "$BASE/data"
chmod 700 "$BASE/data"
chmod 600 "$BASE/public.env"
if docker container inspect biometeors-3danything >/dev/null 2>&1; then
  echo 'Container already exists; inspect it before replacing it.' >&2
  exit 1
fi
docker run -d --name biometeors-3danything --restart unless-stopped \
  --network host --memory 2g --memory-swap 2g --cpus 1 --pids-limit 256 \
  --cap-drop ALL --security-opt no-new-privileges:true \
  --env-file "$BASE/public.env" -e OPENBLAS_NUM_THREADS=1 -e OMP_NUM_THREADS=1 \
  --mount "type=bind,src=$BASE/data,dst=/data" \
  --log-opt max-size=10m --log-opt max-file=3 "$IMAGE"
