#!/bin/sh
# Administrator-run wrapper builder. It performs no package installation or license acceptance.
set -eu

if [ "$#" -ne 1 ]; then
  echo "Usage: $0 <registry-image@sha256:digest>" >&2
  exit 2
fi
base_image=$1
case "$base_image" in
  *@sha256:*) ;;
  *) echo "Base image must be pinned by registry digest" >&2; exit 2 ;;
esac
printf '%s' "$base_image" | grep -Eq '^[a-z0-9][a-z0-9._:/-]{0,180}@sha256:[0-9a-f]{64}$' || {
  echo "Base image reference is invalid" >&2
  exit 2
}

lock_hash=$(sha256sum "$(dirname "$0")/toolchain.lock" | awk '{print $1}')
docker pull "$base_image"
repo_digests=$(docker image inspect --format '{{join .RepoDigests "\n"}}' "$base_image")
printf '%s\n' "$repo_digests" | grep -Fqx "$base_image" || {
  echo "Pulled image digest did not match the approved reference" >&2
  exit 1
}
docker build --pull=false \
  --build-arg "ANDROID_TOOLCHAIN_IMAGE=$base_image" \
  --build-arg "TOOLCHAIN_LOCK_SHA256=$lock_hash" \
  -t playpublish-android-worker:provisioned "$(dirname "$0")"
worker_id=$(docker image inspect --format '{{.Id}}' playpublish-android-worker:provisioned)
printf '%s\n' "$worker_id" | grep -Eq '^sha256:[0-9a-f]{64}$' || {
  echo "Built worker image did not expose a valid immutable image ID" >&2
  exit 1
}
docker run --rm --pull=never --network=none --read-only --entrypoint=/opt/playpublish/healthcheck.sh \
  "$worker_id"
printf 'approved_base=%s\nbase_image_id=%s\nlock_sha256=%s\nworker_image_id=%s\n' \
  "$base_image" \
  "$(docker image inspect --format '{{.Id}}' "$base_image")" \
  "$lock_hash" \
  "$worker_id"
