#!/bin/sh
set -eu
ROLES="${PORTAL_ROLES_FILE:-/etc/agent-system/roles.txt}"
mkdir -p "$HOME/work" "$HOME/.local/state/agent-portal"
role="${1:-portal}"
if [ "$role" = host ]; then
  exec python3 -I /app/app/agent_host.py
fi
if [ "$role" != portal ]; then
  exec "$@"
fi
if [ ! -s "$ROLES" ]; then
  : "${PORTAL_OWNER_EMAIL:?set PORTAL_OWNER_EMAIL}"
  printf '%s admin owner\n' "$PORTAL_OWNER_EMAIL" > "$ROLES"
fi
run="uvicorn app.main:app --no-server-header --no-access-log --ws-max-size 65536"
if [ -n "${PORTAL_PORT:-}" ]; then
  exec $run --host 0.0.0.0 --port "$PORTAL_PORT"
fi
rm -f /run/agent-portal/portal.sock
exec $run --uds /run/agent-portal/portal.sock
