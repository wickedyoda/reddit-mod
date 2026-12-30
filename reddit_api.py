#!/usr/bin/env python3
"""Shared Reddit OAuth helpers for the r/glinet mod console / wiki sync bot.

Auth: refresh token + client authorization header, read from Docker secrets
(/run/secrets/reddit_refresh_token, /run/secrets/reddit_client_auth).
Access token is cached in a state file (/data/token.json).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SUBREDDIT = os.environ.get("SUBREDDIT", "glinet")
UA = os.environ.get("REDDIT_USER_AGENT", "linux:glinet-mod-console:1.0 (by /u/wickedwarlock84)")
STATE = Path(os.environ.get("TOKEN_STATE", "/data/token.json"))
SECRETS = Path(os.environ.get("SECRETS_DIR", "/run/secrets"))


def secret(name: str) -> str:
    return (SECRETS / name).read_text().strip()


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.chmod(tmp, 0o600)
    tmp.replace(STATE)


_TOKEN_LOCK = threading.Lock()


def access_token() -> str:
    st = load_state()
    if st.get("access_token") and st.get("expires_at", 0) > time.time() + 60:
        return st["access_token"]
    with _TOKEN_LOCK:
        st = load_state()
        if st.get("access_token") and st.get("expires_at", 0) > time.time() + 60:
            return st["access_token"]
        return _refresh_access_token(st)


def _refresh_access_token(st: dict) -> str:
    refresh = st.get("refresh_token") or secret("reddit_refresh_token")
    data = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": refresh}).encode()
    req = urllib.request.Request(
        "https://www.reddit.com/api/v1/access_token",
        data=data,
        headers={"Authorization": secret("reddit_client_auth"), "User-Agent": UA},
    )
    dbg = logging.getLogger("reddit-mod.reddit")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310
            j = json.load(r)
            dbg.debug(f"[reddit] POST /api/v1/access_token -> {r.status} expires_in={j.get('expires_in')} scope={str(j.get('scope', ''))[:80]}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        dbg.error(f"[reddit] token refresh failed: HTTP {e.code} {raw[:200]}")
        raise
    st["access_token"] = j["access_token"]
    st["expires_at"] = time.time() + int(j.get("expires_in", 3600)) - 60
    if j.get("refresh_token"):
        st["refresh_token"] = j["refresh_token"]
    save_state(st)
    return st["access_token"]


def http_json(url: str, method: str = "GET", form: dict | None = None, timeout: int = 45):
    dbg = logging.getLogger("reddit-mod.reddit")
    headers = {"Authorization": "bearer " + access_token(), "User-Agent": UA, "Accept": "application/json"}
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    started = time.monotonic()
    # log line is single-line: CR/LF stripped so a request-derived value cannot forge entries
    safe_url = url.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")[:200]
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310
            raw = r.read().decode("utf-8", "replace")
            dbg.debug(f"[reddit] {method} {safe_url} -> {r.status} {int((time.monotonic() - started) * 1000)}ms {raw[:300]}")
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        dbg.debug(f"[reddit] {method} {safe_url} -> {e.code} {int((time.monotonic() - started) * 1000)}ms {raw[:300]}")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw[:300]}
