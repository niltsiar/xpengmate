#!/usr/bin/env bash
# Deploy the current working tree to a remote host and (re)build the stack.
#
#   ./scripts/deploy.sh            # sync + build + up
#   ./scripts/deploy.sh --sync     # sync only
#
# The host is expected to have the stack directory with a .env already in
# place (see .env.example). Nothing here prints or copies secrets.
set -euo pipefail

HOST="${XPENGMATE_HOST:?set XPENGMATE_HOST to the ssh target}"
DIR="${XPENGMATE_DIR:-/opt/xpengmate}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REVISION="$(git -C "$HERE" rev-parse HEAD)$([[ -z "$(git -C "$HERE" status --porcelain)" ]] || echo -dirty)"

echo "== syncing $HERE -> $HOST:$DIR"
COPYFILE_DISABLE=1 tar \
  --exclude='./.git' \
  --exclude='./website/node_modules' \
  --exclude='./data' \
  --exclude='.env' \
  --exclude='.env.[!e]*' \
  -czf - -C "$HERE" . \
  | ssh "$HOST" "mkdir -p '$DIR' && tar -xzf - -C '$DIR'"

[[ "${1:-}" == "--sync" ]] && exit 0

echo "== removing macOS metadata files (they break Grafana provisioning)"
ssh "$HOST" "cd '$DIR' && find . -name '._*' -delete && find . -name '.DS_Store' -delete"

COMPOSE="$(ssh "$HOST" 'docker compose version >/dev/null 2>&1 && echo docker compose || echo docker-compose')"

echo "== building images"
ssh "$HOST" "cd '$DIR' && TESLAMATE_REVISION=$REVISION DOCKER_BUILDKIT=1 $COMPOSE build"

echo "== starting the stack"
ssh "$HOST" "cd '$DIR' && $COMPOSE up -d"
ssh "$HOST" "cd '$DIR' && $COMPOSE ps"
