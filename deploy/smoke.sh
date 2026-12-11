#!/usr/bin/env bash
set -euo pipefail
engine=${ENGINE:-docker}
portal=${PORTAL_IMAGE:-remote-claude-portal:local}
caddy=${CADDY_IMAGE:-remote-claude-caddy:local}
tag=smoke-$$
cleanup() {
  "$engine" rm -f "$tag-host" "$tag-portal" "$tag-caddy" >/dev/null 2>&1 || true
  "$engine" volume rm -f "$tag-config" "$tag-run" "$tag-hrun" >/dev/null 2>&1 || true
}
trap cleanup EXIT
"$engine" run -d --name "$tag-host" -e AGENT_HOST_SOCKET=/run/agent-host/host.sock -v "$tag-hrun:/run/agent-host" "$portal" host >/dev/null
"$engine" run -d --name "$tag-portal" -e PORTAL_HOST=portal.test.invalid -e PORTAL_OWNER_EMAIL=owner@test.invalid \
  -v "$tag-config:/etc/agent-system" -v "$tag-run:/run/agent-portal" -v "$tag-hrun:/run/agent-host" "$portal" >/dev/null
for _ in $(seq 1 60); do "$engine" exec "$tag-portal" test -S /run/agent-portal/portal.sock && break; sleep 1; done
"$engine" run -d --name "$tag-caddy" -e PORTAL_HOST=portal.test.invalid -v "$tag-config:/etc/agent-system" -v "$tag-run:/run/agent-portal" "$caddy" >/dev/null
sleep 3
code() { "$engine" exec "$tag-portal" curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$@"; }
sock() { code --unix-socket /run/agent-portal/portal.sock "$@"; }
expect() {
  local want=$1 got=$2 name=$3
  [ "$got" = "$want" ] || { echo "FAIL $name: $got, expected $want" >&2; "$engine" logs "$tag-portal" 2>&1 | tail -20 >&2; "$engine" logs "$tag-caddy" 2>&1 | tail -20 >&2; exit 1; }
  echo "ok $name: $got"
}
expect 200 "$(sock -H 'X-Forwarded-Email: owner@test.invalid' -H 'X-Portal-Role: admin' http://localhost/api/me)" "portal answers the owner"
expect 403 "$(sock -H 'X-Forwarded-Email: stranger@test.invalid' -H 'X-Portal-Role: admin' http://localhost/api/me)" "portal refuses a stranger"
expect 200 "$(sock -H 'X-Forwarded-Email: owner@test.invalid' -H 'X-Portal-Role: admin' http://localhost/api/prefs/notifications)" "portal generates push VAPID key (openssl)"
"$engine" exec "$tag-caddy" grep -q 'owner@test\\.invalid\$ admin' /etc/caddy/roles/roles.caddy && echo "ok role map generated"
"$engine" exec "$tag-caddy" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 && echo "ok caddy config is valid"
"$engine" exec "$tag-host" claude --version
"$engine" exec "$tag-host" test -S /run/agent-host/host.sock && echo "ok agent host socket"
