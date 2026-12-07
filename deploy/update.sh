#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env ] || { echo "no deploy/.env (copy env.example)" >&2; exit 1; }
git -C .. pull --ff-only
engine=${ENGINE:-docker}
if grep -q '^PORTAL_IMAGE=ghcr\.io/' .env; then
  "$engine" compose pull portal caddy
  "$engine" compose up -d --no-build portal caddy
  "$engine" compose up -d
else
  "$engine" compose up -d --build
fi
"$engine" compose ps
