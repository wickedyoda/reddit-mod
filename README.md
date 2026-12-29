<p align="center">
  <img src="static/logo.png" alt="r/glinet mod console logo" width="160" height="160">
</p>

<h1 align="center">reddit-mod — r/glinet mod console</h1>

Self-hosted moderation console and wiki-sync bot for **r/glinet**, running as a
Docker container on docker2: `http://10.0.86.12:8088` (LAN) and
`http://100.117.162.55:8088` (tailnet, for Uptime Kuma).

## Features

- **Wiki sync** — mirrors `wickedyoda/glinet-wiki` → `reddit-wiki/` into the subreddit wiki
  (`index` and `index/pages/<slug>`, edit reason `Sync from github.com/wickedyoda/glinet-wiki`),
  every 900 s in a background thread, with a **Sync now** button and a live log tail.
- **Mod queue** — the five Reddit mod-tool categories as tabs: **Needs Review**
  (`about/modqueue`) · **Reported** (`about/reports`) · **Removed** (`about/spam`) ·
  **Edited** (`about/edited`, shows the edit time) · **Unmoderated**
  (`about/unmoderated`). Each card is two columns: the item itself on the left
  (comment/post body up to 4000 chars, edit time, reports) and the **tool rail on
  the right** — Approve · Deny/Remove (with **removal reason picker**) · Spam ·
  Lock/Unlock · Ignore reports · **Ban author** · **post flair** picker — so you can
  judge and act without opening Reddit.
- **User actions** — ban (reason/note/duration/ban message), unban, mute, unmute, approve
  contributor.
- **Modmail** — two-panel layout: **left** = recent conversations (the first opens
  automatically; clicking any card switches it), **right** = the selected
  conversation — messages, the full action toolbar (archive/unarchive,
  highlight/unhighlight, mute 3/7/28 days, unmute, mark read/unread) and the reply
  box (with **internal mod note** and **hide username / reply as subreddit** — the
  latter checked by default); clicking a message author shows their user review
  panel (account age, karma, mod perms, recent posts/comments) at the top of the
  right panel — `POST /api/modmail/<id>/action` + `POST /api/modmail/<id>/reply`.
- **Mod log** and **Subreddit** info (subscribers, moderators with permissions).
- **Rules** — view and edit the subreddit rules from the GUI: add, update (short name, kind
  link/comment/all, violation reason, description) and delete.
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

`GET /healthz` · `GET /api/status` · `POST /api/sync` · `GET /api/modqueue?category=needs_review|reported|removed|edited|unmoderated` ·
`GET /api/modlog` · `POST /api/moderate` (`approve|remove|spam|lock|unlock|ignore_reports`,
optional `reason_id` / `mod_note`) · `GET /api/removalreasons` · `GET|POST /api/flairs` · `GET /api/rules` · `POST /api/rules/add` · `POST /api/rules/update` · `POST /api/rules/remove` ·
`POST /api/useraction` (`ban|unban|mute|unmute|approve_user`) · `GET /api/modmail` ·
`GET /api/modmail/<id>` · `POST /api/modmail/<id>/reply` · `GET /api/subinfo` ·
`POST /api/moderatorinvite` · `POST /api/moderatorremove` ·
`GET|POST /api/users`, `POST /api/users/<id>/{password,role,active,require-pw-change}`, `DELETE /api/users/<id>`

**Require password change at next login** — the add-user form has a checkbox, and every row in
the Users table has a **Require / Clear pw change** button (`POST /api/users/<id>/require-pw-change`
`{value: true|false}`). A flagged user is treated like an expired password: every page redirects to
`/account?forced=…` and every `/api/*` call answers 403 `an admin requires a new password` until
they set a new one (which clears the flag). `POST /api/users/<id>/password` also accepts
`must_change: true` to reset a password and force a change in one step.
(admin only).

## Licence

GPL-3.0 — see `LICENSE`.

## Behind an nginx reverse proxy (HTTPS)

The container speaks plain HTTP on `:8080`. To publish it through nginx with a TLS
certificate, proxy to the published port (`10.0.86.12:8088` or the tailnet IP) and set:

```nginx
server {
    listen 443 ssl;
    server_name console.example.com;
    # ssl_certificate / ssl_certificate_key ...

    location / {
        proxy_pass http://10.0.86.12:8088;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Prefix /;   # only for sub-path hosting
    }
}
```

`.env` options for proxy deployments:

| var | default | meaning |
|---|---|---|
| `TRUST_PROXY` | `0` | `1` → enable Werkzeug `ProxyFix` (honour `X-Forwarded-For/Proto/Host/Port/Prefix`) |
| `PROXY_HOPS` | `1` | number of proxies in front (1 = one nginx) |
| `COOKIE_SECURE` | `0` | `1` → session cookie `Secure` flag (set when nginx terminates HTTPS) |
| `COOKIE_SAMESITE` | `Lax` | session cookie SameSite (Lax / Strict / None) |
| `SESSION_HOURS` | `720` | console login session lifetime (absolute cap, 30 days) |
| `IDLE_TIMEOUT` | `432000` | idle logout: sessions expire after this many seconds without a request (5 days) |
| `LOG_LEVEL` | `info` | log verbosity for stdout + `/logs/reddit-mod.log`: `debug`, `info`, `warning`, `error` |
| `LOG_DIR` | `/logs` | directory for the log file (`reddit-mod.log`) — mount it as a volume |
| `LOG_RETENTION_DAYS` | `90` | daily log rotations kept; older files are deleted |

Set `TRUST_PROXY=1` and `COOKIE_SECURE=1` in `.env`, then `docker compose up -d --force-recreate`.

## Multiple subreddits

The console can moderate more than one subreddit. `SUBREDDIT` is the **default** subreddit
(registered automatically, used by the wiki sync).

- **Subreddits page** — a dedicated **Subreddits** tab (admin only) lists every attached subreddit
  with its assigned-user count, and takes a new one (e.g. `CentralLouisiana`):
  `GET /api/subs/all`, `POST /api/subs/add {name}`, `DELETE /api/subs/<name>`. Attaching verifies
  via `/api/v1/me` + `/r/<name>/about/moderators` that the console's Reddit account is a
  moderator of that subreddit, and refuses with a clear message if it is not. Removing the
  default subreddit is refused; removing a subreddit drops its user assignments.
- **Who may moderate what** — admins can moderate **every** subreddit in the app; a `mod` only
  the subreddits ticked on their user row (`POST /api/users/<id>/subs {subs:[…]}`, shown on the
  Users tab, `GET /api/users` returns `subs` + `all_subs`). A user with no subreddit assigned gets
  403 `no subreddits assigned to your account — ask an admin` on API calls and a plain 403 page
  otherwise.
- **Switching** — a drop-down at the top of the page lists the subreddits you may moderate
  (`GET /api/subs` → `{current, items}`); choosing one calls `POST /api/sub {sub}` and reloads.
  The choice lives in the session and every moderation call, mod queue, modmail, mod log, rules,
  subreddit info and user action uses the selected subreddit (`moderate()`, `modqueue()`,
  `modmail_*`, `rules_*`, `sub_mod_perms`, `user_action`, …).
- `Sync mod perms` on the Users tab only touches console users assigned to the **currently
  selected** subreddit; admins are never auto-disabled.

## Logs

Everything goes to **two places at once**: `docker logs -f reddit-mod` (stdout) and
`/logs/reddit-mod.log` inside the container (`./logs/` on the host — mounted as a volume).

- `[http]` one line per request — remote addr, console user, method, path, status
- `[http:debug]` request query string + user agent (debug level only)
- `[reddit]` every Reddit API call — method, URL, HTTP status, duration, first 300 chars of
  the response; token refreshes and their failures (debug level)
- `[moderate]` every moderation action with the raw Reddit response body (debug level)
- `[audit]` every action (logins, moderation, mail, rules, wiki sync) — also appended to
  `/data/audit.log` (JSONL) and exportable from the GUI
- `[error]` unhandled route errors, `[log]` logging problems
- wiki sync lines + startup banner + waitress server log

`LOG_LEVEL` (env) sets verbosity for both sinks: `debug` | `info` | `warning` | `error`
(default `info`). `LOG_DIR` (default `/logs`) is where the file goes; the directory is
created if missing, and if it is not writable the app warns once and keeps logging to stdout.

**Rotation / retention:** the app log is rotated at midnight UTC (`TimedRotatingFileHandler`,
suffix `reddit-mod.log.YYYY-MM-DD`). Only the last **`LOG_RETENTION_DAYS` (default 90)** files are
kept; rotated files older than that are also swept on startup and on every sync cycle.

**Export (admin):** the **Export logs (.zip)** button at the bottom of *Admin options* downloads
`GET /api/logs/export.zip` — one archive holding the current log, its daily rotations (≤90 days)
and the audit log (`?days=N` limits it to the last N days). The archive is built in `/data`,
streamed, and the temp file is deleted when the response ends.

`/api/modmail/<id>/action` accepts `archive|unarchive|highlight|unhighlight|mute|unmute|read|unread`
(`days: 3|7|28` for mute).

## Mobile

Responsive layout for phones (≤760 px): stacked modmail thread/list and profile panel, full-width form fields, wrapping nav/buttons, scrollable tables, and long strings (sync status, message bodies) wrap instead of overflowing.

## Item preview drawer

Clicking any r/glinet post or comment link inside the console (mod queue card, modmail
message, a user-profile recent item, mod log row) no longer jumps to Reddit in a new
tab: it opens a **right-side preview drawer** (`#item-pane`) that fetches the item via
`GET /api/item/<t1_|t3_ id>` (Reddit `/api/info`, normalised projection) and shows the
title/body/author/score/time along with the moderation tools — Approve · Deny (remove,
with the removal-reason picker) · Spam — plus an "open on Reddit" escape link. Esc or ✕
closes it; ctrl/cmd-click still opens the link normally. A successful action refreshes
the drawer and reloads the mod queue when that tab is open.

## Console password policy

Every console account follows the same rules (env-tunable: `PW_MIN_LENGTH`, `PW_MAX_AGE_DAYS`,
`PW_HISTORY_KEEP`):

- **7+ characters** with **1 capital letter**, **1 lowercase letter** and **1 symbol** — enforced when an
  admin adds a user or resets one (`POST /api/users`, `POST /api/users/<id>/password`).
- **Rotation:** passwords older than **90 days** are rejected everywhere except the change page —
  the console redirects to `/account` (API calls get HTTP 403 telling you to change it there).
- **No reuse:** a new password may not match the current one or either of the **last 2** passwords.
  Recent hashes live in `users.password_history` (JSON); only werkzeug hashes are stored, never plaintext.
- Self-service change at `/account` (or `POST /api/me/password` with `{current,new}`), which requires the
  current password and restarts the rotation clock. The header shows how old your password is and how many
  days are left; the Users table shows each account's password age.

## Dependency pinning

Every `pip install` — in the image and in CI — runs with `--require-hashes`:

- `requirements.lock` — runtime deps resolved inside `python:3.15-alpine` (used by the Dockerfile).
- `requirements-ci.lock` — CI toolchain (app deps + `bandit` + `pip-audit`) resolved inside `python:3.12`.
- `scripts/gen-requirements-lock.sh` regenerates both (docker + PyPI artifact hashes for every
  platform, so one lock installs on the runner and in the Alpine image alike).
- `requirements.txt` stays the human-readable direct-pin list; `pip-audit` and the
  `Lock covers requirements.txt` CI step check it against the locks, so a Dependabot bump
  that forgets the locks fails loudly instead of shipping unpinned.
- The Dockerfile base image is pinned by digest; `dependabot/docker` proposes refreshes.

Vulnerability reporting is in [SECURITY.md](SECURITY.md).

## Running the container

The image runs as **uid 10001**. Docker bind-mounts `secrets/*` with host ownership, so
the secret files must be readable by that uid:

```bash
mkdir -p secrets && chmod 700 secrets
printf 'admin:<password>\n' > secrets/webgui_auth
# ... reddit_refresh_token, reddit_client_auth
sudo chown 10001:10001 secrets/* && chmod 600 secrets/*
mkdir -p /data-root  # state volume
docker compose up -d --build
```

If they are not, the admin account is never bootstrapped and login fails. The state volume
(`/data`) must also be owned by 10001:
`docker run --rm -v <project>_reddit-mod-state:/data alpine chown -R 10001:10001 /data`

## Security checks (run on every PR, required before merge; build-image waits for all of them)

- `verify` — hash-pinned pip install, lock-freshness check, py_compile, pip check, tracked-secrets guard
- `gitleaks` — secret scan (full history)
- `pip-audit` — known CVEs in requirements.txt
- `bandit` — Python static security analysis (medium+ severity)
- `hadolint` — Dockerfile lint
- `trivy-fs` — filesystem scan: dependency CVEs, secrets, Dockerfile misconfig (SARIF uploaded)
- `CodeQL` — GitHub code scanning (security-extended)
- `smoke` — builds the image, boots it with a **fresh database** and dummy secrets, then asserts: `/healthz`, successful `POST /login` (302 → `/`), authenticated `/`, `/api/status`, `/api/modqueue`, and 401 when unauthenticated
- `build-image` (main only) — waits for every check-run on the commit, builds the image, Trivy image scan (HIGH/CRITICAL fail, SARIF uploaded), pushes GHCR

Dependabot (weekly): pip, docker, docker-compose and github-actions ecosystems, grouped PRs.
`.trivyignore` documents the single accepted base-image SBOM artifact (CVE-2025-47273; setuptools is uninstalled from the runtime image).
