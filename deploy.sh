#!/usr/bin/env bash
# Build the image locally, ship it to a Docker host, and (re)start the stack.
#
#   ./deploy.sh user@host [/remote/dir]
#
# The remote directory must already contain a .env (see .env.example).
# Set ENGINE_COMPOSE_FILES to add overlays, e.g.
#   ENGINE_COMPOSE_FILES="-f docker-compose.yml -f docker-compose.shared-network.yml"
set -euo pipefail

REMOTE="${1:?usage: ./deploy.sh user@host [/remote/dir]}"
REMOTE_DIR="${2:-/opt/research-engine}"
HERE="$(cd "$(dirname "$0")" && pwd)"
VERSION="$(tr -d '[:space:]' < "$HERE/VERSION")"
IMAGE="research-engine:${VERSION}"
TARBALL="/tmp/research-engine-${VERSION}.tar.gz"
COMPOSE_FILES="${ENGINE_COMPOSE_FILES:--f docker-compose.yml}"
PORT="${ENGINE_PUBLISH_PORT:-9132}"

cd "$HERE"

echo "==> building ${IMAGE}"
docker build -t "$IMAGE" .

echo "==> saving ${TARBALL}"
docker save "$IMAGE" | gzip > "$TARBALL"

echo "==> ensuring ${REMOTE_DIR}"
ssh "$REMOTE" "mkdir -p '${REMOTE_DIR}/state'"

echo "==> shipping image and compose files"
scp -q "$TARBALL" "$REMOTE:/tmp/"
scp -q docker-compose.yml VERSION "$REMOTE:${REMOTE_DIR}/"
if [[ -f docker-compose.shared-network.yml ]]; then
  scp -q docker-compose.shared-network.yml "$REMOTE:${REMOTE_DIR}/"
fi

echo "==> loading and starting"
ssh "$REMOTE" "cd '${REMOTE_DIR}' && docker load < /tmp/$(basename "$TARBALL") && \
  ENGINE_IMAGE='${VERSION}' docker compose ${COMPOSE_FILES} up -d"

echo "==> health"
for _ in $(seq 1 20); do
  if ssh "$REMOTE" "curl -fsS -o /dev/null http://127.0.0.1:${PORT}/health/ready"; then
    echo "research-engine healthy on ${REMOTE}:${PORT}"
    exit 0
  fi
  sleep 3
done
echo "health check did not pass; inspect: ssh ${REMOTE} 'docker logs research-engine'" >&2
exit 1
