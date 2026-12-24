# Running in containers

- Parts: `portal` (the site), `host` (Claude Code chat processes), `caddy` (roles), `auth` (Google sign-in), `front` (HTTPS), `education` (the edu section)
- Needed: Docker with compose, a domain with an A record, a Google OAuth Client ID and secret

## New server

```
git clone <this repository> remote-claude && cd remote-claude/deploy
cp env.example .env
openssl rand -base64 32 | tr '+/' '-_'
nano .env
docker compose up -d --build
docker compose exec host claude
```

- put the `openssl` output into `COOKIE_SECRET`
- redirect URI in Google Cloud: `https://DOMAIN/oauth2/callback`
- the last command is needed once: type `/login` inside and sign in to Claude
- edu section: put its code in `../education` and add `COMPOSE_PROFILES=tls,education` to `.env`

## Updating

- `./update.sh` takes the new code and rebuilds
- with ready images from CI: set `PORTAL_IMAGE` and `CADDY_IMAGE` (`ghcr.io/...`) in `.env`

## Access

- the list of people is `/etc/agent-system/roles.txt` in the `config` volume, one line per person: `email user id`
- caddy and the sign-in service pick up changes by themselves within 15 seconds

## Not available in containers

- VPS browser, Computers, VPN, Syncthing, voice input, Rustvy · OpenCode
- the Access page (editing the list of people from the site)
