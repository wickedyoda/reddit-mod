# reddit-mod — r/glinet mod console

Self-hosted moderation console and wiki-sync bot for **r/glinet**, running as a
Docker container on docker2: `http://10.0.86.12:8088` (LAN) and
`http://100.117.162.55:8088` (tailnet, for Uptime Kuma).

## Features

- **Wiki sync** — mirrors `wickedyoda/glinet-wiki` → `reddit-wiki/` into the subreddit wiki
  (`index` and `index/pages/<slug>`, edit reason `Sync from github.com/wickedyoda/glinet-wiki`),
  every 900 s in a background thread, with a **Sync now** button and a live log tail.
- **Mod queue** — live `/r/glinet/about/modqueue`: Approve · Remove (with **removal reason
  picker**) · Spam · Lock/Unlock · Ignore reports · **Ban author** · **post flair** picker.
- **User actions** — ban (reason/note/duration/ban message), unban, mute, unmute, approve
  contributor.
- **Modmail** — recent conversations, thread view, reply.
- **Mod log** and **Subreddit** info (subscribers, moderators with permissions, rules).
- **Moderator management** — invite moderator with permission checkboxes
  (`access, chat_config, chat_operator, config, flair, mail, posts, wiki`) and remove moderator.
- **Console users** — `/login` cookie session (HTTP basic also accepted on `/api/*`),
  roles **admin** / **mod**, **Users** page to add / change role / reset password /
  enable-disable / delete. Users in `/data/console.db` (SQLite in the `reddit-mod-state`
  volume); the first admin is bootstrapped from `secrets/webgui_auth`.
- **Health** — `GET /healthz` (unauthenticated) + container `HEALTHCHECK`.

## Deploy

```bash
cd /root/docker/reddit-mod
# secrets/ (0700, files 0600): webgui_auth ("admin:password"), reddit_refresh_token, reddit_client_auth
docker compose up -d --build
docker logs -f reddit-mod
```

## Config (`.env`)

| var | default | meaning |
|---|---|---|
| `SUBREDDIT` | `glinet` | subreddit to moderate / sync |
| `GITHUB_REPO` / `GITHUB_BRANCH` / `GITHUB_DIR` | `wickedyoda/glinet-wiki` / `main` / `reddit-wiki` | wiki export source |
| `PAGE_PREFIX` | `index/pages/` | wiki page prefix for `<slug>.md` |
| `SYNC_INTERVAL` | `900` | sync loop seconds |
| `TOKEN_STATE` | `/data/token.json` | access-token cache (volume) |
| `CONSOLE_DB` | `/data/console.db` | console users DB (volume) |
| `SESSION_SECRET_FILE` | `/data/session_secret` | Flask session secret (volume) |
| `WEBGUI_AUTH_FILE` | `/run/secrets/webgui_auth` | bootstrap admin digest |
| `REDDIT_USER_AGENT` | `linux:glinet-mod-console:1.0 (by /u/wickedwarlock84)` | UA sent to Reddit |

## Secrets (Docker secrets → `/run/secrets/`)

- `reddit_refresh_token` — Reddit OAuth refresh token (scope `*`, mod account)
- `reddit_client_auth` — the OAuth client `Authorization` header value
- `webgui_auth` — `admin:<password>`, used only to bootstrap the first console user

The access token is refreshed automatically (~24 h) and cached in `/data/token.json`.

## API (all JSON, auth required unless noted)

`GET /healthz` · `GET /api/status` · `POST /api/sync` · `GET /api/modqueue` ·
`GET /api/modlog` · `POST /api/moderate` (`approve|remove|spam|lock|unlock|ignore_reports`,
optional `reason_id` / `mod_note`) · `GET /api/removalreasons` · `GET|POST /api/flairs` ·
`POST /api/useraction` (`ban|unban|mute|unmute|approve_user`) · `GET /api/modmail` ·
`GET /api/modmail/<id>` · `POST /api/modmail/<id>/reply` · `GET /api/subinfo` ·
`POST /api/moderatorinvite` · `POST /api/moderatorremove` ·
`GET|POST /api/users`, `POST /api/users/<id>/{password,role,active}`, `DELETE /api/users/<id>`
(admin only).

## Licence

GPL-3.0 — see `LICENSE`.
