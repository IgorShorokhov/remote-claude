FROM docker.io/library/debian:stable-slim AS render
COPY infra/50-caddy.sh /src/50-caddy.sh
RUN LISTEN=8080 BIND=0.0.0.0 TRUSTED=private_ranges AUTH=auth:4180 ROLES=/etc/caddy/roles/roles.caddy \
    PORTAL=unix//run/agent-portal/portal.sock EDUCATION=education:8091 KASM_ADMIN=127.0.0.1:9 KASM_CHAT=127.0.0.1:9 \
    ADMIN=localhost:2019 bash /src/50-caddy.sh render > /Caddyfile

FROM docker.io/library/caddy:2.11-alpine
COPY --from=render /Caddyfile /etc/caddy/Caddyfile
COPY deploy/caddy/entrypoint.sh /usr/local/bin/caddy-entrypoint
RUN chmod 755 /usr/local/bin/caddy-entrypoint
ENTRYPOINT ["/usr/local/bin/caddy-entrypoint"]
