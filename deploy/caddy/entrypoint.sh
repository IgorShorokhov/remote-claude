#!/bin/sh
set -eu
ROLES=/etc/agent-system/roles.txt
MAP=/etc/caddy/roles/roles.caddy
ALLOWED=/etc/agent-system/allowed-emails.txt
mkdir -p /etc/caddy/roles

generate() {
  {
    echo 'map {http.request.header.X-Forwarded-Email} {portal_role} {'
    awk 'NF >= 2 && $1 !~ /^#/ && ($2 == "admin" || $2 == "user") {
      email = tolower($1)
      if (email !~ /^[a-z0-9._%+-]+@[a-z0-9.-]+$/) next
      gsub(/[.+]/, "\\\\&", email)
      printf "\t~(?i)^%s$ %s\n", email, $2
    }' "$ROLES"
    printf '\tdefault none\n}\n'
  } > "$MAP.new"
  mv "$MAP.new" "$MAP"
  awk 'NF >= 2 && $1 !~ /^#/ { print tolower($1) }' "$ROLES" > "$ALLOWED.new"
  chmod 644 "$ALLOWED.new"
  mv "$ALLOWED.new" "$ALLOWED"
}

[ -s "$ROLES" ] || { echo "no $ROLES yet" >&2; exit 1; }
generate
(
  seen=$(md5sum "$ROLES")
  while sleep 15; do
    now=$(md5sum "$ROLES" 2>/dev/null) || continue
    [ "$now" = "$seen" ] && continue
    seen=$now
    generate
    caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile --address localhost:2019 || echo "reload failed" >&2
  done
) &
exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
