#!/bin/sh
# Runs on the server as the deploy user. That user's authorized_keys line for
# the deploy key forces this script, so the key can run nothing else.
# The workflow sends `affine-lite <sha>`; this deploys the image built from
# that commit, as long as the commit is on canary. Nothing is built here.
# The image is private: the workflow passes a short-lived registry token on
# stdin. It is only kept in a temporary folder that is removed on exit.
set -eu

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
IMAGE=ghcr.io/dallasjanssen/affine-lite

SHA=""
case "${SSH_ORIGINAL_COMMAND:-}" in
  "affine-lite "*) SHA="${SSH_ORIGINAL_COMMAND#affine-lite }" ;;
esac
# Accept exactly 40 lowercase hex characters and nothing else.
case "$SHA" in
  *[!0-9a-f]*) SHA="" ;;
esac
[ "${#SHA}" -eq 40 ] || SHA=""

TOKEN=""
if [ ! -t 0 ]; then
  TOKEN="$(head -c 4096)"
fi

echo "==> git fetch"
git fetch --quiet origin canary
MAIN="$(git rev-parse FETCH_HEAD)"

if [ -n "$SHA" ]; then
  if ! git merge-base --is-ancestor "$SHA" "$MAIN" 2>/dev/null; then
    echo "Commit $SHA is not on canary. Not deploying." >&2
    exit 1
  fi
  if [ "$(git rev-parse HEAD)" != "$SHA" ] && git merge-base --is-ancestor "$SHA" HEAD; then
    echo "==> a newer commit is already deployed, nothing to do"
    exit 0
  fi
  TARGET="$SHA"
  IMAGE_TAG="$SHA"
else
  TARGET="$MAIN"
  IMAGE_TAG=latest
fi
export IMAGE_TAG

if ! git merge --ff-only --quiet "$TARGET" 2>/dev/null; then
  # This checkout is only a deployment target, so take the checked commit.
  git reset --hard --quiet "$TARGET"
fi

echo "==> pull and start $IMAGE:$IMAGE_TAG"
if [ -n "$TOKEN" ]; then
  DOCKER_CONFIG="$(mktemp -d)"
  export DOCKER_CONFIG
  trap 'rm -rf "$DOCKER_CONFIG"' EXIT
  printf '%s' "$TOKEN" | docker login ghcr.io -u dallasjanssen --password-stdin
fi
docker compose pull
# So that a later `docker compose up` (or Dockge) finds the image locally.
if [ "$IMAGE_TAG" != latest ]; then
  docker tag "$IMAGE:$IMAGE_TAG" "$IMAGE:latest"
fi
docker compose up -d --wait

echo "==> removing older images of this app"
docker images "$IMAGE" --format '{{.Tag}}' | while read -r tag; do
  case "$tag" in
    "$IMAGE_TAG"|latest|"<none>") ;;
    *) docker rmi "$IMAGE:$tag" || true ;;
  esac
done
docker image prune -f

docker compose ps
