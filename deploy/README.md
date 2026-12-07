# Запуск в контейнерах

- Состав: `portal` (сайт), `host` (процессы Claude Code чатов), `caddy` (роли), `auth` (вход Google), `front` (HTTPS), `education` (раздел edu)
- Нужны: Docker с compose, домен с A-записью, Google OAuth Client ID и secret

## Новый сервер

```
git clone <этот репозиторий> remote-claude && cd remote-claude/deploy
cp env.example .env
openssl rand -base64 32 | tr '+/' '-_'
nano .env
docker compose up -d --build
docker compose exec host claude
```

- вывод `openssl` вставить в `COOKIE_SECRET`
- в Google Cloud redirect URI: `https://ДОМЕН/oauth2/callback`
- последняя команда нужна один раз: внутри `/login`, вход в Claude
- раздел edu: положить его код в `../education` и добавить в `.env` строку `COMPOSE_PROFILES=tls,education`

## Обновление

- `./update.sh` - берет новый код и пересобирает
- с готовыми образами из CI: в `.env` задать `PORTAL_IMAGE` и `CADDY_IMAGE` (`ghcr.io/...`)

## Доступ

- список людей: `/etc/agent-system/roles.txt` в томе `config`, строка `почта user id`
- caddy и вход подхватывают изменения сами за 15 секунд

## Чего в контейнерах нет

- VPS browser, Computers, VPN, Syncthing, голосовой ввод, Rustvy · OpenCode
- страница Access (правка списка людей из сайта)
