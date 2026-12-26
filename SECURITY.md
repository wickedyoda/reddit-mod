# Security policy

## Reporting a vulnerability

Please report security issues in this project **privately**, not in a public issue:

- GitHub private vulnerability reporting:
  <https://github.com/wickedyoda/reddit-mod/security/advisories/new>
- or email `security@wickedyoda.com` (GPG on request).

Include what you found, the affected version or commit, and steps to reproduce. I aim to
reply within 72 hours and to ship a fix or a written plan within 30 days.

## What this project is

A single-operator moderation console for r/glinet: Flask served by waitress inside a
non-root, read-only container, plus a background wiki-sync thread. It holds Reddit API
credentials and a local admin login, so it is deployed on a private network only.

## Hardening already in place

- **Container**: pinned base-image digest, hash-pinned pip installs
  (`requirements.lock` / `scripts/gen-requirements-lock.sh`), non-root UID 10001,
  `read_only: true`, `cap_drop: ALL`, `no-new-privileges`, `/tmp` as tmpfs.
- **Secrets**: Reddit credentials and the web login live in `secrets/` (0700 / 0600,
  bind-mounted read-only) and `.env`; both are git-ignored and the `verify` job fails if
  any secret-bearing path is ever tracked. Secret scanning + push protection are enabled.
- **Web console**: session cookies `HttpOnly` with configurable `Secure`/`SameSite`, idle
  timeout, CSRF protection on state-changing routes, per-user bcrypt-style werkzeug hashes,
  90-day forced password rotation with complexity rules and no reuse of the last two
  passwords, and an append-only audit log of every moderation action.
- **CI gates** (all required before merge): `verify` (syntax, pip check, tracked-secrets
  guard), `gitleaks` (full history), `pip-audit`, `bandit`, `hadolint`, `trivy-fs`,
  `CodeQL` (security-extended), plus a Trivy image scan on `main` that fails on
  HIGH/CRITICAL.

## Coordinated disclosure

Once a fix is released, a security advisory is published for the affected versions and the
reporter is credited on request.
