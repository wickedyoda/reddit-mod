#!/usr/bin/env python3
"""r/glinet mod console: wiki sync (repo -> Reddit wiki), moderation (queue,
bans/mutes, modmail, mod log), console users, and a web GUI for it all.
Runs the sync loop in a background thread.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets as pysecrets
import sqlite3
import sys
import tempfile
import threading
import time
import zipfile
import urllib.parse
from collections import deque
from datetime import datetime, timezone
from functools import wraps
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from flask import (
    Flask,
    Response,
    g,
    jsonify,
    redirect,
    render_template_string,
    request,
    send_from_directory,
    session,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import reddit_api
import wiki_sync

SUBREDDIT = reddit_api.SUBREDDIT
INTERVAL = int(os.environ.get("SYNC_INTERVAL", "900"))
PORT = int(os.environ.get("PORT", "8080"))
_TRUTHY = ("1", "true", "yes", "on")
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0").lower() in _TRUTHY
PROXY_HOPS = max(1, int(os.environ.get("PROXY_HOPS", "1") or 1))
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0").lower() in _TRUTHY
COOKIE_SAMESITE = os.environ.get("COOKIE_SAMESITE", "Lax") or "Lax"
SESSION_HOURS = max(1, int(os.environ.get("SESSION_HOURS", "720") or 720))  # absolute cap: 30 days
IDLE_TIMEOUT = max(60, int(os.environ.get("IDLE_TIMEOUT", "432000") or 432000))  # idle logout: 5 days
# Password policy: minimum length, required character classes, forced rotation age,
# and how many previously used passwords may not be reused.)
PW_MIN_LENGTH = int(os.environ.get("PW_MIN_LENGTH", "7") or 7)
PW_MAX_AGE_DAYS = max(1, int(os.environ.get("PW_MAX_AGE_DAYS", "90") or 90))
PW_HISTORY_KEEP = max(0, int(os.environ.get("PW_HISTORY_KEEP", "2") or 2))
DB_PATH = os.environ.get("CONSOLE_DB", "/data/console.db")
SECRET_FILE = Path(os.environ.get("SESSION_SECRET_FILE", "/data/session_secret"))
STATIC_DIR = Path(__file__).resolve().parent / "static"

# --------------------------------------------------------------------------- logging
# All log output goes to stdout (docker logs) AND to $LOG_DIR/reddit-mod.log so the
# container keeps a file copy under /logs. LOG_LEVEL (debug|info|warning|error)
# controls verbosity for both sinks.
LOG_DIR = Path(os.environ.get("LOG_DIR", "/logs") or "/logs")
LOG_LEVEL_NAME = (os.environ.get("LOG_LEVEL", "INFO") or "INFO").strip().upper()
LOG_LEVEL = getattr(logging, LOG_LEVEL_NAME, None)
if not isinstance(LOG_LEVEL, int):
    LOG_LEVEL_NAME, LOG_LEVEL = "INFO", logging.INFO
LOG_FILE = LOG_DIR / "reddit-mod.log"
# Daily rotation: one file per day, the last LOG_RETENTION_DAYS kept, older ones deleted.
LOG_RETENTION_DAYS = max(1, int(os.environ.get("LOG_RETENTION_DAYS", "90") or 90))


def setup_logging() -> bool:
    """Attach stdout + file handlers to the root logger. True when the file is writable."""
    root = logging.getLogger()
    root.setLevel(LOG_LEVEL)
    if root.handlers:
        return any(isinstance(h, logging.FileHandler) for h in root.handlers)
    fmt = logging.Formatter("%(message)s")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = TimedRotatingFileHandler(
            LOG_FILE,
            when="midnight",
            interval=1,
            backupCount=LOG_RETENTION_DAYS,
            encoding="utf-8",
            utc=True,
        )
        fh.suffix = "%Y-%m-%d"
        fh.setFormatter(fmt)
        root.addHandler(fh)
        return True
    except OSError as exc:
        root.warning(f"[log] cannot open {LOG_FILE}: {type(exc).__name__}: {exc} — file logging disabled")
        return False


def log_files() -> list:
    """Every log file on disk we manage: the app log + its daily rotations + the audit log."""
    names = []
    try:
        names.extend(sorted(LOG_DIR.glob(LOG_FILE.name + "*"), key=lambda p: p.name))
    except OSError:
        pass
    try:
        if AUDIT_FILE.exists():
            names.append(AUDIT_FILE)
    except OSError:
        pass
    return [p for p in names if p.is_file()]


def purge_old_logs() -> int:
    """Delete rotated app logs older than LOG_RETENTION_DAYS. Returns how many went."""
    cutoff = time.time() - LOG_RETENTION_DAYS * 86400
    removed = 0
    try:
        for path in LOG_DIR.glob(LOG_FILE.name + ".*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed


def log(msg: str, level: str = "info") -> None:
    """Log through the root logger (stdout + $LOG_DIR/reddit-mod.log), filtered by LOG_LEVEL.

    Every line is flattened to one line and capped: CR/LF and other control characters are
    dropped so no request value can forge an extra log entry.
    """
    lvl = getattr(logging, str(level).strip().upper(), None)
    flat = " ".join(str(msg).splitlines())
    flat = "".join(ch for ch in flat if ch >= " " or ch == "\t")[:4000]
    logging.getLogger().log(lvl if isinstance(lvl, int) else logging.INFO, flat)
BOOT_AUTH_FILE = Path(os.environ.get("WEBGUI_AUTH_FILE", "/run/secrets/webgui_auth"))

AUDIT_FILE = Path(os.environ.get("AUDIT_LOG", "/data/audit.log"))
SYNC_LOG: deque = deque(maxlen=300)
LAST_SYNC: dict | None = None
SYNC_RUNNING = False
ACTION_LOG: deque = deque(maxlen=200)
STARTED = time.time()

app = Flask(__name__)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    SESSION_COOKIE_SAMESITE=COOKIE_SAMESITE,
    PERMANENT_SESSION_LIFETIME=SESSION_HOURS * 3600,
)
if TRUST_PROXY:
    # Behind nginx: honour X-Forwarded-For/Proto/Host/Port/Prefix from the proxy.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=PROXY_HOPS, x_proto=PROXY_HOPS, x_host=PROXY_HOPS, x_port=PROXY_HOPS, x_prefix=PROXY_HOPS)


# --------------------------------------------------------------------------- db / users
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def pw_problems(candidate: str) -> list[str]:
    """Policy failures for a candidate password (empty list = acceptable).

    Policy: minimum length, one capital letter, one lowercase letter and one
    symbol (anything that is not a letter or digit).
    """
    problems = []
    if len(candidate) < PW_MIN_LENGTH:
        problems.append(f"at least {PW_MIN_LENGTH} characters")
    if not re.search(r"[A-Z]", candidate):
        problems.append("one capital letter")
    if not re.search(r"[a-z]", candidate):
        problems.append("one lowercase letter")
    if not re.search(r"[^A-Za-z0-9]", candidate):
        problems.append("one symbol")
    return problems


def pw_policy_text() -> str:
    return (
        f"{PW_MIN_LENGTH}+ characters with 1 capital letter, 1 lowercase letter and 1 symbol; "
        f"may not reuse your last {PW_HISTORY_KEEP} passwords; must change every {PW_MAX_AGE_DAYS} days"
    )


def _parse_iso(ts):
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def pw_age_days(row) -> int | None:
    """Whole days since the password was last set."""
    dt = _parse_iso((row or {}).get("pw_set_at"))
    if dt is None:
        return None
    return max(0, int((datetime.now(timezone.utc) - dt).total_seconds() // 86400))


def pw_expired(row) -> bool:
    """Forced rotation: an admin flag ("change at next login") or an over-age password."""
    if (row or {}).get("must_change_pw"):
        return True
    age = pw_age_days(row)
    return age is None or age >= PW_MAX_AGE_DAYS


def pw_days_left(row) -> int:
    age = pw_age_days(row)
    return PW_MAX_AGE_DAYS if age is None else max(0, PW_MAX_AGE_DAYS - age)


def _history_hashes(row) -> list:
    try:
        h = json.loads((row or {}).get("password_history") or "[]")
    except (TypeError, ValueError):
        return []
    return [x for x in h if isinstance(x, str)] if isinstance(h, list) else []


def pw_reused(uid: int, candidate: str) -> bool:
    """True when candidate matches the current password or a recent one."""
    row = user_row(uid=uid, with_secret=True)
    if not row:
        return False
    hashes = [row.get("password_hash")] + _history_hashes(row)[:PW_HISTORY_KEEP]
    return any(h and check_password_hash(h, candidate) for h in hashes)


def set_user_password(uid: int, replacement: str):
    """Validate policy and history, then store the new password. (ok, error)."""
    problems = pw_problems(replacement)
    if problems:
        return False, "credential needs " + ", ".join(problems)
    if pw_reused(uid, replacement):
        return False, f"cannot reuse one of your last {PW_HISTORY_KEEP} passwords"
    row = user_row(uid=uid, with_secret=True)
    if not row:
        return False, "user not found"
    hist = ([row.get("password_hash")] + _history_hashes(row))[:PW_HISTORY_KEEP]
    conn = db()
    try:
        conn.execute(
            "UPDATE users SET password_hash=?, password_history=?, pw_set_at=?, must_change_pw=0 WHERE id=?",
            (generate_password_hash(replacement), json.dumps(hist), _now_iso(), uid),
        )
        conn.commit()
    finally:
        conn.close()
    return True, ""


def init_db() -> None:
    conn = db()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS subreddits (
            name TEXT PRIMARY KEY COLLATE NOCASE,
            created_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS user_subs (
            user_id INTEGER NOT NULL,
            subreddit TEXT NOT NULL COLLATE NOCASE,
            PRIMARY KEY (user_id, subreddit)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'mod',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            last_login TEXT,
            reddit_name TEXT,
            pw_set_at TEXT,
            password_history TEXT NOT NULL DEFAULT '[]',
            must_change_pw INTEGER NOT NULL DEFAULT 0
        )"""
    )
    cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
    if "reddit_name" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN reddit_name TEXT")
    if "pw_set_at" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN pw_set_at TEXT")
    if "password_history" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN password_history TEXT NOT NULL DEFAULT '[]'")
    if "must_change_pw" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN must_change_pw INTEGER NOT NULL DEFAULT 0")
    # Start the rotation clock for accounts that predate this column: the day the
    # account was created counts as the password's last change.
    conn.execute(
        "UPDATE users SET pw_set_at=? WHERE pw_set_at IS NULL OR pw_set_at=''",
        (_now_iso(),),
    )
    # The subreddit from $SUBREDDIT is always registered; existing console users are granted
    # it once so mods keep working after the multi-subreddit migration (admins see all anyway).
    conn.execute("INSERT OR IGNORE INTO subreddits (name, created_at) VALUES (?,?)", (SUBREDDIT, _now_iso()))
    if conn.execute("SELECT COUNT(*) FROM user_subs").fetchone()[0] == 0:
        conn.execute("INSERT OR IGNORE INTO user_subs (user_id, subreddit) SELECT id, ? FROM users", (SUBREDDIT,))
    conn.commit()
    if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0 and BOOT_AUTH_FILE.exists():
        raw = BOOT_AUTH_FILE.read_text().strip()
        user, _, pw = raw.partition(":")
        if user and pw:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, active, created_at, pw_set_at) VALUES (?,?,?,?,?,?)",
                (user, generate_password_hash(pw), "admin", 1, _now_iso(), _now_iso()),
            )
            conn.commit()
    conn.close()


def load_secret() -> str:
    try:
        s = SECRET_FILE.read_text().strip()
        if s:
            return s
    except Exception:
        pass
    s = pysecrets.token_hex(32)
    SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    SECRET_FILE.write_text(s)
    os.chmod(SECRET_FILE, 0o600)
    return s


init_db()
app.secret_key = load_secret()


def user_row(username: str | None = None, uid: int | None = None, with_secret: bool = False):
    """One console user as a dict. The default projection carries NO credential
    material — neither the hash nor the reuse-history hashes — so g.user, the
    templates, JSON responses and the audit trail never see password data. Only
    the verify/rotate paths ask for it (with_secret=True). Column lists are fixed
    literals (never built from input) so no query is string-constructed."""
    conn = db()
    try:
        if with_secret:
            if uid is not None:
                r = conn.execute(
                    "SELECT id,username,role,active,created_at,last_login,reddit_name,pw_set_at,must_change_pw,password_hash,password_history FROM users WHERE id=?",
                    (uid,),
                ).fetchone()
            else:
                r = conn.execute(
                    "SELECT id,username,role,active,created_at,last_login,reddit_name,pw_set_at,must_change_pw,password_hash,password_history FROM users WHERE username=?",
                    (username,),
                ).fetchone()
        else:
            if uid is not None:
                r = conn.execute(
                    "SELECT id,username,role,active,created_at,last_login,reddit_name,pw_set_at,must_change_pw FROM users WHERE id=?",
                    (uid,),
                ).fetchone()
            else:
                r = conn.execute(
                    "SELECT id,username,role,active,created_at,last_login,reddit_name,pw_set_at,must_change_pw FROM users WHERE username=?",
                    (username,),
                ).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def current_user():
    """The signed-in console user WITHOUT credential material: verification uses a
    throwaway row, and what lands in g.user/session is the safe projection."""
    def safe(uid):
        return user_row(uid=uid)

    if "uid" in session:
        last = int(session.get("last_seen") or 0)
        if last and (time.time() - last) > IDLE_TIMEOUT:
            session.clear()
            g.session_timed_out = True
            return None
        secret = user_row(uid=session["uid"], with_secret=True)
        if secret and secret["active"]:
            session["last_seen"] = int(time.time())
            return safe(secret["id"])
        session.pop("uid", None)
    auth = request.authorization
    if auth and auth.username and auth.password:
        secret = user_row(username=auth.username, with_secret=True)
        if secret and secret["active"] and check_password_hash(secret["password_hash"], auth.password):
            return safe(secret["id"])
    return None


REDDIT_ME = ""


def reddit_me() -> str:
    """The Reddit account the console is authenticated as (cached, used for mod checks)."""
    global REDDIT_ME
    if REDDIT_ME:
        return REDDIT_ME
    try:
        st, j = rget("/api/v1/me?raw_json=1")
    except Exception as exc:  # noqa: BLE001 — token/network problems must not 502 the route
        log(f"[reddit] /api/v1/me failed: {type(exc).__name__}", "warning")
        return REDDIT_ME
    if st == 200 and isinstance(j, dict) and j.get("name"):
        REDDIT_ME = str(j["name"])
    return REDDIT_ME


def all_subs() -> list:
    """Every subreddit registered in the console."""
    conn = db()
    try:
        return [r["name"] for r in conn.execute("SELECT name FROM subreddits ORDER BY name COLLATE NOCASE").fetchall()]
    finally:
        conn.close()


def user_sub_list(uid: int, role: str) -> list:
    """Subreddits a console user may moderate. Admins get every sub in the app."""
    subs = all_subs()
    if role == "admin":
        return subs
    conn = db()
    try:
        rows = conn.execute("SELECT subreddit FROM user_subs WHERE user_id=?", (uid,)).fetchall()
    finally:
        conn.close()
    mine = {r["subreddit"].lower() for r in rows}
    return [x for x in subs if x.lower() in mine]


def pick_known_subs(want) -> list:
    """Intersect a requested subreddit list with the subreddits attached to this app."""
    if not isinstance(want, list):
        return []
    known = {x.lower(): x for x in all_subs()}
    return [known[str(x).strip().lower()] for x in want if str(x).strip().lower() in known]


def current_sub() -> str | None:
    """The subreddit this request acts on: session choice validated against the user's
    allowed list, falling back to the default SUBREDDIT (when allowed) or the first allowed."""
    u = g.get("user")
    if not u:
        return None
    allowed = user_sub_list(u["id"], u["role"])
    if not allowed:
        return None
    pick = session.get("sub")
    if not pick or pick.lower() not in {x.lower() for x in allowed}:
        pick = next((x for x in allowed if x.lower() == SUBREDDIT.lower()), allowed[0])
        session["sub"] = pick
    return pick


def login_required(admin: bool = False, allow_password_page: bool = False):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **k):
            u = current_user()
            if not u:
                if request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "auth required"}), 401
                return redirect("/login?timeout=1" if getattr(g, "session_timed_out", False) else "/login")
            if admin and u["role"] != "admin":
                return jsonify({"ok": False, "error": "admin only"}), 403
            if pw_expired(u) and not allow_password_page:
                # Forced rotation: every other route sends them to the password page.
                why = (
                    "an admin requires a new password — change it at /account"
                    if u.get("must_change_pw")
                    else f"password older than {PW_MAX_AGE_DAYS} days — change it at /account"
                )
                if request.path.startswith("/api/") or request.headers.get("Accept", "").startswith("application/json"):
                    return jsonify({"ok": False, "error": why}), 403
                if request.path not in ("/account", "/logout"):
                    return redirect(f"/account?forced={pw_days_left(u)}")
            g.user = u
            if current_sub() is None and request.path not in ("/account", "/logout"):
                if request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "no subreddits assigned to your account — ask an admin"}), 403
                return ("No subreddits are assigned to your console account yet. Ask an admin to grant access.", 403)
            return fn(*a, **k)

        return wrapper

    return deco


AUDIT_LOCK = threading.Lock()


def _audit_user() -> str:
    """Audit-trail identity: the signed-in username only, read back by a narrow
    query so no credential material ever rides along into the log.
    Returns system outside a request (background bulk jobs pass the user explicitly)."""
    try:
        uid = session.get("uid")
        if not uid:
            auth = request.authorization
            uid = None
            if auth and auth.username:
                row = user_row(username=auth.username)
                uid = row["id"] if row else None
        if not uid:
            return "system"
        conn = db()
        try:
            row = conn.execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone()
        finally:
            conn.close()
        return (row["username"] if row else "system") or "system"
    except RuntimeError:
        return "system"
    except Exception:
        return "system"


def audit_append(entry: dict) -> None:
    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_LOCK, AUDIT_FILE.open("a", encoding="utf-8") as fh:
            # Entries hold timestamps, usernames, action names and short ids only.
            # user_row()'s default projection excludes password_hash/password_history
            # and the verify/rotate paths keep those in locals that never reach this
            # writer, so no credential can be stored here.
            # codeql[py/clear-text-storage-sensitive-data]
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        log(f"audit log write failed: {type(exc).__name__}", "warning")


def load_audit_log() -> None:
    try:
        if not AUDIT_FILE.exists():
            return
        lines = AUDIT_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
        for line in reversed(lines):
            try:
                ACTION_LOG.appendleft(json.loads(line))
            except Exception:
                continue
    except Exception as exc:  # noqa: BLE001
        log(f"audit log read failed: {type(exc).__name__}", "warning")


def log_action(action: str, detail: str, ok: bool, user: str | None = None) -> None:
    entry = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "user": user or _audit_user(),
        "action": action,
        "detail": detail,
        "ok": ok,
    }
    ACTION_LOG.appendleft(entry)
    audit_append(entry)
    # Same reasoning as audit_append above: scalar identifiers only, no credentials.
    # codeql[py/clear-text-logging-sensitive-data]
    log(f"{entry['at']} [audit] {entry['user']} {entry['action']} {entry['detail']} ok={entry['ok']}")


# --------------------------------------------------------------------------- sync loop
class SyncLoop(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self._wake = threading.Event()
        self._lock = threading.Lock()

    def wake(self):
        self._wake.set()

    def run(self):
        while True:
            self.run_once()
            self._wake.wait(INTERVAL)
            self._wake.clear()

    def run_once(self):
        global SYNC_RUNNING, LAST_SYNC
        if not self._lock.acquire(blocking=False):
            return
        SYNC_RUNNING = True
        try:
            purge_old_logs()
            s = wiki_sync.sync_once(SYNC_LOG)
            LAST_SYNC = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ok": s.get("failed", 1) == 0, "summary": s}
            log_action("wiki:sync", json.dumps(s), s.get("failed", 1) == 0)
        except Exception as exc:  # noqa: BLE001
            wiki_sync.log(SYNC_LOG, f"sync cycle failed: {type(exc).__name__}")
            log("sync cycle exception: " + repr(exc), "error")
            LAST_SYNC = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ok": False, "error": "sync failed — see container log"}
            log_action("wiki:sync", type(exc).__name__, False)
        finally:
            SYNC_RUNNING = False
            self._lock.release()


loop = SyncLoop()


# --------------------------------------------------------------------------- reddit helpers
def rget(path: str):
    return reddit_api.http_json("https://oauth.reddit.com" + path)


def rpost(path: str, form: dict):
    return reddit_api.http_json("https://oauth.reddit.com" + path, method="POST", form=form)


def post_errors(res) -> list:
    if not isinstance(res, dict):
        return []
    j = res.get("json")
    if isinstance(j, dict):
        return j.get("errors") or []
    if isinstance(j, list):
        return j
    return []


# --------------------------------------------------------------------------- helpers
def iso_to_epoch(s) -> int:
    if isinstance(s, (int, float)):
        return int(s)
    try:
        from datetime import datetime, timezone

        return int(datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
    except Exception:
        return 0


def strip_html(s: str) -> str:
    import re

    s = re.sub(r"<[^>]+>", " ", s or "")
    for a, b in (("&gt;", ">"), ("&lt;", "<"), ("&amp;", "&"), ("&#x200B;", ""), ("&quot;", '"')):
        s = s.replace(a, b)
    return s.strip()


def as_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "yes")


# --------------------------------------------------------------------------- moderation
# Mod queue categories shown in the Reddit mod tools, mapped to the listing
# endpoint that backs each one. "Needs Review" is the classic about/modqueue
# (reports + spam-filtered + AutoMod-flagged items pending action); "Removed"
# is the about/spam listing (mod- and admin-removed items); the rest are their
# own about/* listings. The category query param must come from this whitelist.
MODQUEUE_CATEGORIES = {
    "needs_review": ("about/modqueue", "Needs Review"),
    "reported": ("about/reports", "Reported"),
    "removed": ("about/spam", "Removed"),
    "edited": ("about/edited", "Edited"),
    "unmoderated": ("about/unmoderated", "Unmoderated"),
}


def modqueue(limit: int = 50, category: str = "needs_review", after: str | None = None) -> dict:
    category = (category or "needs_review").strip().lower()
    spec = MODQUEUE_CATEGORIES.get(category)
    if not spec:
        return {"ok": False, "status": 400, "error": "unknown mod queue category"}
    endpoint, label = spec
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 50
    if after and not re.fullmatch(r"(t1|t3)_[A-Za-z0-9]+", str(after)):
        after = None
    url = f"/r/{current_sub()}/{endpoint}?limit={limit}&raw_json=1"
    if after:
        url += "&after=" + urllib.parse.quote(str(after), safe="")
    st, j = rget(url)
    if st != 200:
        return {"ok": False, "status": st, "error": str(j)[:300]}
    listing = j.get("data") or {}
    items = []
    admin_removed = 0
    for ch in listing.get("children", []):
        d = ch.get("data", {})
        rc = d.get("removed_by_category")
        # Removed by Reddit admins/legal: genuinely not approvable through the API.
        # "reddit" is the generic bucket (Crowd Control, reputation filter, spam filter) —
        # those CAN be approved (modlog: approvelink … unspam).
        is_admin_removed = rc in ("anti_evil_ops", "community_ops", "content_takedown", "copyright_takedown")
        if "Removed by Reddit" in ((d.get("body") or "") + " " + (d.get("selftext") or "") + " " + (d.get("title") or "")):
            is_admin_removed = True
        if is_admin_removed:
            admin_removed += 1
        reports = []
        for r in (d.get("mod_reports") or []) + (d.get("user_reports") or []):
            if isinstance(r, (list, tuple)) and r:
                reports.append(f"{r[0]} x{r[1]}" if len(r) > 1 else str(r[0]))
        edited = d.get("edited")
        edited_utc = int(edited) if isinstance(edited, (int, float)) and not isinstance(edited, bool) and edited else None
        raw_body = d.get("body") or d.get("selftext") or ""
        post_url = (d.get("url") or "") if (ch.get("kind") == "t3" and not d.get("is_self")) else ""
        items.append(
            {
                "kind": ch.get("kind"),
                "id": d.get("name"),
                "title": d.get("title") or d.get("link_title") or "",
                "body": raw_body[:4000],
                "body_truncated": len(raw_body) > 4000,
                "self_post": bool(d.get("is_self")),
                "url": post_url,
                "author": d.get("author"),
                "created_utc": d.get("created_utc"),
                "edited_utc": edited_utc,
                "score": d.get("score"),
                "num_comments": d.get("num_comments"),
                "permalink": "https://www.reddit.com" + (d.get("permalink") or ""),
                "reports": reports,
                "locked": bool(d.get("locked")),
                "removed_by_category": rc,
                "reddit_removed": bool(rc),
                "admin_removed": is_admin_removed,
            }
        )
    return {
        "ok": True, "items": items, "admin_removed": admin_removed, "category": category, "label": label,
        "after": listing.get("after"), "before": listing.get("before"),
        "has_more": bool(listing.get("after")), "limit": limit,
    }


def _ml_clean(v) -> str:
    s = "" if v is None else str(v)
    return "" if s in ("None", "null", "undefined") else s


def modlog(limit: int = 30) -> dict:
    st, j = rget(f"/r/{current_sub()}/about/log?limit={limit}&raw_json=1")
    if st != 200:
        return {"ok": False, "status": st, "error": str(j)[:300]}
    out = []
    for ch in j.get("data", {}).get("children", []):
        d = ch.get("data", {})
        author = _ml_clean(d.get("target_author"))
        action = _ml_clean(d.get("action")) or ""
        fullname = _ml_clean(d.get("target_fullname"))
        permalink = _ml_clean(d.get("target_permalink"))
        out.append(
            {
                "mod": d.get("mod"),
                "target_author": author,
                "user_url": (f"https://www.reddit.com/user/{author}") if author else "",
                "action": action,
                "created_utc": d.get("created_utc"),
                "title": _ml_clean(d.get("target_title")),
                "body": _ml_clean(d.get("target_body"))[:160],
                "description": _ml_clean(d.get("description")),
                "details": _ml_clean(d.get("details")),
                "target_fullname": fullname,
                "content_kind": "comment" if fullname.startswith("t1_") else ("post" if fullname.startswith("t3_") else ""),
                "permalink": ("https://www.reddit.com" + permalink) if permalink else "",
                "modlog_url": f"https://old.reddit.com/r/{current_sub()}/about/log/?type={action}" if action else f"https://old.reddit.com/r/{current_sub()}/about/log/",
            }
        )
    return {"ok": True, "items": out}


MODERATE_ACTIONS = {
    "approve": ("/api/approve", {"api_type": "json"}),
    "remove": ("/api/remove", {"spam": "false", "api_type": "json"}),
    "spam": ("/api/remove", {"spam": "true", "api_type": "json"}),
    "lock": ("/api/lock", {"api_type": "json"}),
    "unlock": ("/api/unlock", {"api_type": "json"}),
    "ignore_reports": ("/api/ignore_reports", {"api_type": "json"}),
}


def moderate(thing_id: str, action: str, reason_id: str = "", mod_note: str = "", user: str | None = None) -> dict:
    if action not in MODERATE_ACTIONS:
        return {"ok": False, "error": f"unknown action {action!r}"}
    path, base = MODERATE_ACTIONS[action]
    form = dict(base)
    form["id"] = thing_id
    st, res = rpost(path, form)
    errors = post_errors(res)
    ok = st == 200 and not errors
    reason_ok = None
    if ok and action == "remove" and (reason_id or mod_note):
        payload = {"item_ids": [thing_id], "mod_note": mod_note or "", "reason_id": reason_id or None}
        st2, res2 = rpost("/api/v1/modactions/removal_reasons", {"json": json.dumps(payload)})
        errors2 = post_errors(res2)
        reason_ok = st2 == 200 and not errors2
        if not reason_ok:
            errors = errors2
    log_action(f"mod:{action}", thing_id + (f" reason={reason_id[:8]}" if reason_id else ""), ok, user=user)
    log(f"[moderate] {action} {thing_id} -> status={st} ok={ok} errors={errors} body={json.dumps(res, ensure_ascii=False)[:400]}", "debug")
    out = {"ok": ok, "status": st, "errors": errors}
    if reason_ok is not None:
        out["reason_ok"] = reason_ok
    if not ok:
        msg = ""
        if isinstance(res, dict):
            m = res.get("message") or res.get("reason")
            if isinstance(m, str) and m:
                msg = m
            elif isinstance(res.get("error"), str):
                msg = res.get("error")
        if not msg and errors:
            msg = json.dumps(errors)[:300]
        if st == 403 and action == "approve":
            msg = (msg + " " if msg else "") + "(HTTP 403 — Reddit refused the approve; very old/archived items cannot be approved)"
        elif st == 500:
            msg = (msg + " " if msg else "") + "(HTTP 500 — Reddit refused the action; content Reddit itself removed often cannot be approved this way)"
        elif msg:
            msg = f"{msg} (HTTP {st})"
        out["error"] = msg or f"Reddit returned HTTP {st}"
    return out


MOD_PERMS = ("access", "chat_config", "chat_operator", "config", "flair", "mail", "posts", "wiki")


def perms_string(perms):
    if perms is None:
        return "+all"
    chosen = [p for p in MOD_PERMS if p in perms]
    omitted = [p for p in MOD_PERMS if p not in perms]
    return ",".join(["-all"] + ["-" + p for p in omitted] + ["+" + p for p in chosen])


def removal_reasons() -> dict:
    st, j = rget(f"/api/v1/{current_sub()}/removal_reasons")
    if st != 200 or not isinstance(j, dict):
        return {"ok": False, "status": st, "error": str(j)[:200]}
    data = j.get("data") or {}
    out = [
        {"id": (v.get("id") if isinstance(v, dict) else None) or k, "title": (v.get("title") if isinstance(v, dict) else "") or "", "message": (v.get("message") if isinstance(v, dict) else "") or ""}
        for k, v in (data.items() if isinstance(data, dict) else [])
    ]
    out.sort(key=lambda x: x["title"].lower())
    return {"ok": True, "items": out}


def link_flairs() -> dict:
    st, j = rget(f"/r/{current_sub()}/api/link_flair_v2")
    if st != 200 or not isinstance(j, list):
        return {"ok": False, "status": st, "error": str(j)[:200]}
    out = [
        {"id": f.get("id"), "text": f.get("text") or "", "text_editable": bool(f.get("text_editable")),
         "background_color": f.get("background_color") or "", "text_color": f.get("text_color") or "",
         "mod_only": bool(f.get("mod_only"))}
        for f in j if isinstance(f, dict)
    ]
    return {"ok": True, "items": out}


def set_flair(link: str, template_id: str, text: str = "") -> dict:
    if not link.startswith("t3_"):
        return {"ok": False, "error": "link flair applies to posts (t3_...)"}
    form = {"link": link, "flair_template_id": template_id}
    if text:
        form["text"] = text
    st, res = rpost(f"/r/{current_sub()}/api/selectflair/", form)
    errors = post_errors(res)
    ok = st == 200 and not errors
    log_action("flair:set", f"{link} -> {template_id[:12]}", ok)
    return {"ok": ok, "status": st, "errors": errors}


def moderator_invite(username: str, perms) -> dict:
    username = username.strip().lstrip("u/")
    if not username:
        return {"ok": False, "error": "username required"}
    form = {"name": username, "type": "moderator_invite", "permissions": perms_string(perms), "api_type": "json"}
    st, res = rpost(f"/r/{current_sub()}/api/friend/", form)
    errors = post_errors(res)
    ok = st == 200 and not errors
    log_action("mod:invite", f"{username} ({form['permissions'][:40]})", ok)
    return {"ok": ok, "status": st, "errors": errors}


def moderator_remove(username: str) -> dict:
    username = username.strip().lstrip("u/")
    if not username:
        return {"ok": False, "error": "username required"}
    form = {"name": username, "type": "moderator", "api_type": "json"}
    st, res = rpost(f"/r/{current_sub()}/api/unfriend/", form)
    errors = post_errors(res)
    ok = st == 200 and not errors
    log_action("mod:remove", username, ok)
    return {"ok": ok, "status": st, "errors": errors}


def user_action(action: str, username: str, reason: str = "", note: str = "", duration: int = 0, message: str = "") -> dict:
    username = username.strip().lstrip("u/")
    if not username:
        return {"ok": False, "error": "username required"}
    if action == "ban":
        form = {"name": username, "type": "banned", "api_type": "json",
                "ban_reason": reason or "", "note": note or "", "ban_message": message or ""}
        try:
            form["duration"] = str(int(duration or 0))
        except Exception:
            form["duration"] = "0"
        path = f"/r/{current_sub()}/api/friend"
    elif action == "unban":
        form = {"name": username, "type": "banned", "api_type": "json"}
        path = f"/r/{current_sub()}/api/unfriend"
    elif action == "mute":
        form = {"name": username, "type": "muted", "api_type": "json"}
        path = f"/r/{current_sub()}/api/friend"
    elif action == "unmute":
        form = {"name": username, "type": "muted", "api_type": "json"}
        path = f"/r/{current_sub()}/api/unfriend"
    elif action == "approve_user":
        form = {"name": username, "type": "contributor", "api_type": "json"}
        path = f"/r/{current_sub()}/api/friend"
    elif action == "unapprove_user":
        form = {"name": username, "type": "contributor", "api_type": "json"}
        path = f"/r/{current_sub()}/api/unfriend"
    else:
        return {"ok": False, "error": f"unknown user action {action!r}"}
    st, res = rpost(path, form)
    errors = post_errors(res)
    ok = st == 200 and not errors
    log_action(f"user:{action}", username + (f" ({reason})" if reason else ""), ok)
    return {"ok": ok, "status": st, "errors": errors, "result": res if not ok else None}


def conv_subreddit(conv: dict) -> str:
    """The subreddit a modmail conversation belongs to (the API's owner.displayName)."""
    owner = (conv or {}).get("owner") or {}
    return str(owner.get("displayName") or "") if isinstance(owner, dict) else ""


def modmail_other_sub_error(their: str) -> dict:
    return {
        "ok": False,
        "error": f"that modmail belongs to r/{their} — switch the console to r/{their} to open it",
        "subreddit": their,
    }


def conv_guard(cid: str, sub: str | None = None) -> dict | None:
    """Refuse a conversation that belongs to a subreddit other than the selected one.
    Returns an error dict, or None when the conversation is ours."""
    st, j = rget(f"/api/mod/conversations/{cid}")
    if st != 200:
        return {"ok": False, "status": st, "error": str(j)[:300]}
    their = conv_subreddit(j.get("conversation") or {})
    cur = sub or current_sub()
    if their and cur and their.lower() != cur.lower():
        return modmail_other_sub_error(their)
    return None


def modmail_list(limit: int = 25) -> dict:
    st, j = rget(f"/api/mod/conversations?limit={limit}&sort=recent")
    if st != 200:
        return {"ok": False, "status": st, "error": str(j)[:300]}
    convs = j.get("conversations") or {}
    cur = (current_sub() or "").lower()
    out = []
    skipped = 0
    for cid, c in convs.items():
        owner = conv_subreddit(c)
        if not owner or (cur and owner.lower() != cur):
            skipped += 1
            continue
        part = c.get("participant") or {}
        authors = c.get("authors") or []
        names = []
        for a in authors if isinstance(authors, list) else []:
            if isinstance(a, dict):
                names.append(a.get("name") or "")
            else:
                names.append(str(a))
        out.append(
            {
                "id": cid,
                "subject": c.get("subject") or "",
                "subreddit": owner,
                "authors": ", ".join(n for n in names if n),
                "author": (part.get("name") if isinstance(part, dict) else str(part or "")) or (names[0] if names else ""),
                "participant": part.get("name") if isinstance(part, dict) else str(part or ""),
                "lastUpdated": iso_to_epoch(c.get("lastUpdated")),
                "lastUpdatedStr": str(c.get("lastUpdated") or ""),
                "numMessages": int(c.get("numMessages") or 0),
                "muted": as_bool(c.get("muted")),
                "isInternal": as_bool(c.get("isInternal")),
                "unread": as_bool(c.get("isUnread") or c.get("lastUnread")),
                "highlighted": as_bool(c.get("isHighlighted") or c.get("highlighted")),
            }
        )
    out.sort(key=lambda x: x.get("lastUpdated") or 0, reverse=True)
    if skipped:
        log(f"[modmail] hid {skipped} conversation(s) that belong to other subreddits (showing r/{current_sub()})", "debug")
    return {"ok": True, "items": out, "subreddit": current_sub(), "hidden_other_subs": skipped}


def modmail_thread(cid: str) -> dict:
    st, j = rget(f"/api/mod/conversations/{cid}")
    if st != 200:
        return {"ok": False, "status": st, "error": str(j)[:300]}
    conv = j.get("conversation") or {}
    their = conv_subreddit(conv)
    cur = current_sub()
    if their and cur and their.lower() != cur.lower():
        return modmail_other_sub_error(their)
    msgs = []
    for m in (j.get("messages") or {}).values():
        a = m.get("author") or {}
        author = a.get("name") if isinstance(a, dict) else str(a)
        body = m.get("bodyMarkdown") or strip_html(m.get("body") or "")
        msgs.append(
            {
                "id": m.get("id"),
                "author": author or "",
                "date": iso_to_epoch(m.get("date")),
                "dateStr": str(m.get("date") or ""),
                "body": body,
                "isInternal": as_bool(m.get("isInternal")),
                "isAuthorHidden": as_bool(m.get("isAuthorHidden") or (isinstance(a, dict) and a.get("isHidden"))),
            }
        )
    msgs.sort(key=lambda x: x.get("date") or 0)
    return {
        "ok": True,
        "conversation": {
            "id": conv.get("id"),
            "subject": conv.get("subject") or "",
            "state": conv.get("state") or "new",
            "isHighlighted": as_bool(conv.get("isHighlighted")),
            "numMessages": int(conv.get("numMessages") or 0),
            "subreddit": their,
            "author": (
                (conv.get("participant") or {}).get("name")
                if isinstance(conv.get("participant"), dict)
                else str(conv.get("participant") or "")
            ) or next((m["author"] for m in msgs if m.get("author")), ""),
        },
        "messages": msgs,
    }


def modmail_reply(cid: str, body: str, internal: bool = False, author_hidden: bool = False) -> dict:
    body = (body or "").strip()
    if not body:
        return {"ok": False, "error": "empty body"}
    wrong = conv_guard(cid)
    if wrong:
        return wrong
    form = {
        "body": body,
        "isAuthorHidden": "true" if author_hidden else "false",
        "isInternal": "true" if internal else "false",
        "api_type": "json",
    }
    st, res = rpost(f"/api/mod/conversations/{cid}", form)
    errors = post_errors(res)
    ok = st in (200, 201) and not errors
    log_action("modmail:reply", cid[:40] + (" internal" if internal else "") + (" hidden" if author_hidden else ""), ok)
    return {"ok": ok, "status": st, "errors": errors, "result": res if not ok else None}


MODMAIL_ACTIONS = ("archive", "unarchive", "highlight", "unhighlight", "mute", "unmute", "read", "unread")


def modmail_action(cid: str, action: str, days: int = 3, user: str | None = None, sub: str | None = None) -> dict:
    if action not in MODMAIL_ACTIONS:
        return {"ok": False, "error": f"unknown action {action!r}"}
    wrong = conv_guard(cid, sub=sub)
    if wrong:
        return wrong
    if action in ("archive", "unarchive", "highlight", "mute", "unmute"):
        if action == "mute":
            d = int(days) if days in (3, 7, 28) else 3
            st, res = rpost(f"/api/mod/conversations/{cid}/mute?num_hours={d * 24}", {})
        else:
            st, res = rpost(f"/api/mod/conversations/{cid}/{action}", {})
    elif action == "unhighlight":
        st, res = reddit_api.http_json(f"https://oauth.reddit.com/api/mod/conversations/{cid}/highlight", method="DELETE")
    elif action in ("read", "unread"):
        st, res = rpost(f"/api/mod/conversations/{action}", {"conversationIds": cid})
    else:
        return {"ok": False, "error": "unhandled action"}
    errors = post_errors(res)
    ok = st in (200, 201, 204) and not errors
    log_action("modmail:" + action, cid[:40], ok, user=user)
    return {"ok": ok, "status": st, "errors": errors, "result": res if not ok else None}


def sub_info() -> dict:
    st, about = rget(f"/r/{current_sub()}/about?raw_json=1")
    st_m, mods = rget(f"/r/{current_sub()}/about/moderators?raw_json=1")
    st_r, rules = rget(f"/r/{current_sub()}/about/rules?raw_json=1")
    d = (about.get("data") or {}) if st == 200 else {}
    modchildren = ((mods.get("data") or {}).get("children") or []) if st_m == 200 else []
    modlist = [m.get("name") for m in modchildren]
    moddetail = [{"name": m.get("name"), "permissions": m.get("mod_permissions") or []} for m in modchildren]
    rulelist = [{"title": r.get("short_name") or r.get("description") or "", "desc": r.get("description") or ""} for r in (rules.get("rules") or [])] if st_r == 200 else []
    return {
        "ok": st == 200,
        "subreddit": d.get("display_name"),
        "title": d.get("title"),
        "subscribers": d.get("subscribers"),
        "public_description": d.get("public_description"),
        "moderators": modlist,
        "moderators_detail": moddetail,
        "rules": rulelist,
    }


@app.after_request
def _log_request(resp):
    try:
        u = getattr(g, "user", None)
        uname = (u or {}).get("username", "-") if isinstance(u, dict) else "-"
        log(
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} [http] {request.remote_addr} {uname} {request.method} {request.path} -> {resp.status_code}"
        )
        if request.query_string:
            # only the size of the query string is logged — values may contain user data
            log(f"[http:debug] {request.method} {request.path} query_len={len(request.query_string)} ua={request.headers.get('User-Agent', '')[:120]}", "debug")
    except Exception:  # noqa: BLE001
        pass
    return resp


# --------------------------------------------------------------------------- routes: auth
LOGIN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in — r/glinet mod console</title><link rel="icon" href="/favicon.ico" sizes="any"><link rel="icon" type="image/png" href="/favicon.png"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#12121a;color:#e6e6ef;min-height:100vh;display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:12px;padding:14px 20px;background:#1a1a26;border-bottom:1px solid #2b2b3d}
header img.logo{width:40px;height:40px;border-radius:9px;display:block}
header h1{font-size:18px;margin:0}
header .sub{font-size:12px;opacity:.6}
.wrap{flex:1;display:flex;justify-content:center;align-items:center;padding:24px}
.card{background:#1a1a26;border:1px solid #2b2b3d;border-radius:10px;padding:22px 24px;width:340px;max-width:100%}
.card h2{font-size:15px;margin:0 0 4px}
.sub{font-size:12px;opacity:.65;margin-bottom:6px}
label{display:block;font-size:12px;opacity:.7;margin:12px 0 4px}
input{width:100%;background:#0e0e15;color:#e6e6ef;border:1px solid #34344c;border-radius:6px;padding:8px 10px;font:inherit}
input:focus{outline:none;border-color:#6a5cd0}
button{width:100%;margin-top:16px;padding:9px;border:none;border-radius:6px;background:#4b3fa8;color:#fff;cursor:pointer;font:inherit}
button:hover{background:#5a4bc4}
.msg{font-size:12px;margin-top:10px;min-height:16px}
.msg.err{color:#ff8a9b}.msg.ok{color:#7fe0a8}
.foot{font-size:11px;opacity:.5;margin-top:14px}
</style></head>
<body>
<header><img class="logo" src="/logo.png" alt="r/glinet mod console logo" width="40" height="40"><h1>r/glinet mod console</h1><span class="sub">moderation &amp; wiki sync</span></header>
<div class="wrap"><form class="card" method="post" action="/login">
<h2>Sign in</h2><div class="sub">Use your console account (ask an admin if you don't have one).</div>
<label for="u">Username</label><input id="u" name="username" autocomplete="username" autofocus>
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password">
<button type="submit">Sign in</button>
{{ msg }}
<div class="foot">Sessions end after {{ idle }} of no activity.</div>
</form></div></body></html>"""


def _idle_label() -> str:
    secs = IDLE_TIMEOUT
    if secs % 86400 == 0:
        d = secs // 86400
        return f"{d} day" + ("" if d == 1 else "s")
    if secs % 3600 == 0:
        h = secs // 3600
        return f"{h} hour" + ("" if h == 1 else "s")
    m = max(1, secs // 60)
    return f"{m} minute" + ("" if m == 1 else "s")


# --------------------------------------------------------------------------- routes: brand assets
@app.get("/logo.png")
def brand_logo():
    return send_from_directory(STATIC_DIR, "logo.png", max_age=86400)


@app.get("/favicon.ico")
def brand_favicon_ico():
    return send_from_directory(STATIC_DIR, "favicon.ico", max_age=86400)


@app.get("/favicon.png")
def brand_favicon_png():
    return send_from_directory(STATIC_DIR, "favicon.png", max_age=86400)


@app.get("/apple-touch-icon.png")
def brand_touch_icon():
    return send_from_directory(STATIC_DIR, "logo-180.png", max_age=86400)


@app.get("/login")
def login_page():
    msg = ""
    if request.args.get("err"):
        msg = '<div class="msg err">Wrong username or password.</div>'
    elif request.args.get("timeout"):
        msg = '<div class="msg err">Session timed out after inactivity — please sign in again.</div>'
    return render_template_string(LOGIN_HTML, msg=msg, idle=_idle_label())


@app.post("/login")
def login_post():
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    secret = user_row(username=username, with_secret=True)
    if not secret or not secret["active"] or not check_password_hash(secret["password_hash"], password):
        if username:
            log_action("console:login", username, False)
        return redirect("/login?err=1")
    session.clear()
    session["uid"] = secret["id"]
    session["last_seen"] = int(time.time())
    session.permanent = True
    conn = db()
    conn.execute("UPDATE users SET last_login=? WHERE id=?", (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), secret["id"]))
    conn.commit()
    conn.close()
    log_action("console:login", username, True)
    return redirect("/")


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.errorhandler(Exception)
def api_error_handler(exc):
    """Reddit/network failures must reach the GUI as JSON, never as an HTML 500."""
    from werkzeug.exceptions import HTTPException

    if isinstance(exc, HTTPException):
        return exc  # normal 404/405/etc.
    log(f"[error] {request.method} {request.path} -> {type(exc).__name__}: {exc}", "error")
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 502
    return ("Internal server error — see the container log", 500)


@app.get("/healthz")
def healthz():
    return Response("ok\n", mimetype="text/plain")


# --------------------------------------------------------------------------- routes: api
@app.get("/")
@login_required()
def _render_page(tab: str = "modqueue"):
    row = user_row(uid=g.user["id"], with_secret=True) or g.user
    age = pw_age_days(row)
    html = HTML.replace("__SUB__", current_sub() or SUBREDDIT).replace("__USER__", g.user["username"]).replace("__ROLE__", g.user["role"])
    html = html.replace("__LOGRETENTION__", str(LOG_RETENTION_DAYS))
    html = html.replace("__ADMIN__", "1" if g.user["role"] == "admin" else "0").replace("__TAB__", tab)
    html = html.replace("__PWMIN__", str(PW_MIN_LENGTH))
    html = html.replace(
        "__PWPOLICY__",
        f"New password ({pw_policy_text()}):",
    )
    html = html.replace(
        "__PWAGE__",
        "?" if age is None else f"{age} d old · {pw_days_left(row)} d left",
    )
    return Response(html, mimetype="text/html")


def index():
    return _render_page("modqueue")


@app.get("/users")
@login_required()
def users_page():
    return _render_page("users")


@app.get("/api/status")
@login_required()
def api_status():
    return jsonify(
        {
            "subreddit": current_sub(),
            "repo": wiki_sync.REPO,
            "branch": wiki_sync.BRANCH,
            "interval": INTERVAL,
            "uptime": int(time.time() - STARTED),
            "sync_running": SYNC_RUNNING,
            "last_sync": LAST_SYNC,
            "log": list(SYNC_LOG)[-120:],
            "actions": list(ACTION_LOG),
            "user": g.user["username"],
            "role": g.user["role"],
        }
    )


@app.get("/api/logs")
@login_required()
def api_logs():
    try:
        limit = min(int(request.args.get("limit", "200") or 200), 2000)
    except ValueError:
        limit = 200
    return jsonify({"ok": True, "items": list(ACTION_LOG)[:limit]})


@app.get("/api/logs/export.zip")
@login_required(admin=True)
def api_logs_export_zip():
    """Zip every log file (app log + daily rotations + audit log) for download."""
    try:
        days = int(request.args.get("days", "0") or 0)
    except ValueError:
        days = 0
    files = log_files()
    if days > 0:
        cutoff = time.time() - days * 86400
        files = [p for p in files if p.stat().st_mtime >= cutoff]
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    name = f"reddit-mod-logs-{stamp}.zip"
    tmp = tempfile.NamedTemporaryFile(prefix="logs-export-", suffix=".zip", dir=str(AUDIT_FILE.parent), delete=False)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for path in files:
                arc = "audit.log" if path == AUDIT_FILE else path.name
                zf.write(path, arc)
        tmp.close()
    except OSError:
        try:
            tmp.close()
            os.unlink(tmp.name)
        except OSError:
            pass
        return jsonify({"ok": False, "error": "could not build the log archive"}), 500
    log_action("console:export_logs", f"{len(files)} file(s)", True)
    size = os.path.getsize(tmp.name)
    zip_path = tmp.name

    def stream():
        # stream from disk and always delete the temp archive when the response ends
        try:
            with open(zip_path, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                os.unlink(zip_path)
            except OSError:
                pass

    return Response(
        stream(),
        mimetype="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Length": str(size),
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/logs/export")
@login_required()
def api_logs_export():
    fmt = (request.args.get("format") or "jsonl").lower()
    try:
        limit = min(int(request.args.get("limit", "1000") or 1000), 5000)
    except ValueError:
        limit = 1000
    items = list(ACTION_LOG)[:limit]
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    if fmt == "md":
        lines = [
            "# r/glinet mod console log",
            "",
            f"Exported {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} · {len(items)} entries",
            "",
            "| time | user | action | detail | ok |",
            "|---|---|---|---|---|",
        ]
        for e in reversed(items):
            detail = str(e.get("detail", "")).replace("|", "\\|").replace("\n", " ")[:300]
            lines.append(f"| {e.get('at', '')} | {e.get('user', '')} | {e.get('action', '')} | {detail} | {'yes' if e.get('ok') else 'no'} |")
        return Response(
            "\n".join(lines) + "\n",
            mimetype="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="reddit-mod-log-{stamp}.md"'},
        )
    body = "\n".join(json.dumps(e, ensure_ascii=False) for e in reversed(items)) + "\n"
    return Response(
        body,
        mimetype="application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="reddit-mod-log-{stamp}.jsonl"'},
    )


@app.post("/api/sync")
@login_required()
def api_sync():
    loop.wake()
    log_action("wiki:sync", "queued", True)
    return jsonify({"ok": True, "queued": True})


@app.get("/api/modqueue")
@login_required()
def api_modqueue():
    return jsonify(
        modqueue(
            category=request.args.get("category") or "needs_review",
            limit=request.args.get("limit") or 50,
            after=request.args.get("after"),
        )
    )


@app.get("/api/modqueue/ids")
@login_required()
def api_modqueue_ids():
    """Every item waiting in this queue category (pages through the listing, 100/page, max 20 pages)
    so 'select ALL waiting' can reach items beyond the current 50-item page."""
    category = (request.args.get("category") or "needs_review").strip().lower()
    spec = MODQUEUE_CATEGORIES.get(category)
    if not spec:
        return jsonify({"ok": False, "error": "unknown mod queue category"}), 400
    endpoint, label = spec
    ids: list[str] = []
    after = None
    pages = 0
    while pages < 20:
        url = f"/r/{current_sub()}/{endpoint}?limit=100&raw_json=1"
        if after:
            url += "&after=" + urllib.parse.quote(str(after), safe="")
        st, j = rget(url)
        if st != 200:
            if not ids:
                return jsonify({"ok": False, "status": st, "error": str(j)[:200]})
            break
        d = j.get("data") or {}
        for ch in d.get("children") or []:
            name = (ch.get("data") or {}).get("name")
            if name:
                ids.append(str(name))
        pages += 1
        after = d.get("after")
        if not after:
            break
    ids = list(dict.fromkeys(ids))
    return jsonify({"ok": True, "ids": ids, "count": len(ids), "pages": pages, "category": category, "label": label})


@app.get("/api/modlog")
@login_required()
def api_modlog():
    return jsonify(modlog())


@app.post("/api/moderate")
@login_required()
def api_moderate():
    body = request.get_json(silent=True) or {}
    thing_id = str(body.get("id", ""))
    action = str(body.get("action", ""))
    if not thing_id.startswith(("t1_", "t3_")):
        return jsonify({"ok": False, "error": "invalid id"}), 400
    if action not in MODERATE_ACTIONS:
        return jsonify({"ok": False, "error": f"unknown action {action!r}"}), 400
    return jsonify(moderate(thing_id, action, str(body.get("reason_id", "")), str(body.get("mod_note", ""))))


BULK_JOBS: dict = {}
BULK_JOBS_LOCK = threading.Lock()
BULK_JOB_TTL = 1800


def _bulk_trim() -> None:
    cutoff = time.time() - BULK_JOB_TTL
    for k in [k for k, v in BULK_JOBS.items() if v.get("finished_at") and v["finished_at"] < cutoff]:
        BULK_JOBS.pop(k, None)


def _bulk_start(kind: str, action: str, ids: list, user: str, sub: str | None = None) -> str:
    job_id = pysecrets.token_hex(6)
    with BULK_JOBS_LOCK:
        _bulk_trim()
        BULK_JOBS[job_id] = {
            "kind": kind, "action": action, "subreddit": sub, "total": len(ids), "done": 0,
            "succeeded": 0, "failed": 0, "errors": [], "started_at": time.time(),
            "finished": False, "finished_at": None,
        }
    return job_id


def _bulk_worker(job_id: str, ids: list, fn, audit_action: str, user: str) -> None:
    """Run the slow part (one Reddit call per item, ~0.5 s each) off the request thread,
    so a 50-item bulk action cannot outlive the browser/proxy timeout."""
    try:
        for item in ids:
            try:
                res = fn(item)
            except Exception as exc:  # noqa: BLE001 - a single bad item must not kill the job
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
                log_action(audit_action, f"{item} error={type(exc).__name__}", False, user=user)
            with BULK_JOBS_LOCK:
                job = BULK_JOBS.get(job_id)
                if job is None:
                    return
                job["done"] += 1
                if res.get("ok"):
                    job["succeeded"] += 1
                else:
                    job["failed"] += 1
                    if len(job["errors"]) < 25:
                        job["errors"].append({"id": item, "error": res.get("error") or f"HTTP {res.get('status')}"})
            time.sleep(0.15)
    finally:
        with BULK_JOBS_LOCK:
            job = BULK_JOBS.get(job_id)
            if job is not None:
                job["finished"] = True
                job["finished_at"] = time.time()
                log(f"[bulk] {job['kind']} {job['action']} job={job_id} done {job['succeeded']} ok / {job['failed']} failed of {job['total']}")


@app.post("/api/moderate/bulk")
@login_required()
def api_moderate_bulk():
    body = request.get_json(silent=True) or {}
    ids = body.get("ids") or []
    action = str(body.get("action", ""))
    if not isinstance(ids, list) or not ids or len(ids) > 1000:
        return jsonify({"ok": False, "error": "ids must be a list of 1..1000"}), 400
    if action not in MODERATE_ACTIONS:
        return jsonify({"ok": False, "error": f"unknown action {action!r}"}), 400
    ids = [str(i) for i in ids if str(i).startswith(("t1_", "t3_"))]
    if not ids:
        return jsonify({"ok": False, "error": "no valid ids"}), 400
    u = g.get("user") or {}
    user = u.get("username") or _audit_user()
    reason_id = str(body.get("reason_id", ""))
    mod_note = str(body.get("mod_note", ""))
    job_id = _bulk_start("moderate", action, ids, user)
    threading.Thread(
        target=_bulk_worker,
        args=(job_id, ids, lambda thing_id: moderate(thing_id, action, reason_id, mod_note, user=user), f"mod:{action}", user),
        daemon=True,
    ).start()
    log(f"[bulk] started moderate {action} job={job_id} n={len(ids)} by={user}")
    return jsonify({"ok": True, "job": job_id, "total": len(ids), "action": action, "kind": "moderate"})


@app.post("/api/modmail/bulk")
@login_required()
def api_modmail_bulk():
    body = request.get_json(silent=True) or {}
    ids = body.get("ids") or []
    action = str(body.get("action", ""))
    try:
        days = int(body.get("days") or 3)
    except (TypeError, ValueError):
        days = 3
    if not isinstance(ids, list) or not ids or len(ids) > 100:
        return jsonify({"ok": False, "error": "ids must be a list of 1..100"}), 400
    if action not in MODMAIL_ACTIONS:
        return jsonify({"ok": False, "error": f"unknown action {action!r}"}), 400
    if days not in (3, 7, 28):
        days = 3
    # conversation ids are short base36 tokens; reject anything that could alter the URL
    ids = [str(i) for i in ids if re.fullmatch(r"[A-Za-z0-9_]{1,24}", str(i))]
    if not ids:
        return jsonify({"ok": False, "error": "no valid conversation ids"}), 400
    u = g.get("user") or {}
    user = u.get("username") or _audit_user()
    sub = current_sub()
    job_id = _bulk_start("modmail", action, ids, user, sub)
    threading.Thread(
        target=_bulk_worker,
        args=(job_id, ids, lambda cid: modmail_action(cid, action, days, user=user, sub=sub), f"modmail:{action}", user),
        daemon=True,
    ).start()
    log(f"[bulk] started modmail {action} job={job_id} n={len(ids)} sub={sub} by={user}")
    return jsonify({"ok": True, "job": job_id, "total": len(ids), "action": action, "kind": "modmail"})


@app.get("/api/moderate/bulk/<job_id>")
@app.get("/api/modmail/bulk/<job_id>")
@login_required()
def api_bulk_status(job_id: str):
    with BULK_JOBS_LOCK:
        job = BULK_JOBS.get(job_id)
        if not job:
            return jsonify({"ok": False, "error": "unknown bulk job (expired?)"}), 404
        snap = {k: job[k] for k in ("kind", "action", "total", "done", "succeeded", "failed", "finished")}
        snap["errors"] = list(job["errors"])[:10]
    snap["ok"] = True
    snap["job"] = job_id
    snap["elapsed"] = round((job.get("finished_at") or time.time()) - job["started_at"], 1)
    return jsonify(snap)


@app.post("/api/useraction")
@login_required()
def api_useraction():
    body = request.get_json(silent=True) or {}
    action = str(body.get("action", ""))
    if action not in ("ban", "unban", "mute", "unmute", "approve_user", "unapprove_user"):
        return jsonify({"ok": False, "error": f"unknown action {action!r}"}), 400
    res = user_action(
        action,
        str(body.get("username", "")),
        reason=str(body.get("reason", "")),
        note=str(body.get("note", "")),
        duration=int(body.get("duration", 0) or 0),
        message=str(body.get("message", "")),
    )
    return jsonify(res)


def rules_raw() -> list:
    st, rules = rget(f"/r/{current_sub()}/about/rules?raw_json=1")
    if st != 200 or not isinstance(rules, dict):
        return []
    out = []
    for r in rules.get("rules") or []:
        if not isinstance(r, dict):
            continue
        out.append(
            {
                "short_name": r.get("short_name") or "",
                "description": r.get("description") or "",
                "kind": r.get("kind") or "all",
                "violation_reason": r.get("violation_reason") or "",
                "priority": r.get("priority"),
            }
        )
    out.sort(key=lambda x: x.get("priority") if x.get("priority") is not None else 999)
    return out


@app.get("/api/rules")
@login_required()
def api_rules():
    return jsonify({"ok": True, "items": rules_raw()})


@app.post("/api/rules/add")
@login_required()
def api_rules_add():
    body = request.get_json(silent=True) or {}
    short = str(body.get("short_name", "")).strip()
    desc = str(body.get("description", ""))
    kind = str(body.get("kind", "all") or "all")
    viol = str(body.get("violation_reason", "")).strip() or short
    if not short:
        return jsonify({"ok": False, "error": "short_name required"}), 400
    if kind not in ("link", "comment", "all"):
        return jsonify({"ok": False, "error": "kind must be link, comment or all"}), 400
    st, res = rpost(
        "/api/add_subreddit_rule",
        {"r": current_sub(), "short_name": short, "description": desc, "kind": kind, "violation_reason": viol, "api_type": "json"},
    )
    errors = post_errors(res)
    ok = st == 200 and not errors
    log_action("rules:add", f"{short} [{kind}]", ok)
    return jsonify({"ok": ok, "status": st, "errors": errors, "error": None if ok else (str(res)[:200])})


@app.post("/api/rules/update")
@login_required()
def api_rules_update():
    body = request.get_json(silent=True) or {}
    old = str(body.get("old_short_name", "")).strip()
    if not old:
        return jsonify({"ok": False, "error": "old_short_name required"}), 400
    cur = next((r for r in rules_raw() if r["short_name"] == old), {})
    short = str(body.get("short_name", cur.get("short_name") or old)).strip() or old
    desc = str(body.get("description", cur.get("description") or ""))
    kind = str(body.get("kind", cur.get("kind") or "all") or "all")
    viol = str(body.get("violation_reason", cur.get("violation_reason") or short))
    if kind not in ("link", "comment", "all"):
        return jsonify({"ok": False, "error": "kind must be link, comment or all"}), 400
    st, res = rpost(
        "/api/update_subreddit_rule",
        {"r": current_sub(), "old_short_name": old, "short_name": short, "description": desc, "kind": kind,
         "violation_reason": viol, "api_type": "json"},
    )
    errors = post_errors(res)
    ok = st == 200 and not errors
    log_action("rules:update", f"{old} -> {short}", ok)
    return jsonify({"ok": ok, "status": st, "errors": errors, "error": None if ok else (str(res)[:200])})


@app.post("/api/rules/remove")
@login_required()
def api_rules_remove():
    body = request.get_json(silent=True) or {}
    short = str(body.get("short_name", "")).strip()
    if not short:
        return jsonify({"ok": False, "error": "short_name required"}), 400
    st, res = rpost("/api/remove_subreddit_rule", {"r": current_sub(), "short_name": short, "api_type": "json"})
    errors = post_errors(res)
    ok = st == 200 and not errors
    log_action("rules:remove", short, ok)
    return jsonify({"ok": ok, "status": st, "errors": errors, "error": None if ok else (str(res)[:200])})


@app.get("/api/removalreasons")
@login_required()
def api_removalreasons():
    return jsonify(removal_reasons())


@app.get("/api/flairs")
@login_required()
def api_flairs():
    return jsonify(link_flairs())


@app.post("/api/flairs")
@login_required()
def api_flairs_set():
    body = request.get_json(silent=True) or {}
    tid = str(body.get("flair_template_id", ""))
    link = str(body.get("link", ""))
    if not tid or not link:
        return jsonify({"ok": False, "error": "link and flair_template_id required"}), 400
    return jsonify(set_flair(link, tid, str(body.get("text", ""))))


@app.post("/api/moderatorinvite")
@login_required()
def api_mod_invite():
    body = request.get_json(silent=True) or {}
    perms = body.get("permissions")
    if perms is not None and not isinstance(perms, list):
        return jsonify({"ok": False, "error": "permissions must be a list"}), 400
    return jsonify(moderator_invite(str(body.get("username", "")), perms))


@app.post("/api/moderatorremove")
@login_required()
def api_mod_remove():
    body = request.get_json(silent=True) or {}
    return jsonify(moderator_remove(str(body.get("username", ""))))


@app.get("/api/modmail")
@login_required()
def api_modmail():
    return jsonify(modmail_list())


@app.get("/api/user/<name>")
@login_required()
def api_user(name):
    uname = name.strip().lstrip("u/")
    if not uname or "/" in uname or len(uname) > 64:
        return jsonify({"ok": False, "error": "invalid username"}), 400
    q = urllib.parse.quote(uname)
    st, about = rget(f"/user/{q}/about?raw_json=1")
    if st != 200:
        return jsonify({"ok": False, "status": st, "error": f"profile lookup failed (HTTP {st})"})
    ad = (about.get("data") or {}) if isinstance(about, dict) else {}
    prof = ad.get("subreddit") or {}
    user = {
        "name": ad.get("name") or uname,
        "created_utc": ad.get("created_utc"),
        "link_karma": ad.get("link_karma"),
        "comment_karma": ad.get("comment_karma"),
        "total_karma": ad.get("total_karma"),
        "is_mod": bool(ad.get("is_mod")),
        "is_employee": bool(ad.get("is_employee")),
        "hide_from_robots": bool(ad.get("hide_from_robots")),
        "profile_title": (prof.get("title") or "") if isinstance(prof, dict) else "",
        "profile_description": (prof.get("public_description") or "") if isinstance(prof, dict) else "",
    }
    posts = []
    stp, pj = rget(f"/user/{q}/submitted?limit=5&sort=new&raw_json=1")
    if stp == 200 and isinstance(pj, dict):
        for ch in (pj.get("data") or {}).get("children") or []:
            d = ch.get("data") or {}
            posts.append({
                "title": d.get("title") or "",
                "subreddit": d.get("subreddit") or "",
                "permalink": "https://www.reddit.com" + (d.get("permalink") or ""),
                "created_utc": d.get("created_utc"),
                "score": d.get("score"),
                "num_comments": d.get("num_comments"),
            })
    comments = []
    stc, cj = rget(f"/user/{q}/comments?limit=5&sort=new&raw_json=1")
    if stc == 200 and isinstance(cj, dict):
        for ch in (cj.get("data") or {}).get("children") or []:
            d = ch.get("data") or {}
            comments.append({
                "body": (d.get("body") or "")[:220],
                "subreddit": d.get("subreddit") or "",
                "permalink": "https://www.reddit.com" + (d.get("permalink") or ""),
                "created_utc": d.get("created_utc"),
                "score": d.get("score"),
            })
    perms = sub_mod_perms(uname)
    return jsonify({"ok": True, "user": user, "posts": posts, "comments": comments, "mod_perms": perms or []})


@app.get("/api/modmail/<cid>")
@login_required()
def api_modmail_thread(cid):
    return jsonify(modmail_thread(cid))


@app.post("/api/modmail/<cid>/reply")
@login_required()
def api_modmail_reply(cid):
    body = request.get_json(silent=True) or {}
    return jsonify(
        modmail_reply(cid, str(body.get("body", "")), bool(body.get("internal")), bool(body.get("author_hidden")))
    )


@app.post("/api/modmail/<cid>/action")
@login_required()
def api_modmail_action(cid):
    body = request.get_json(silent=True) or {}
    try:
        days = int(body.get("days", 3) or 3)
    except (TypeError, ValueError):
        days = 3
    return jsonify(modmail_action(cid, str(body.get("action", "")), days))


@app.get("/api/subinfo")
@login_required()
def api_subinfo():
    return jsonify(sub_info())


# --------------------------------------------------------------------------- reddit-name / mod-perm mapping
def sub_mod_perms(reddit_name: str):
    """Return the moderator permission list for u/<reddit_name> on r/<SUBREDDIT>, or None if not a mod."""
    name = reddit_name.strip().lstrip("u/").lower()
    st, mods = rget(f"/r/{current_sub()}/about/moderators?raw_json=1")
    if st != 200:
        return None
    for m in (mods.get("data") or {}).get("children") or []:
        if (m.get("name") or "").lower() == name:
            return m.get("mod_permissions") or []
    return None


def role_from_perms(perms) -> str:
    pset = {p.lower() for p in (perms or []) if isinstance(p, str)}
    return "admin" if ("all" in pset or "config" in pset) else "mod"


@app.get("/api/item/<fullname>")
@login_required()
def api_item(fullname: str):
    """Fetch one post/comment for the console's right-side preview pane.

    Validates the fullname shape, asks Reddit for /api/info and returns a small
    normalised projection (never credential material)."""
    if not re.fullmatch(r"(t1|t3)_[A-Za-z0-9]+", fullname):
        return jsonify({"ok": False, "error": "invalid item id"}), 400
    st, j = rget(f"/api/info?id={urllib.parse.quote(fullname)}&raw_json=1")
    if st != 200:
        return jsonify({"ok": False, "status": st, "error": str(j)[:200]}), 502
    children = ((j.get("data") or {}).get("children") or []) if isinstance(j, dict) else []
    if not children:
        return jsonify({"ok": False, "error": "item not found"}), 404
    d = children[0].get("data", {})
    item = {
        "kind": children[0].get("kind") or ("t1" if fullname.startswith("t1") else "t3"),
        "id": d.get("name") or fullname,
        "title": d.get("title") or "",
        "body": (d.get("selftext") if d.get("selftext") is not None else d.get("body")) or "",
        "url": (d.get("url") or "") if d.get("is_self") is False else "",
        "author": d.get("author"),
        "created_utc": d.get("created_utc"),
        "edited_utc": (int(d["edited"]) if isinstance(d.get("edited"), (int, float)) and not isinstance(d.get("edited"), bool) and d.get("edited") else None),
        "score": d.get("score"),
        "num_comments": d.get("num_comments"),
        "num_reports": d.get("num_reports"),
        "permalink": "https://www.reddit.com" + (d.get("permalink") or ""),
        "locked": bool(d.get("locked")),
        "removed_by_category": d.get("removed_by_category"),
        "subreddit": d.get("subreddit"),
        "link_title": d.get("link_title") or "",
    }
    return jsonify({"ok": True, "item": item})


# --------------------------------------------------------------------------- routes: own password
ACCOUNT_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>r/glinet mod console · password</title><link rel="icon" href="/favicon.ico" sizes="any"><link rel="icon" type="image/png" href="/favicon.png"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
:root{color-scheme:dark}
body{margin:0;font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#12121a;color:#e6e6ef}
header{display:flex;align-items:center;gap:12px;padding:14px 20px;background:#1a1a26;border-bottom:1px solid #2b2b3d;flex-wrap:wrap}
header img.logo{width:32px;height:32px;border-radius:8px;display:block}
h1{font-size:18px;margin:0}header .sub{font-size:12px;opacity:.6;margin-left:auto}
.wrap{display:flex;justify-content:center;padding:24px}
.card{background:#1a1a26;border:1px solid #2b2b3d;border-radius:10px;padding:22px 24px;width:420px;max-width:100%}
h2{font-size:15px;margin:0 0 6px}
.meta{font-size:12px;opacity:.7;margin-bottom:4px}
label{display:block;font-size:12px;opacity:.75;margin:12px 0 4px}
input{width:100%;background:#0e0e15;color:#e6e6ef;border:1px solid #34344c;border-radius:6px;padding:8px 10px;font:inherit}
button{width:100%;margin-top:16px;padding:9px;border:none;border-radius:6px;background:#4b3fa8;color:#fff;cursor:pointer;font:inherit}
button:hover{background:#5a4bc4}
.msg{font-size:12px;margin-top:10px;min-height:16px}
.msg.err{color:#ff8a9b}.msg.ok{color:#7fe0a8}
.forced{border:1px solid #a1782f;background:#6b4d1f;border-radius:6px;padding:8px 10px;font-size:12px;margin-bottom:10px}
.back{font-size:12px}
@media (max-width:760px){.card{padding:14px}.wrap{padding:12px}}
</style></head><body>
<header><img class="logo" src="/logo.png" alt="" width="32" height="32"><h1>r/glinet mod console</h1><span class="sub">{{ user }}</span></header>
<div class="wrap"><form class="card" method="post" action="/account">
<h2>Change your password</h2>
<div class="meta">Signed in as <b>{{ user }}</b> ({{ role }}).</div>
{% if forced %}<div class="forced">{% if must_change %}An administrator requires you to set a new password before you can continue.{% else %}Your password is {{ age }} days old — it must be changed every {{ maxage }} days. Set a new one to keep using the console.{% endif %}</div>{% else %}<div class="meta">Last changed {{ age }} day(s) ago · {{ left }} day(s) until the next forced change.</div>{% endif %}
<label for="cur">Current password</label><input id="cur" name="current" type="password" autocomplete="current-password" required>
<label for="new">New password</label><input id="new" name="new" type="password" autocomplete="new-password" required>
<label for="cfm">Repeat new password</label><input id="cfm" name="confirm" type="password" autocomplete="new-password" required>
<button type="submit">Change password</button>
<div class="msg {% if err %}err{% endif %}">{{ message }}</div>
<div class="meta">Policy: {{ policy }}</div>
<a class="back" href="/">← back to the console</a>
</form></div></body></html>"""


@app.route("/account", methods=["GET", "POST"])
@login_required(allow_password_page=True)
def account_page():
    row = user_row(uid=g.user["id"], with_secret=True) or g.user
    forced = request.args.get("forced") is not None or bool(request.args.get("forced") == "")
    must_change = bool(row.get("must_change_pw"))
    age = pw_age_days(row)
    message = ""
    err = False
    if request.method == "POST":
        existing = request.form.get("current") or ""
        replacement = request.form.get("new") or ""
        confirm = request.form.get("confirm") or ""
        if not check_password_hash(row["password_hash"], existing):
            message, err = "current credential is wrong", True
        elif replacement != confirm:
            message, err = "the two new passwords do not match", True
        else:
            ok, why = set_user_password(g.user["id"], replacement)
            if ok:
                log_action("console:credential-rotation", g.user["username"], True)
                session.clear()
                session["uid"] = g.user["id"]
                session["last_seen"] = int(time.time())
                session.permanent = True
                return render_template_string(
                    ACCOUNT_HTML,
                    user=g.user["username"],
                    role=g.user["role"],
                    forced=False,
                    must_change=False,
                    age=0,
                    left=PW_MAX_AGE_DAYS,
                    maxage=PW_MAX_AGE_DAYS,
                    policy=pw_policy_text(),
                    message="password changed — sign in again with it",
                    err=False,
                )
            message, err = why, True
    return render_template_string(
        ACCOUNT_HTML,
        user=g.user["username"],
        role=g.user["role"],
        forced=forced,
        must_change=must_change,
        age=age if age is not None else "?",
        left=pw_days_left(row),
        maxage=PW_MAX_AGE_DAYS,
        policy=pw_policy_text(),
        message=message,
        err=err,
    )


@app.post("/api/me/password")
@login_required()
def api_change_password():
    body = request.get_json(silent=True) or {}
    existing = str(body.get("current", ""))
    replacement = str(body.get("new", ""))
    row = user_row(uid=g.user["id"]) or g.user
    if not check_password_hash(row["password_hash"], existing):
        return jsonify({"ok": False, "error": "current credential is wrong"}), 400
    ok, why = set_user_password(g.user["id"], replacement)
    if not ok:
        log_action("console:credential-rotation", g.user["username"], False)
        return jsonify({"ok": False, "error": why}), 400
    log_action("console:credential-rotation", g.user["username"], True)
    return jsonify({"ok": True, "days_left": PW_MAX_AGE_DAYS})


# --------------------------------------------------------------------------- routes: console users (admin)
@app.get("/api/subs")
@login_required()
def api_subs():
    u = g.user
    cur = current_sub()
    return jsonify({
        "ok": True,
        "current": cur,
        "admin": u["role"] == "admin",
        "items": [{"name": x, "current": x == cur} for x in user_sub_list(u["id"], u["role"])],
    })


@app.post("/api/sub")
@login_required()
def api_sub_select():
    """Switch the subreddit this session moderates."""
    body = request.get_json(silent=True) or {}
    want = str(body.get("sub", "")).strip().lstrip("/").removeprefix("r/")
    allowed = user_sub_list(g.user["id"], g.user["role"])
    match = next((x for x in allowed if x.lower() == want.lower()), None)
    if not match:
        return jsonify({"ok": False, "error": "not allowed to moderate that subreddit"}), 403
    session["sub"] = match
    log_action("console:switch_sub", match, True)
    return jsonify({"ok": True, "current": match})


@app.get("/api/subs/all")
@login_required(admin=True)
def api_subs_all():
    conn = db()
    rows = conn.execute("SELECT name, created_at FROM subreddits ORDER BY name COLLATE NOCASE").fetchall()
    counts = {r["subreddit"].lower(): r["n"] for r in conn.execute("SELECT subreddit, COUNT(*) AS n FROM user_subs GROUP BY subreddit").fetchall()}
    conn.close()
    cur = current_sub()
    return jsonify({
        "ok": True,
        "current": cur,
        "items": [
            {"name": r["name"], "created_at": r["created_at"], "users": counts.get(r["name"].lower(), 0), "default": r["name"].lower() == SUBREDDIT.lower()}
            for r in rows
        ],
    })


SUB_NAME_RE = re.compile(r"^[A-Za-z0-9_]{2,21}$")


@app.post("/api/subs/add")
@login_required(admin=True)
def api_subs_add():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "")).strip().lstrip("/")
    if name.lower().startswith("r/"):
        name = name[2:]
    if not SUB_NAME_RE.match(name):
        return jsonify({"ok": False, "error": "subreddit name must be 2-21 characters of letters, digits or _"}), 400
    # the console can only moderate a subreddit its Reddit account is a moderator of
    me = reddit_me()
    if not me:
        return jsonify({"ok": False, "error": "could not determine the console's Reddit account (/api/v1/me failed)"}), 502
    try:
        st, mods = rget(f"/r/{name}/about/moderators?raw_json=1")
    except Exception:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"could not read r/{name}'s moderator list right now — try again"}), 502
    if st != 200:
        return jsonify({"ok": False, "error": f"could not read r/{name} (HTTP {st}) — check the subreddit name"}), 400
    mod_names = {(m.get("name") or "").lower() for m in ((mods.get("data") or {}).get("children") or [])}
    if me.lower() not in mod_names:
        return jsonify({"ok": False, "error": f"u/{me} is not a moderator of r/{name} — add it to that subreddit's mod list, then attach it here"}), 400
    conn = db()
    try:
        conn.execute("INSERT INTO subreddits (name, created_at) VALUES (?,?)", (name, _now_iso()))
        conn.commit()
    except sqlite3.IntegrityError:
        return jsonify({"ok": False, "error": "that subreddit is already in the app"}), 409
    finally:
        conn.close()
    log_action("console:add_sub", name, True)
    return jsonify({"ok": True, "name": name})


@app.delete("/api/subs/<name>")
@login_required(admin=True)
def api_subs_delete(name):
    if name.lower() == SUBREDDIT.lower():
        return jsonify({"ok": False, "error": "cannot remove the default subreddit"}), 400
    conn = db()
    r = conn.execute("DELETE FROM subreddits WHERE name=?", (name,))
    conn.execute("DELETE FROM user_subs WHERE lower(subreddit)=lower(?)", (name,))
    conn.commit()
    conn.close()
    if not r.rowcount:
        return jsonify({"ok": False, "error": "not found"}), 404
    log_action("console:remove_sub", name, True)
    return jsonify({"ok": True})


@app.get("/api/users")
@login_required(admin=True)
def api_users():
    conn = db()
    rows = conn.execute(
        "SELECT id,username,role,active,created_at,last_login,reddit_name,pw_set_at,must_change_pw FROM users ORDER BY id"
    ).fetchall()
    assigned: dict = {}
    for r in conn.execute("SELECT user_id, subreddit FROM user_subs").fetchall():
        assigned.setdefault(r["user_id"], []).append(r["subreddit"])
    conn.close()
    items = []
    for r in rows:
        d = dict(r)
        d["pw_age_days"] = pw_age_days(d)
        d["pw_expired"] = pw_expired(d)
        d["subs"] = sorted(assigned.get(d["id"], []), key=str.lower)
        items.append(d)
    return jsonify({
        "ok": True,
        "policy": pw_policy_text(),
        "max_age_days": PW_MAX_AGE_DAYS,
        "current_sub": current_sub(),
        "all_subs": all_subs(),
        "items": items,
    })


@app.post("/api/users")
@login_required(admin=True)
def api_users_add():
    body = request.get_json(silent=True) or {}
    username = str(body.get("username", "")).strip()
    credential = str(body.get("password", ""))
    role = str(body.get("role", "mod"))
    reddit_name = str(body.get("reddit_name", "")).strip().lstrip("u/")
    must_change = 1 if body.get("must_change") else 0
    subs_to_give = pick_known_subs(body.get("subs"))
    if not subs_to_give:
        cur = current_sub()
        subs_to_give = [cur] if cur else []
    problems = pw_problems(credential)
    if not username or len(username) < 2 or problems:
        why = ("username (>=2) and " if not username or len(username) < 2 else "") + (
            "credential needs " + ", ".join(problems) if problems else ""
        )
        return jsonify({"ok": False, "error": why.strip() or "username and password required"}), 400
    if role not in ("admin", "mod"):
        return jsonify({"ok": False, "error": "role must be admin or mod"}), 400
    perms = None
    if reddit_name:
        # the reddit name only verifies the person moderates this subreddit — the role
        # selected in the form is the role the console account gets
        perms = sub_mod_perms(reddit_name)
        if perms is None:
            return jsonify({"ok": False, "error": f"u/{reddit_name} is not a moderator of r/{current_sub()}"}), 400
    conn = db()
    try:
        cur = conn.execute(
            "INSERT INTO users (username,password_hash,role,active,created_at,reddit_name,pw_set_at,must_change_pw) VALUES (?,?,?,?,?,?,?,?)",
            (username, generate_password_hash(credential), role, 1, _now_iso(), reddit_name or None, _now_iso(), must_change),
        )
        new_id = cur.lastrowid
        for sub_name in subs_to_give:
            conn.execute("INSERT OR IGNORE INTO user_subs (user_id, subreddit) VALUES (?,?)", (new_id, sub_name))
        conn.commit()
    except sqlite3.IntegrityError:
        return jsonify({"ok": False, "error": "username exists"}), 409
    finally:
        conn.close()
    log_action("console:add_user", f"{username}:{role}" + (f" reddit=u/{reddit_name} perms={','.join(perms or [])}" if reddit_name else ""), True)
    return jsonify({"ok": True, "role": role, "reddit_name": reddit_name, "perms": perms or [], "subs": subs_to_give})


@app.post("/api/users/sync")
@login_required(admin=True)
def api_users_sync():
    """Re-read r/<sub>/about/moderators and mirror each linked console user's role from it."""
    st, mods = rget(f"/r/{current_sub()}/about/moderators?raw_json=1")
    if st != 200:
        return jsonify({"ok": False, "error": f"could not read moderators (HTTP {st})"}), 502
    perms_map = {
        (m.get("name") or "").lower(): (m.get("mod_permissions") or [])
        for m in ((mods.get("data") or {}).get("children") or [])
    }
    conn = db()
    this_sub = current_sub()
    assigned = {r["user_id"] for r in conn.execute("SELECT user_id FROM user_subs WHERE subreddit=?", (this_sub,)).fetchall()}
    rows = conn.execute("SELECT id,username,reddit_name,role FROM users WHERE reddit_name IS NOT NULL AND reddit_name<>''").fetchall()
    changed, disabled, unchanged = [], [], 0
    for r in rows:
        if r["role"] == "admin" or r["id"] not in assigned:
            continue
        key = (r["reddit_name"] or "").lower()
        if key not in perms_map:
            conn.execute("UPDATE users SET active=0 WHERE id=?", (r["id"],))
            disabled.append(r["username"])
            continue
        newrole = role_from_perms(perms_map[key])
        if newrole != r["role"]:
            conn.execute("UPDATE users SET role=? WHERE id=?", (newrole, r["id"]))
            changed.append({"user": r["username"], "from": r["role"], "to": newrole})
        else:
            unchanged += 1
    conn.commit()
    conn.close()
    log_action("console:sync_perms", f"changed={len(changed)} disabled={len(disabled)}", True)
    return jsonify({"ok": True, "changed": changed, "disabled": disabled, "unchanged": unchanged})


@app.post("/api/users/<int:uid>/password")
@login_required(admin=True)
def api_users_pw(uid):
    body = request.get_json(silent=True) or {}
    credential = str(body.get("password", ""))
    ok, why = set_user_password(uid, credential)
    if not ok:
        code = 404 if why == "user not found" else 400
        return jsonify({"ok": False, "error": why}), code
    if body.get("must_change"):
        conn = db()
        conn.execute("UPDATE users SET must_change_pw=1 WHERE id=?", (uid,))
        conn.commit()
        conn.close()
    log_action("console:set_password", str(uid), True)
    return jsonify({"ok": True, "policy": pw_policy_text(), "must_change_pw": bool(body.get("must_change"))})


@app.post("/api/users/<int:uid>/require-pw-change")
@login_required(admin=True)
def api_users_require_pw_change(uid):
    """Flag (or clear) 'must change password at next login' for a console user."""
    body = request.get_json(silent=True) or {}
    value = 1 if body.get("value", True) else 0
    conn = db()
    r = conn.execute("UPDATE users SET must_change_pw=? WHERE id=?", (value, uid))
    conn.commit()
    conn.close()
    if not r.rowcount:
        return jsonify({"ok": False, "error": "not found"}), 404
    log_action("console:require_pw_change", f"{uid}:{value}", True)
    return jsonify({"ok": True, "must_change_pw": bool(value)})


@app.post("/api/users/<int:uid>/subs")
@login_required(admin=True)
def api_users_subs(uid):
    """Replace the subreddits a console user may moderate (admins always see every sub)."""
    body = request.get_json(silent=True) or {}
    want = body.get("subs")
    if not isinstance(want, list):
        return jsonify({"ok": False, "error": "subs must be a list"}), 400
    chosen = pick_known_subs(want)
    conn = db()
    if not conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
        conn.close()
        return jsonify({"ok": False, "error": "not found"}), 404
    conn.execute("DELETE FROM user_subs WHERE user_id=?", (uid,))
    for sub_name in chosen:
        conn.execute("INSERT OR IGNORE INTO user_subs (user_id, subreddit) VALUES (?,?)", (uid, sub_name))
    conn.commit()
    conn.close()
    log_action("console:set_subs", f"{uid}:{','.join(chosen)}", True)
    return jsonify({"ok": True, "subs": chosen})


@app.post("/api/users/<int:uid>/role")
@login_required(admin=True)
def api_users_role(uid):
    body = request.get_json(silent=True) or {}
    role = str(body.get("role", ""))
    if role not in ("admin", "mod"):
        return jsonify({"ok": False, "error": "role must be admin or mod"}), 400
    if uid == g.user["id"] and role != "admin":
        return jsonify({"ok": False, "error": "cannot demote yourself"}), 400
    conn = db()
    r = conn.execute("UPDATE users SET role=? WHERE id=?", (role, uid))
    conn.commit()
    conn.close()
    if not r.rowcount:
        return jsonify({"ok": False, "error": "not found"}), 404
    log_action("console:set_role", f"{uid}:{role}", True)
    return jsonify({"ok": True})


@app.post("/api/users/<int:uid>/active")
@login_required(admin=True)
def api_users_active(uid):
    body = request.get_json(silent=True) or {}
    active = 1 if body.get("active") else 0
    if uid == g.user["id"] and not active:
        return jsonify({"ok": False, "error": "cannot disable yourself"}), 400
    conn = db()
    r = conn.execute("UPDATE users SET active=? WHERE id=?", (active, uid))
    conn.commit()
    conn.close()
    if not r.rowcount:
        return jsonify({"ok": False, "error": "not found"}), 404
    log_action("console:set_active", f"{uid}:{active}", True)
    return jsonify({"ok": True})


@app.delete("/api/users/<int:uid>")
@login_required(admin=True)
def api_users_delete(uid):
    if uid == g.user["id"]:
        return jsonify({"ok": False, "error": "cannot delete yourself"}), 400
    conn = db()
    r = conn.execute("DELETE FROM users WHERE id=?", (uid,))
    conn.commit()
    conn.close()
    if not r.rowcount:
        return jsonify({"ok": False, "error": "not found"}), 404
    log_action("console:delete_user", str(uid), True)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- html
HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>r/glinet mod console</title><link rel="icon" href="/favicon.ico" sizes="any"><link rel="icon" type="image/png" href="/favicon.png"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
:root{color-scheme:dark}
*,*::before,*::after{box-sizing:border-box}
body{margin:0;font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#12121a;color:#e6e6ef}
header{display:flex;align-items:center;gap:12px;padding:14px 20px;background:#1a1a26;border-bottom:1px solid #2b2b3d;flex-wrap:wrap}
header img.logo{width:32px;height:32px;border-radius:8px;display:block}
h1{font-size:18px;margin:0}
#who{opacity:.65;font-size:12px;margin-left:auto}
nav{display:flex;gap:8px;padding:12px 20px;flex-wrap:wrap}
nav button{background:#232336;color:#dcdcf0;border:1px solid #34344c;border-radius:6px;padding:6px 12px;cursor:pointer}
nav button.on{background:#4b3fa8;border-color:#6a5cd0}
main{padding:0 20px 40px}
section{display:none}section.on{display:block}
.card{background:#1a1a26;border:1px solid #2b2b3d;border-radius:8px;padding:12px 14px;margin-bottom:10px}
.card h3{margin:0 0 4px;font-size:14px}
.meta{font-size:12px;opacity:.65;margin-bottom:6px}
.body{white-space:pre-wrap;font-size:13px;margin:4px 0 8px}
.btns{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.btns button,b.mini{border:1px solid #34344c;background:#232336;color:#e6e6ef;border-radius:5px;padding:4px 10px;cursor:pointer;font-size:12px}
.btns button:hover{border-color:#6a5cd0}
.btns .ok{background:#1f5c3a;border-color:#2f8a58}
.btns .bad{background:#6b2230;border-color:#a13a4a}
.btns .warn{background:#6b4d1f;border-color:#a1782f}
a{color:#9b8cff}
a.mini{border:1px solid #34344c;background:#232336;border-radius:5px;padding:3px 9px;font-size:12px;text-decoration:none;display:inline-block;max-width:100%}
pre{background:#0e0e15;border:1px solid #2b2b3d;border-radius:6px;padding:10px;max-height:420px;overflow:auto;font-size:12px;white-space:pre-wrap}
table{border-collapse:collapse;width:100%;font-size:12px}
td,th{border-bottom:1px solid #2b2b3d;padding:5px 8px;text-align:left;vertical-align:top}
.tag{display:inline-block;background:#2b2b3d;border-radius:4px;padding:1px 6px;margin-right:4px;font-size:11px}
.r{background:#6b2230}
.row{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
button.primary{background:#4b3fa8;border:none;color:#fff;border-radius:6px;padding:7px 14px;cursor:pointer}
#mq-cats{gap:6px}
#item-pane{position:fixed;top:0;right:0;height:100vh;width:min(430px,100vw);background:#1a1a26;border-left:1px solid #2b2b3d;box-shadow:-8px 0 24px rgba(0,0,0,.45);z-index:60;display:none;overflow-y:auto;padding:14px 16px 40px}
#item-pane.on{display:block}
#item-pane .card{margin-bottom:10px}
#item-close{float:right;background:#232336;color:#dcdcf0;border:1px solid #34344c;border-radius:6px;padding:4px 10px;cursor:pointer}
@media (max-width:760px){#item-pane{width:100vw;border-left:none}}
#mm-body{display:flex;gap:12px;align-items:flex-start}
#mm-list{flex:0 0 340px;width:340px;max-width:340px;min-width:0;max-height:calc(100vh - 160px);overflow-y:auto}
#mm-right{flex:1 1 auto;min-width:0}
.mm-item{cursor:pointer}
.mm-item.on{border-color:#6a5cd0;background:#232342}
.mq-item{display:flex;gap:14px;align-items:flex-start}
.mq-main{flex:1 1 auto;min-width:0}
.mq-side{flex:0 0 240px;width:240px;max-width:240px;min-width:0;display:flex;flex-direction:column;gap:6px}
.mq-side select{width:100%;min-width:0;max-width:100%}
.mq-side .btns{flex-direction:column;align-items:stretch}
.mq-side .btns button,.mq-side .btns select{width:100%}
.mq-side .formrow{flex-direction:column;align-items:stretch;gap:6px}
.mq-cat{background:#232336;color:#dcdcf0;border:1px solid #34344c;border-radius:6px;padding:6px 12px;cursor:pointer;font-size:12px}
.mq-cat:hover{border-color:#6a5cd0}
.mq-cat.on{background:#4b3fa8;border-color:#6a5cd0;color:#fff}
input,select,textarea{background:#0e0e15;color:#e6e6ef;border:1px solid #34344c;border-radius:6px;padding:6px 8px;font:inherit}
textarea{width:100%;box-sizing:border-box;min-height:70px}
.msg{font-size:12px;margin-top:6px;min-height:14px}
.msg.ok{color:#7fe0a8}.msg.err{color:#ff8a9b}
.formrow{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:8px 0}
.chk{display:flex;align-items:center;gap:6px;font-size:12px;opacity:.85;white-space:nowrap}
.chk input{width:auto;min-width:0;flex:0 0 auto}
.meta,.body,pre,td,th{overflow-wrap:anywhere;word-break:break-word}
.row>div{min-width:0}
@media (max-width: 760px){
  body{font-size:14px}
  header{padding:10px 12px;gap:8px}
  header h1{font-size:16px}
  #who{font-size:11px;flex-basis:100%;margin-left:0}
  nav{padding:8px 12px;gap:6px}
  nav button{padding:6px 10px;font-size:12px;flex:1 1 auto}
  main{padding:0 12px 30px}
  .card{padding:10px}
  .row{gap:6px}
  .formrow{gap:6px}
  .formrow input,.formrow select,.formrow textarea{flex:1 1 100% !important;min-width:0 !important;width:100%}
  .formrow label{flex:1 1 100%;display:flex;align-items:center;gap:6px}
  .formrow button{flex:1 1 auto}
  table{display:block;overflow-x:auto;-webkit-overflow-scrolling:touch}
  #mm-body{flex-direction:column}
  #mm-list{width:100%;flex:1 1 auto;max-width:none;max-height:none}
  #mm-right{width:100%}
  #user-panel{width:100% !important;min-width:0 !important}
  pre{font-size:11px}
  .btns button,button.mini,a.mini{font-size:12px}
  .btns select{max-width:100%}
  .mq-item{flex-direction:column}
  .mq-side{flex:1 1 auto;width:100%;max-width:none}
  .mq-side .btns{flex-direction:row;flex-wrap:wrap}
  .mq-side .btns button,.mq-side .btns select{width:auto;flex:1 1 auto}
}
#bulk-banner{position:fixed;top:0;left:0;right:0;z-index:99999;display:none;background:#181826;border-bottom:1px solid #4b3fa8;box-shadow:0 6px 20px rgba(0,0,0,.5);padding:8px 14px 6px}
#bulk-banner.on{display:block}
#bulk-banner .brow{display:flex;align-items:center;gap:10px;max-width:1400px;margin:0 auto;font-size:13px}
#bulk-banner .bspin{width:14px;height:14px;flex:0 0 auto;border:2px solid #6a5cd0;border-top-color:transparent;border-radius:50%;animation:bspin .8s linear infinite}
#bulk-banner.done .bspin{animation:none;border-color:#2f9e44}
@keyframes bspin{to{transform:rotate(360deg)}}
#bulk-banner .btext{flex:1 1 auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#bulk-track{height:4px;border-radius:2px;background:#0e0e15;overflow:hidden;max-width:1400px;margin:6px auto 0}
#bulk-fill{height:100%;width:0;background:linear-gradient(90deg,#4b3fa8,#6a5cd0);transition:width .25s linear}
#bulk-banner.done #bulk-fill{background:#2f9e44}
</style></head>
<body>
<div id="bulk-banner" role="status" aria-live="polite"><div class="brow"><span class="bspin"></span><span class="btext" id="bulk-banner-text"></span><button class="mini" id="bulk-banner-hide">✕</button></div><div id="bulk-track"><div id="bulk-fill"></div></div></div>
<div id="item-pane" aria-live="polite"></div>
<header><img class="logo" src="/logo.png" alt="" width="32" height="32"><h1>mod console</h1><span id="sub-pick" style="display:none" title="subreddit you are moderating"><select id="sub-select"></select></span><span id="who">__SUB__ · signed in as <b>__USER__</b> (__ROLE__) · password __PWAGE__</span>
<a class="mini" href="/">Home</a>
<a class="mini" id="admin-options" href="/users" style="display:none">Admin options</a>
<a class="mini" href="/account">Password</a>
<form method="post" action="/logout" style="margin:0"><button class="mini" type="submit">Sign out</button></form></header>
<nav>
  <button data-tab="modqueue" class="on">Mod queue</button>
  <button data-tab="modmail">Modmail</button>
  <button data-tab="modlog">Mod log</button>
  <button data-tab="users" id="nav-users">Users</button>
  <button data-tab="subs" id="nav-subs">Subreddits</button>
  <button data-tab="sync">Wiki sync</button>
  <button data-tab="sub">Subreddit</button>
</nav>
<main>
<section id="tab-modqueue" class="on">
  <div class="row"><div id="mq-status" class="meta">loading…</div><button class="primary" id="mq-reload">Reload</button></div>
  <div class="formrow" id="mq-cats">
    <button class="mq-cat on" data-mqcat="needs_review">Needs Review</button>
    <button class="mq-cat" data-mqcat="reported">Reported</button>
    <button class="mq-cat" data-mqcat="removed">Removed</button>
    <button class="mq-cat" data-mqcat="edited">Edited</button>
    <button class="mq-cat" data-mqcat="unmoderated">Unmoderated</button>
  </div>
  <div class="card" id="mq-bulk">
    <div class="formrow">
      <label class="meta"><input type="checkbox" id="mq-all"> select all</label>
      <span class="meta" id="mq-selcount">0 selected</span>
      <button class="mini" id="mq-select-all-waiting" style="display:none" title="select every item waiting in this category, across all pages">select ALL waiting</button>
      <select id="mq-bulk-reason"><option value="">no removal reason</option></select>
      <button class="mini ok" data-bulk="approve">Approve selected</button>
      <button class="mini bad" data-bulk="remove">Remove selected</button>
      <button class="mini bad" data-bulk="spam">Spam selected</button>
      <button class="mini warn" data-bulk="lock">Lock selected</button>
      <button class="mini warn" data-bulk="unlock">Unlock selected</button>
      <button class="mini" data-bulk="ignore_reports">Ignore reports</button>
      <span class="meta" id="mq-bulk-status"></span>
    </div>
  </div>
  <div id="mq"></div>
  <div class="row" id="mq-pager" style="display:none">
    <button class="mini" id="mq-prev">← Previous 50</button>
    <button class="mini" id="mq-next">Next 50 →</button>
    <span class="meta" id="mq-pageinfo"></span>
  </div>
</section>
<section id="tab-modmail">
  <div class="row"><div id="mm-status" class="meta">loading…</div><button class="primary" id="mm-reload">Reload</button></div>
  <div class="card" id="mm-bulk">
    <div class="row">
      <label class="meta"><input type="checkbox" id="mm-all" style="margin-right:4px">select all</label>
      <span class="meta" id="mm-selcount">0 selected</span>
      <button class="mini warn" data-mmbulk="archive">Archive</button>
      <button class="mini warn" data-mmbulk="unarchive">Unarchive</button>
      <button class="mini warn" data-mmbulk="highlight">Highlight</button>
      <button class="mini warn" data-mmbulk="unhighlight">Unhighlight</button>
      <button class="mini bad" data-mmbulk="mute" data-days="3">Mute 3d</button>
      <button class="mini bad" data-mmbulk="mute" data-days="7">Mute 7d</button>
      <button class="mini bad" data-mmbulk="mute" data-days="28">Mute 28d</button>
      <button class="mini" data-mmbulk="unmute">Unmute</button>
      <button class="mini" data-mmbulk="read">Mark read</button>
      <button class="mini" data-mmbulk="unread">Mark unread</button>
      <span class="meta" id="mm-bulk-status"></span>
    </div>
  </div>
  <div id="mm-body">
    <div id="mm-list"></div>
    <div id="mm-right">
      <div id="user-panel" class="card" style="display:none"></div>
      <div id="mm-thread"></div>
    </div>
  </div>
</section>
<section id="tab-modlog">
  <div class="row"><div class="meta" id="ml-status">loading…</div></div>
  <div id="ml"></div>
</section>
<section id="tab-users">
  <div class="card" id="users-admin">
    <div class="row"><div class="meta" id="us-status">loading…</div></div>
    <div class="formrow">
      <input id="nu-name" placeholder="username" autocomplete="off">
      <input id="nu-pw" placeholder="password: __PWMIN__+ chars, 1 capital, 1 letter, 1 symbol" type="password" autocomplete="new-password">
      <input id="nu-reddit" placeholder="reddit name (copies mod perms)" autocomplete="off">
      <select id="nu-role" title="role this console account gets"><option value="mod">mod</option><option value="admin">admin</option></select>
      <label class="chk" title="the user must set a new password before they can use the console"><input type="checkbox" id="nu-must"> require password change at next login</label>
      <button class="primary" id="nu-add">Add user</button>
      <button class="mini" id="us-sync">Sync mod perms</button>
      <span class="msg" id="nu-msg"></span>
    </div>
    <div class="meta" id="us-policy"></div>
    <div id="us-list"></div>
    <div class="meta">Change a user's <b>role</b> or <b>subreddits</b>, then press <b>Save</b> on that row — nothing is applied until you do. Disable/Enable, Reset pw, Require/Clear pw change and Delete take effect immediately.</div>
    <div class="meta">The <b>role</b> you pick is what the account gets. A <b>reddit name</b> only verifies that the person is a moderator of the selected subreddit (they must be, otherwise the user is refused); it does not change the role. "Sync mod perms" re-reads that subreddit's moderator list: roles then follow their current permissions (<code>all</code> or <code>config</code> → admin, otherwise mod) and a console user who is no longer a mod gets disabled.</div>
    <div class="row" style="margin-top:14px;padding-top:12px;border-top:1px solid #2b2b3d">
      <button class="mini" id="logs-export" title="download every log file as one .zip">Export logs (.zip)</button>
      <span class="meta" id="logs-export-msg">app log + daily rotations (last __LOGRETENTION__ days) + audit log</span>
    </div>
  </div>
  <div class="card" id="users-denied" style="display:none"><div class="meta">Admin only — ask an admin for an account or a role change.</div></div>

</section>
<section id="tab-subs">
  <div class="card" id="subs-admin-card">
    <div class="row"><div class="meta" id="subs-status">loading…</div></div>
    <div class="formrow">
      <input id="subs-new" placeholder="subreddit name, e.g. CentralLouisiana" autocomplete="off">
      <button class="primary" id="subs-add">Attach subreddit</button>
      <span class="msg" id="subs-msg"></span>
    </div>
    <div id="subs-list"></div>
    <div class="meta">Attaching checks that the console's Reddit account is a moderator of that subreddit. Admins can moderate every attached subreddit; a mod only the subreddits ticked on their user row (Users tab). The default subreddit keeps the wiki sync.</div>
  </div>
  <div class="card" id="subs-denied" style="display:none"><div class="meta">Admin only — ask an admin to attach a subreddit.</div></div>
</section>
<section id="tab-sync">
  <div class="card">
    <div class="row"><div id="sync-status" class="meta">loading…</div><button class="primary" id="sync-now">Sync now</button></div>
    <pre id="sync-log"></pre>
  </div>
  <div class="card"><h3>Recent actions</h3>
    <div class="formrow">
      <a class="mini" href="/api/logs/export?format=md" download>Export log (.md)</a>
      <a class="mini" href="/api/logs/export?format=jsonl" download>Export log (.jsonl)</a>
      <a class="mini" href="/api/logs?limit=500" target="_blank" rel="noopener">View JSON</a>
    </div>
    <div id="actions" class="meta">none</div></div>
</section>
<section id="tab-sub">
  <div class="card"><h3>r/glinet</h3><div id="sub-info" class="meta">loading…</div></div>
  <div class="card"><h3>Moderators</h3><div id="sub-mods" class="meta">loading…</div>
    <div class="formrow">
      <input id="mi-name" placeholder="username to invite">
      <label><input type="checkbox" class="mi-perm" value="posts" checked> posts</label>
      <label><input type="checkbox" class="mi-perm" value="mail" checked> mail</label>
      <label><input type="checkbox" class="mi-perm" value="wiki" checked> wiki</label>
      <label><input type="checkbox" class="mi-perm" value="flair" checked> flair</label>
      <label><input type="checkbox" class="mi-perm" value="config"> config</label>
      <label><input type="checkbox" class="mi-perm" value="access"> access</label>
      <label><input type="checkbox" class="mi-perm" value="chat_config"> chat_config</label>
      <label><input type="checkbox" class="mi-perm" value="chat_operator"> chat_operator</label>
      <button class="primary" id="mi-send">Invite moderator</button>
      <span class="msg" id="mi-msg"></span>
    </div>
    <div class="meta">Untick every permission and hit invite for full permissions (+all).</div>
  </div>
  <div class="card"><h3>Rules</h3>
    <div class="formrow">
      <input id="rule-short" placeholder="short name (rule title)">
      <select id="rule-kind"><option value="all">all</option><option value="link">link</option><option value="comment">comment</option></select>
      <input id="rule-viol" placeholder="violation reason (report menu)">
      <input id="rule-desc" placeholder="description" style="flex:1;min-width:220px">
      <button class="primary" id="rule-add">Add rule</button>
      <span class="msg" id="rule-msg"></span>
    </div>
    <div id="sub-rules"></div>
  </div>
</section>
</main>
<script>
const SUB="__SUB__", ROLE="__ROLE__", ADMIN="__ADMIN__"==="1", INITIAL_TAB="__TAB__";
if(ADMIN){const ao=document.getElementById("admin-options"); if(ao) ao.style.display="inline-block";}
function el(t,c,txt){const n=document.createElement(t); if(c)n.className=c; if(txt!==undefined)n.textContent=txt; return n;}
function ago(ts){if(!ts)return"";const s=Math.floor(Date.now()/1000-ts); if(s<60)return s+"s ago"; if(s<3600)return Math.floor(s/60)+"m ago"; if(s<86400)return Math.floor(s/3600)+"h ago"; return Math.floor(s/86400)+"d ago";}
const tabs=["modqueue","modmail","modlog","users","sync","sub"];
document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>{
  document.querySelectorAll("nav button").forEach(x=>x.classList.remove("on"));
  document.querySelectorAll("main section").forEach(x=>x.classList.remove("on"));
  b.classList.add("on"); document.getElementById("tab-"+b.dataset.tab).classList.add("on");
  if(b.dataset.tab==="modmail") loadMM(); if(b.dataset.tab==="modlog") loadML(); if(b.dataset.tab==="users") loadUsers(); if(b.dataset.tab==="subs") loadSubsTab(); if(b.dataset.tab==="sub"){loadSub(); loadRules();}
});
async function api(p,o){const r=await fetch(p,Object.assign({headers:{"Content-Type":"application/json"}},o||{})); let j={}; try{j=await r.json();}catch(e){} if(r.status===401){location.href="/login";return {ok:false};} if(!r.ok) throw new Error(j.error||("HTTP "+r.status)); return j;}
async function post(p,b){return api(p,{method:"POST",body:JSON.stringify(b||{})});}
function errText(r){ if(!r) return "no response"; if(r.error) return String(r.error); if(Array.isArray(r.errors)&&r.errors.length) return r.errors.map(e=>Array.isArray(e)?e.join(": "):String(e)).join("; "); if(r.status) return "Reddit returned HTTP "+r.status; return JSON.stringify(r).slice(0,300); }

// ---- shared metadata (removal reasons / post flairs)
let REASONS=[], FLAIRS=[];
async function loadMeta(){
  try{const r=await api("/api/removalreasons"); if(r.ok) REASONS=r.items||[];}catch(e){}
  try{const f=await api("/api/flairs"); if(f.ok) FLAIRS=f.items||[];}catch(e){}
  const br=document.getElementById("mq-bulk-reason");
  if(br){br.textContent=""; const o0=el("option","","no removal reason"); o0.value=""; br.appendChild(o0); REASONS.forEach(r=>{const o=el("option","",r.title||r.id); o.value=r.id; br.appendChild(o);});}
}

// ---- mod queue
let MQ_CAT="needs_review";
let MQ_SEL=new Set(), MQ_AFTER=null, MQ_STACK=[], MQ_LAST=null, MQ_ALL_MODE=false, MQ_ALL_COUNT=0;
const MQ_LABELS={needs_review:"Needs Review",reported:"Reported",removed:"Removed",edited:"Edited",unmoderated:"Unmoderated"};
function renderMQ(d){
  const box=document.getElementById("mq"); box.textContent="";
  const catLabel=(d&&d.label)||MQ_LABELS[MQ_CAT]||MQ_CAT;
  document.getElementById("mq-status").textContent=d.ok?(d.items.length+" item(s) · "+catLabel+" · page "+(MQ_STACK.length+1)+(d.has_more?"":" (last)")+(d.admin_removed?" · "+d.admin_removed+" removed by Reddit admins (shown — approve may return HTTP 500)":"")):("error: "+d.error);
  if(!d.ok)return;
  if(!(d.items||[]).length){
    const emptyCard=el("div","card");
    emptyCard.appendChild(el("div","meta","Nothing in "+catLabel+"."));
    box.appendChild(emptyCard); renderMQPager(d); syncSel(); return;
  }
  d.items.forEach(it=>{
    const c=el("div","card mq-item");
    const main=el("div","mq-main"), side=el("div","mq-side");
    const cbl=el("label","meta"); const cb=el("input"); cb.type="checkbox"; cb.className="mq-cb"; cb.value=it.id; cb.style.marginRight="4px";
    cb.checked=MQ_SEL.has(it.id);
    cb.onchange=()=>{ if(cb.checked){MQ_SEL.add(it.id);} else {MQ_SEL.delete(it.id); if(MQ_ALL_MODE) MQ_ALL_MODE=false;} syncSel(); };
    cbl.appendChild(cb); cbl.appendChild(document.createTextNode("select")); main.appendChild(cbl);
    main.appendChild(el("h3","",(it.kind==="t1"?"[comment] ":"[post] ")+(it.title||"(no title)")));
    main.appendChild(el("div","meta","u/"+it.author+" · "+ago(it.created_utc)+(it.edited_utc?" · edited "+ago(it.edited_utc):"")+" · score "+it.score+(it.num_comments!=null?" · "+it.num_comments+" comments":"")+(it.locked?" · locked":"")+(it.removed_by_category?" · removed: "+it.removed_by_category:"")));
    const redditRemoved = it.reddit_removed || it.admin_removed || !!it.removed_by_category || /Removed by Reddit/.test(it.title||"") || /Removed by Reddit/.test(it.body||"");
    const adminRemoved = !!it.admin_removed || /Removed by Reddit/.test(it.title||"") || /Removed by Reddit/.test(it.body||"");
    if(redditRemoved) main.appendChild(el("div","meta","⚠ removed by Reddit"+(adminRemoved?" admins":" (Crowd Control / filter)")+" — Approve/Remove may be rejected by Reddit; the buttons stay enabled and the console shows the real result"));
    if(it.reports&&it.reports.length){const rep=el("div","meta"); it.reports.forEach(r=>rep.appendChild(el("span","tag r",r))); main.appendChild(rep);}
    if(it.body){
      const bd=el("div","body",it.body);
      if(String(it.body).length>900){ bd.style.maxHeight="9.5em"; bd.style.overflow="hidden"; bd.style.cursor="pointer"; bd.title="click to expand";
        bd.onclick=()=>{const open=bd.style.maxHeight==="none"; bd.style.maxHeight=open?"9.5em":"none"; bd.title=open?"click to expand":"click to collapse";};
      }
      main.appendChild(bd);
    } else if(it.kind==="t1") main.appendChild(el("div","meta","(comment body not returned by the API for this item — open on Reddit)"));
    else if(it.kind==="t3" && !it.self_post) main.appendChild(el("div","meta","(link post — no text body)"));
    if(it.body_truncated) main.appendChild(el("div","meta","… text stops at 4000 chars — open on Reddit for the rest"));
    if(it.url){const w=el("div","meta","link: "); const a=el("a","",it.url); a.href=it.url; a.target="_blank"; a.rel="noopener"; w.appendChild(a); main.appendChild(w);}
    if(it.permalink){const a=el("a","","open on Reddit"); a.href=it.permalink; a.target="_blank"; a.rel="noopener"; const w=el("div","meta"); w.appendChild(a); main.appendChild(w);}
    // right-side tools: see the item + approve/deny without leaving the console
    let reasonSel=null;
    if(REASONS.length){
      reasonSel=el("select"); reasonSel.title="removal reason (used by Deny/Remove)"; const o0=el("option","","removal reason…"); o0.value=""; reasonSel.appendChild(o0);
      REASONS.forEach(r=>{const o=el("option","",r.title||r.id); o.value=r.id; reasonSel.appendChild(o);});
      side.appendChild(reasonSel);
    }
    const btns=el("div","btns mq-tools");
    function mk(label,cls,fn){const b=el("button",cls,label); b.onclick=async()=>{b.disabled=true; try{await fn();}catch(e){alert(e.message);} b.disabled=false;}; return b;}
    const appB=mk("Approve","ok",async()=>{const r=await post("/api/moderate",{id:it.id,action:"approve"}); if(r.ok){ MQ_SEL.delete(it.id); syncSel(); c.remove(); } else alert("Approve failed: "+(r.error||JSON.stringify(r)));});
    const remB=mk("Deny (remove)","bad",async()=>{const body={id:it.id,action:"remove"}; if(reasonSel&&reasonSel.value) body.reason_id=reasonSel.value; const r=await post("/api/moderate",body); if(r.ok){ MQ_SEL.delete(it.id); syncSel(); c.remove(); } else alert("Remove failed: "+(r.error||JSON.stringify(r)));});
    const spamB=mk("Spam","bad",async()=>{const r=await post("/api/moderate",{id:it.id,action:"spam"}); if(r.ok){ MQ_SEL.delete(it.id); syncSel(); c.remove(); } else alert("Spam failed: "+(r.error||JSON.stringify(r)));});
    if(redditRemoved){[appB,remB,spamB].forEach(b=>{b.title="removed by Reddit — Reddit may reject this action; you can still try";});}
    btns.appendChild(appB); btns.appendChild(remB); btns.appendChild(spamB);
    btns.appendChild(mk(it.locked?"Unlock":"Lock","warn",async()=>{const r=await post("/api/moderate",{id:it.id,action:it.locked?"unlock":"lock"}); alert(r.ok?"done":"failed: "+JSON.stringify(r));}));
    btns.appendChild(mk("Ignore reports","",async()=>{const r=await post("/api/moderate",{id:it.id,action:"ignore_reports"}); alert(r.ok?"done":"failed: "+JSON.stringify(r));}));
    if(it.author&&it.author!=="[deleted]"){
      btns.appendChild(mk("Approve user","ok",async()=>{
        const r=await post("/api/useraction",{username:it.author,action:"approve_user"});
        alert(r.ok?"u/"+it.author+" is now an approved user of r/"+SUB:"failed: "+(r.error||errText(r)));
      }));
      btns.appendChild(mk("Unapprove user","",async()=>{
        const r=await post("/api/useraction",{username:it.author,action:"unapprove_user"});
        alert(r.ok?"u/"+it.author+" removed from approved users":"failed: "+(r.error||errText(r)));
      }));
      btns.appendChild(mk("Ban author","bad",async()=>{
        const reason=prompt("Ban reason (optional):",""); if(reason===null)return;
        const days=prompt("Duration in days (0 = permanent):","0"); if(days===null)return;
        const note=prompt("Mod note (optional):",""); if(note===null)return;
        const r=await post("/api/useraction",{username:it.author,action:"ban",reason:reason,duration:parseInt(days||"0",10)||0,note:note});
        alert(r.ok?"banned u/"+it.author:"failed: "+JSON.stringify(r));
      }));
    }
    side.appendChild(btns);
    if(it.kind==="t3"&&FLAIRS.length){
      const frow=el("div","formrow");
      const fsel=el("select"); const f0=el("option","","choose flair…"); f0.value=""; fsel.appendChild(f0);
      FLAIRS.forEach(f=>{const o=el("option","",f.text||"(no text)"); o.value=f.id; fsel.appendChild(o);});
      const fb=el("button","mini","Apply flair");
      fb.onclick=async()=>{ if(!fsel.value)return; fb.disabled=true; try{const r=await post("/api/flairs",{link:it.id,flair_template_id:fsel.value}); alert(r.ok?"flair applied":"failed: "+JSON.stringify(r));}catch(e){alert(e.message);} fb.disabled=false; };
      frow.appendChild(el("span","meta","Post flair:")); frow.appendChild(fsel); frow.appendChild(fb); side.appendChild(frow);
    }
    c.appendChild(main); c.appendChild(side); box.appendChild(c);
  });
  renderMQPager(d); syncSel();
}
function renderMQPager(d){
  MQ_LAST=d;
  const page=document.getElementById("mq-pager"); if(!page) return;
  page.style.display=(d&&d.ok&&(d.has_more||MQ_STACK.length))?"":"none";
  const prev=document.getElementById("mq-prev"), next=document.getElementById("mq-next"), info=document.getElementById("mq-pageinfo");
  if(prev) prev.disabled=MQ_STACK.length===0;
  if(next) next.disabled=!(d&&d.after);
  if(info) info.textContent="page "+(MQ_STACK.length+1)+(d&&d.has_more?" · more waiting":" · last page");
  const aw=document.getElementById("mq-select-all-waiting");
  if(aw) aw.style.display=((d&&d.has_more)||MQ_ALL_MODE)?"":"none";
}
async function loadMQ(){
  document.getElementById("mq-status").textContent="loading…";
  try{
    const q="/api/modqueue?category="+encodeURIComponent(MQ_CAT)+(MQ_AFTER?("&after="+encodeURIComponent(MQ_AFTER)):"");
    renderMQ(await api(q));
  }catch(e){document.getElementById("mq-status").textContent="error: "+e.message;}
}
document.getElementById("mq-next").onclick=()=>{ if(MQ_LAST&&MQ_LAST.after){ MQ_STACK.push(MQ_AFTER); MQ_AFTER=MQ_LAST.after; loadMQ(); window.scrollTo(0,0); } };
document.getElementById("mq-prev").onclick=()=>{ if(MQ_STACK.length){ MQ_AFTER=MQ_STACK.pop(); loadMQ(); window.scrollTo(0,0); } };
document.getElementById("mq-reload").onclick=loadMQ;
document.querySelectorAll("#mq-cats .mq-cat").forEach(b=>b.onclick=()=>{
  MQ_CAT=b.dataset.mqcat; MQ_AFTER=null; MQ_STACK=[]; MQ_SEL.clear(); MQ_ALL_MODE=false; MQ_ALL_COUNT=0;
  document.querySelectorAll("#mq-cats .mq-cat").forEach(x=>x.classList.toggle("on",x===b));
  loadMQ();
});
function selIds(){return Array.from(MQ_SEL);}
function syncSel(){
  const boxes=document.querySelectorAll("#mq .mq-cb"); const n=MQ_SEL.size;
  const sc=document.getElementById("mq-selcount"); if(sc) sc.textContent=n+" selected"+(MQ_ALL_MODE?" (all waiting)":"");
  const all=document.getElementById("mq-all");
  if(all){ const onPage=Array.from(boxes).filter(b=>b.checked).length; all.checked=boxes.length>0&&onPage===boxes.length; all.indeterminate=onPage>0&&onPage<boxes.length; }
  const aw=document.getElementById("mq-select-all-waiting");
  if(aw) aw.textContent=MQ_ALL_MODE?"clear selection":("select ALL waiting"+(MQ_ALL_COUNT?" ("+MQ_ALL_COUNT+")":""));
}
document.getElementById("mq-all").onchange=e=>{
  const checked=e.target.checked;
  document.querySelectorAll("#mq .mq-cb").forEach(b=>{ b.checked=checked; if(checked) MQ_SEL.add(b.value); else MQ_SEL.delete(b.value); });
  if(!checked) MQ_ALL_MODE=false;
  syncSel();
};
document.getElementById("mq-select-all-waiting").onclick=async()=>{
  const btn=document.getElementById("mq-select-all-waiting");
  if(MQ_ALL_MODE){ MQ_SEL.clear(); MQ_ALL_MODE=false; document.querySelectorAll("#mq .mq-cb").forEach(b=>{b.checked=false;}); syncSel(); return; }
  const old=btn.textContent; btn.disabled=true; btn.textContent="loading all waiting…";
  try{
    const r=await api("/api/modqueue/ids?category="+encodeURIComponent(MQ_CAT));
    if(!r.ok) throw new Error(errText(r));
    MQ_ALL_COUNT=r.count; MQ_SEL=new Set(r.ids||[]); MQ_ALL_MODE=true;
    document.querySelectorAll("#mq .mq-cb").forEach(b=>{ b.checked=MQ_SEL.has(b.value); });
    syncSel();
    btn.textContent="clear selection ("+MQ_ALL_COUNT+")";
  }catch(e){ alert("select all failed: "+(e.message||e)); btn.textContent=old; }
  btn.disabled=false;
};
const BULK_UI={hideT:null, baseTitle:document.title};
function bulkBannerShow(text, done, pct){
  const b=document.getElementById("bulk-banner"); if(!b) return;
  if(BULK_UI.hideT){clearTimeout(BULK_UI.hideT); BULK_UI.hideT=null;}
  b.classList.add("on"); b.classList.toggle("done", !!done);
  const t=document.getElementById("bulk-banner-text"); if(t) t.textContent=text;
  const f=document.getElementById("bulk-fill"); if(f) f.style.width=Math.max(0,Math.min(100, (pct==null?0:pct)))+"%";
}
function bulkBannerProgress(label, st){
  const pct=st.total?Math.round(100*st.done/st.total):0;
  bulkBannerShow(label+": "+st.done+"/"+st.total+" · "+st.succeeded+" ok · "+st.failed+" failed", false, pct);
  document.title="("+st.done+"/"+st.total+") "+BULK_UI.baseTitle;
}
function bulkBannerDone(text, ok){
  bulkBannerShow(text, true, 100);
  document.title=BULK_UI.baseTitle;
  BULK_UI.hideT=setTimeout(()=>{const b=document.getElementById("bulk-banner"); if(b) b.classList.remove("on");}, ok?8000:20000);
}
document.getElementById("bulk-banner-hide").onclick=()=>{const b=document.getElementById("bulk-banner"); if(b) b.classList.remove("on"); document.title=BULK_UI.baseTitle;};
let BULK_RUNNING=false;
async function bulkWatch(job, action, say){
  const started=Date.now(); let st=null;
  while(true){
    await new Promise(res=>setTimeout(res, 900));
    st=await api("/api/moderate/bulk/"+job);
    if(!st.ok) break;
    say(action+" "+st.done+"/"+st.total+" · "+st.succeeded+" ok · "+st.failed+" failed");
    bulkBannerProgress(action, st);
    if(st.finished) break;
    if(Date.now()-started>15*60*1000){ say(action+" still running in background ("+st.done+"/"+st.total+") — reload to see the queue"); return st; }
  }
  return st;
}
document.querySelectorAll("[data-bulk]").forEach(b=>b.onclick=async()=>{
  if(BULK_RUNNING){alert("a bulk job is already running — wait for it to finish");return;}
  const ids=selIds(); if(!ids.length){alert("select at least one item first");return;}
  const action=b.dataset.bulk;
  if(!confirm(action+" "+ids.length+" selected item(s)?"))return;
  const body={ids:ids, action:action};
  if(action==="remove"){const rs=document.getElementById("mq-bulk-reason"); if(rs&&rs.value) body.reason_id=rs.value;}
  const say=(t)=>{const s=document.getElementById("mq-bulk-status"); if(s)s.textContent=t;};
  BULK_RUNNING=true; b.disabled=true; say(action+" "+ids.length+" item(s): starting…");
  bulkBannerShow(action+" "+ids.length+" item(s): starting…", false, 0);
  try{
    const r0=await post("/api/moderate/bulk", body);
    if(!r0.ok) throw new Error(errText(r0));
    const st=await bulkWatch(r0.job, action, say);
    if(st&&st.finished){
      const errs=(st.errors||[]).slice(0,3).map(e=>e.id+": "+e.error).join(" | ");
      alert("bulk "+action+": "+st.succeeded+" ok, "+st.failed+" failed"+(errs?("\n"+errs+(st.failed>3?"\n… and "+(st.failed-3)+" more":"")):""));
      say("bulk "+action+" done: "+st.succeeded+" ok, "+st.failed+" failed");
      bulkBannerDone("bulk "+action+" finished: "+st.succeeded+" ok, "+st.failed+" failed", st.failed===0);
      MQ_SEL.clear(); MQ_ALL_MODE=false; MQ_ALL_COUNT=0; MQ_AFTER=null; MQ_STACK=[];
      loadMQ();
    }
  }catch(e){alert("bulk failed: "+(e.message||e)); say("bulk error: "+(e.message||e)); bulkBannerDone("bulk "+action+" failed: "+(e.message||e), false);}
  b.disabled=false; BULK_RUNNING=false;
});

// ---- modmail
let mmCur=null;
let MM_SEL=new Set();
function renderMMList(d){
  const box=document.getElementById("mm-list"); box.textContent="";
  document.getElementById("mm-status").textContent=d.ok?(d.items.length+" conversation(s)"):("error: "+d.error);
  if(!d.ok)return;
  const live=new Set(d.items.map(c=>c.id));
  Array.from(MM_SEL).forEach(id=>{ if(!live.has(id)) MM_SEL.delete(id); });
  d.items.forEach(c=>{
    const card=el("div","card mm-item"+(c.id===mmCur?" on":""));
    card.dataset.cid=c.id;
    const sel=el("label","meta"); sel.style.cssText="display:inline-flex;align-items:center;gap:4px;margin-bottom:2px";
    const cb=el("input"); cb.type="checkbox"; cb.className="mm-cb"; cb.value=c.id; cb.checked=MM_SEL.has(c.id);
    sel.appendChild(cb); sel.appendChild(document.createTextNode("select"));
    sel.onclick=(ev)=>ev.stopPropagation(); cb.onclick=(ev)=>ev.stopPropagation();
    cb.onchange=()=>{ if(cb.checked) MM_SEL.add(c.id); else MM_SEL.delete(c.id); syncMMSel(); };
    card.appendChild(sel);
    const h=el("h3","",(c.subject||"(no subject)")+(c.isInternal?" [mod]" + (c.highlighted?" ★":""):""));
    card.appendChild(h);
    const who=c.author||c.authors||c.participant||"unknown";
    card.appendChild(el("div","meta","u/"+who+" · "+(c.subreddit?("r/"+c.subreddit+" · "):"")+ago(c.lastUpdated)+" · "+c.numMessages+" msg"+(c.muted?" · muted":"")));
    const b=el("button","mini","Open"); b.onclick=(ev)=>{ev.stopPropagation(); openThread(c.id);}; const w=el("div","btns"); w.appendChild(b); card.appendChild(w);
    card.onclick=()=>openThread(c.id);
    box.appendChild(card);
  });
  syncMMSel();
}
async function loadMM(){
  try{
    const d=await api("/api/modmail");
    renderMMList(d);
    if(d.ok&&d.items.length){const keep=mmCur&&d.items.some(c=>c.id===mmCur); openThread(keep?mmCur:d.items[0].id);}
    else {document.getElementById("mm-thread").textContent="";}
  }catch(e){document.getElementById("mm-status").textContent="error: "+e.message;}
}
document.getElementById("mm-reload").onclick=loadMM;
function mmSelIds(){return Array.from(MM_SEL);}
function syncMMSel(){
  const boxes=document.querySelectorAll("#mm-list .mm-cb"); const n=mmSelIds().length;
  const sc=document.getElementById("mm-selcount"); if(sc) sc.textContent=n+" selected";
  const all=document.getElementById("mm-all");
  if(all){ all.checked=boxes.length>0&&n===boxes.length; all.indeterminate=n>0&&n<boxes.length; }
}
document.getElementById("mm-all").onchange=e=>{
  const checked=e.target.checked;
  document.querySelectorAll("#mm-list .mm-cb").forEach(b=>{ b.checked=checked; if(checked) MM_SEL.add(b.value); else MM_SEL.delete(b.value); });
  syncMMSel();
};
let MMBULK_RUNNING=false;
document.querySelectorAll("[data-mmbulk]").forEach(b=>b.onclick=async()=>{
  if(MMBULK_RUNNING){alert("a modmail bulk job is already running — wait for it to finish");return;}
  const ids=mmSelIds(); if(!ids.length){alert("select at least one conversation first");return;}
  const action=b.dataset.mmbulk;
  const days=b.dataset.days?parseInt(b.dataset.days,10):3;
  const label=action==="mute"?(action+" "+days+"d"):action;
  if(!confirm(label+" on "+ids.length+" conversation(s)?"))return;
  const body={ids:ids, action:action}; if(action==="mute") body.days=days;
  const say=(t)=>{const s=document.getElementById("mm-bulk-status"); if(s) s.textContent=t;};
  MMBULK_RUNNING=true; b.disabled=true; say(label+" "+ids.length+" conversation(s): starting…");
  bulkBannerShow("modmail "+label+" "+ids.length+" conversation(s): starting…", false, 0);
  try{
    const r0=await post("/api/modmail/bulk", body);
    if(!r0.ok) throw new Error(errText(r0));
    let st=null; const started=Date.now();
    while(true){
      await new Promise(res=>setTimeout(res, 900));
      st=await api("/api/modmail/bulk/"+r0.job);
      if(!st.ok) break;
      say(label+" "+st.done+"/"+st.total+" · "+st.succeeded+" ok · "+st.failed+" failed");
      bulkBannerProgress("modmail "+label, st);
      if(st.finished) break;
      if(Date.now()-started>15*60*1000){ say(label+" still running in background ("+st.done+"/"+st.total+") — reload to see"); break; }
    }
    if(st&&st.finished){
      const errs=(st.errors||[]).slice(0,3).map(e=>e.id+": "+e.error).join(" | ");
      alert("modmail "+action+": "+st.succeeded+" ok, "+st.failed+" failed"+(errs?("\n"+errs+(st.failed>3?"\n… and "+(st.failed-3)+" more":"")):""));
      say("modmail "+action+" done: "+st.succeeded+" ok, "+st.failed+" failed");
      bulkBannerDone("modmail "+label+" finished: "+st.succeeded+" ok, "+st.failed+" failed", st.failed===0);
      loadMM();
    }
  }catch(e){alert("modmail bulk failed: "+(e.message||e)); say("modmail bulk error: "+(e.message||e)); bulkBannerDone("modmail "+action+" failed: "+(e.message||e), false);}
  b.disabled=false; MMBULK_RUNNING=false;
});
async function openThread(cid){
  mmCur=cid;
  document.getElementById("user-panel").style.display="none";
  document.querySelectorAll("#mm-list .mm-item").forEach(x=>x.classList.toggle("on",x.dataset.cid===cid));
  const t=document.getElementById("mm-thread"); t.textContent="loading…";
  try{
    const d=await api("/api/modmail/"+cid);
    t.textContent="";
    if(!d.ok){t.textContent="error: "+d.error;return;}
    const conv=d.conversation||{};
    const card=el("div","card");
    card.appendChild(el("h3","",conv.subject||cid));
    card.appendChild(el("div","meta","state: "+(conv.state||"new")+(conv.isHighlighted?" · highlighted":"")+(conv.subreddit?(" · r/"+conv.subreddit):"")));
    const bar=el("div","btns");
    function act(action,label,cls,extra){const b=el("button","mini "+(cls||""),label); b.onclick=async()=>{b.disabled=true; try{const r=await post("/api/modmail/"+cid+"/action",Object.assign({action:action},extra||{})); if(!r.ok)alert("failed: "+errText(r)); else openThread(cid);}catch(e){alert(e.message);} b.disabled=false;}; return b;}
    bar.appendChild(act(conv.state==="archived"?"unarchive":"archive", conv.state==="archived"?"Unarchive":"Archive","warn"));
    bar.appendChild(act(conv.isHighlighted?"unhighlight":"highlight", conv.isHighlighted?"Unhighlight":"Highlight","warn"));
    bar.appendChild(act("mute","Mute 3d","bad",{days:3}));
    bar.appendChild(act("mute","Mute 7d","bad",{days:7}));
    bar.appendChild(act("mute","Mute 28d","bad",{days:28}));
    bar.appendChild(act("unmute","Unmute",""));
    bar.appendChild(act("read","Mark read",""));
    bar.appendChild(act("unread","Mark unread",""));
    if(conv.author&&conv.author!=="[deleted]"){
      const au=el("button","mini ok","Approve user");
      au.title="add u/"+conv.author+" to the approved users of r/"+SUB;
      au.onclick=async()=>{au.disabled=true; try{const r=await post("/api/useraction",{username:conv.author,action:"approve_user"}); alert(r.ok?"u/"+conv.author+" is now an approved user of r/"+SUB:"failed: "+(r.error||errText(r)));}catch(e){alert(e.message);} au.disabled=false;};
      bar.appendChild(au);
      const uu=el("button","mini","Unapprove user");
      uu.onclick=async()=>{uu.disabled=true; try{const r=await post("/api/useraction",{username:conv.author,action:"unapprove_user"}); alert(r.ok?"u/"+conv.author+" removed from approved users":"failed: "+(r.error||errText(r)));}catch(e){alert(e.message);} uu.disabled=false;};
      bar.appendChild(uu);
    }
    card.appendChild(bar);
    d.messages.forEach(m=>{
      const c=el("div","card");
      const mmeta=el("div","meta");
      const mau=el("a","",m.author||"?"); mau.href="#"; mau.title="load u/"+m.author+" profile";
      mau.onclick=(ev)=>{ev.preventDefault(); loadUserPanel(m.author);};
      mmeta.appendChild(mau);
      mmeta.appendChild(document.createTextNode(" · "+new Date((m.date||0)*1000).toLocaleString()+(m.isInternal?" · internal":"")));
      c.appendChild(mmeta);
      c.appendChild(el("div","body",m.body));
      card.appendChild(c);
    });
    const ta=el("textarea"); ta.placeholder="Reply to the conversation…";
    const opt=el("div","formrow");
    const cbI=el("input"); cbI.type="checkbox"; cbI.id="mm-internal";
    const lbI=el("label","meta"); lbI.appendChild(cbI); lbI.appendChild(document.createTextNode(" internal mod note (hidden from user)"));
    const cbH=el("input"); cbH.type="checkbox"; cbH.id="mm-hidden"; cbH.checked=true;
    const lbH=el("label","meta"); lbH.appendChild(cbH); lbH.appendChild(document.createTextNode(" hide my username (reply as subreddit)"));
    opt.appendChild(lbI); opt.appendChild(lbH);
    const btn=el("button","primary","Send reply"); const msg=el("span","msg");
    btn.onclick=async()=>{btn.disabled=true; try{const r=await post("/api/modmail/"+cid+"/reply",{body:ta.value,internal:cbI.checked,author_hidden:cbH.checked}); if(r.ok){msg.className="msg ok"; msg.textContent="sent"; ta.value=""; setTimeout(()=>openThread(cid),700);} else {msg.className="msg err"; msg.textContent="failed: "+errText(r);} }catch(e){msg.className="msg err"; msg.textContent=e.message;} btn.disabled=false;};
    card.appendChild(ta); card.appendChild(opt);
    const row=el("div","formrow"); row.appendChild(btn); row.appendChild(msg); card.appendChild(row);
    t.appendChild(card);
  }catch(e){t.textContent="error: "+e.message;}
}

// ---- user profile side panel (modmail)
async function loadUserPanel(name){
  const p=document.getElementById("user-panel");
  if(!name||name==="[deleted]"){p.style.display=""; p.textContent="deleted user"; return;}
  p.style.display=""; p.textContent="loading u/"+name+"…";
  try{
    const d=await api("/api/user/"+encodeURIComponent(name));
    p.textContent="";
    if(!d.ok){p.textContent="error: "+(d.error||"lookup failed"); return;}
    const u=d.user||{};
    const head=el("div","row");
    head.appendChild(el("h3","","u/"+(u.name||name)));
    const closeB=el("button","mini","Collapse"); closeB.onclick=()=>{p.style.display="none"; p.textContent="";}; head.appendChild(closeB);
    p.appendChild(head);
    if(u.created_utc){const days=Math.floor((Date.now()/1000-u.created_utc)/86400); p.appendChild(el("div","meta","account age: "+days+" days ("+new Date(u.created_utc*1000).toLocaleDateString()+")"));}
    p.appendChild(el("div","meta","karma: "+(u.total_karma!=null?u.total_karma:"?")+" · posts "+(u.link_karma||0)+" · comments "+(u.comment_karma||0)));
    if(u.is_employee) p.appendChild(el("div","meta","Reddit admin"));
    if(d.mod_perms && d.mod_perms.length) p.appendChild(el("div","meta","r/"+SUB+" mod: "+d.mod_perms.join(", ")));
    else p.appendChild(el("div","meta","not a moderator of r/"+SUB));
    if(u.profile_title) p.appendChild(el("div","meta","profile: "+u.profile_title));
    const prof=el("a","mini","open Reddit profile"); prof.href="https://www.reddit.com/user/"+encodeURIComponent(u.name||name); prof.target="_blank"; prof.rel="noopener"; p.appendChild(prof);
    const ubtns=el("div","btns");
    const apB=el("button","mini ok","Approve user"); apB.title="add to the approved users of r/"+SUB;
    apB.onclick=async()=>{apB.disabled=true; try{const r=await post("/api/useraction",{username:u.name||name,action:"approve_user"}); alert(r.ok?"u/"+(u.name||name)+" is now an approved user of r/"+SUB:"failed: "+(r.error||errText(r)));}catch(e){alert(e.message);} apB.disabled=false;};
    const unB=el("button","mini","Unapprove user");
    unB.onclick=async()=>{unB.disabled=true; try{const r=await post("/api/useraction",{username:u.name||name,action:"unapprove_user"}); alert(r.ok?"u/"+(u.name||name)+" removed from approved users":"failed: "+(r.error||errText(r)));}catch(e){alert(e.message);} unB.disabled=false;};
    ubtns.appendChild(apB); ubtns.appendChild(unB); p.appendChild(ubtns);
    p.appendChild(el("div","meta","recent posts"));
    (d.posts||[]).forEach(x=>{const a=el("a","mini",(x.title||"(untitled)").slice(0,60)); a.href=x.permalink; a.target="_blank"; a.rel="noopener"; a.title="r/"+x.subreddit+" · score "+x.score; const w=el("div"); w.appendChild(a); p.appendChild(w);});
    if(!(d.posts||[]).length) p.appendChild(el("div","meta","(none)"));
    p.appendChild(el("div","meta","recent comments"));
    (d.comments||[]).forEach(x=>{const a=el("a","mini",(x.body||"").slice(0,70)); a.href=x.permalink; a.target="_blank"; a.rel="noopener"; a.title="r/"+x.subreddit+" · score "+x.score; const w=el("div"); w.appendChild(a); p.appendChild(w);});
    if(!(d.comments||[]).length) p.appendChild(el("div","meta","(none)"));
  }catch(e){p.textContent="error: "+e.message;}
}

// ---- mod log
function renderML(d){
  const box=document.getElementById("ml"); box.textContent="";
  document.getElementById("ml-status").textContent=d.ok?(d.items.length+" entries"):("error: "+d.error);
  if(!d.ok)return;
  const tb=el("table"); const hr=el("tr"); ["when","mod","action","target","links"].forEach(h=>hr.appendChild(el("th","",h))); tb.appendChild(hr);
  d.items.forEach(it=>{const tr=el("tr");
    tr.appendChild(el("td","",it.created_utc?ago(it.created_utc):""));
    tr.appendChild(el("td","",it.mod||""));
    tr.appendChild(el("td","",[it.action,it.details,it.description].filter(Boolean).join(" · ")));
    const td=el("td"); td.textContent=it.title||it.body||""; tr.appendChild(td);
    const ld=el("td"); const lw=el("div","btns");
    if(it.target_author&&it.user_url){const a=el("a","mini","u/"+it.target_author); a.href=it.user_url; a.target="_blank"; a.rel="noopener"; lw.appendChild(a);}
    if(it.permalink){const a=el("a","mini",it.content_kind||"content"); a.href=it.permalink; a.target="_blank"; a.rel="noopener"; lw.appendChild(a);}
    if(it.modlog_url){const a=el("a","mini","modlog"); a.href=it.modlog_url; a.target="_blank"; a.rel="noopener"; lw.appendChild(a);}
    ld.appendChild(lw); tr.appendChild(ld); tb.appendChild(tr);});
  box.appendChild(tb);
}
async function loadML(){try{renderML(await api("/api/modlog"));}catch(e){document.getElementById("ml-status").textContent="error: "+e.message;}}

// ---- users (admin)
async function loadSubs(){
  try{
    const d=await api("/api/subs");
    if(!d.ok||!(d.items||[]).length) return;
    const sel=document.getElementById("sub-select"); sel.textContent="";
    d.items.forEach(s=>{const o=el("option","","r/"+s.name); o.value=s.name; if(s.current)o.selected=true; sel.appendChild(o);});
    document.getElementById("sub-pick").style.display="";
    sel.onchange=async()=>{ try{const r=await post("/api/sub",{sub:sel.value}); if(!r.ok){alert(errText(r)); return;} location.reload();}catch(e){alert(e.message);} };
  }catch(e){}
}
async function loadSubsTab(){
  const card=document.getElementById("subs-admin-card"), denied=document.getElementById("subs-denied");
  if(!ADMIN){ card.style.display="none"; denied.style.display=""; return; }
  card.style.display=""; denied.style.display="none";
  const box=document.getElementById("subs-list"), st=document.getElementById("subs-status");
  try{
    const d=await api("/api/subs/all");
    if(!d.ok){ st.textContent="error: "+errText(d); return; }
    st.textContent=d.items.length+" subreddit(s) attached";
    box.textContent="";
    const tb=el("table"); const hr=el("tr"); ["subreddit","users assigned","added","actions"].forEach(h=>hr.appendChild(el("th","",h))); tb.appendChild(hr);
    d.items.forEach(s=>{
      const tr=el("tr");
      tr.appendChild(el("td","", "r/"+s.name+(s.default?" (default)":"")));
      tr.appendChild(el("td","", String(s.users)));
      tr.appendChild(el("td","", s.created_at||""));
      const act=el("td");
      if(s.default) act.appendChild(el("span","meta","default"));
      else {
        const b=el("button","mini bad","Remove");
        b.onclick=async()=>{ if(!confirm("Remove r/"+s.name+" from the app?"))return; try{const r=await api("/api/subs/"+encodeURIComponent(s.name),{method:"DELETE"}); if(!r.ok)alert(errText(r)); loadSubsTab(); loadSubs();}catch(e){alert(e.message);} };
        act.appendChild(b);
      }
      tr.appendChild(act); tb.appendChild(tr);
    });
    box.appendChild(tb);
  }catch(e){ st.textContent="error: "+e.message; }
}
document.getElementById("subs-add").onclick=async()=>{
  const msg=document.getElementById("subs-msg"); msg.className="msg"; msg.textContent="…";
  try{
    const r=await post("/api/subs/add",{name:document.getElementById("subs-new").value});
    if(r.ok){msg.className="msg ok"; msg.textContent="attached r/"+r.name; document.getElementById("subs-new").value=""; loadSubsTab(); loadSubs();}
    else {msg.className="msg err"; msg.textContent=errText(r);}
  }catch(e){msg.className="msg err"; msg.textContent=e.message;}
};
async function loadUsers(){
  if(!ADMIN){document.getElementById("users-denied").style.display=""; document.getElementById("users-admin").style.display="none"; return;}
  document.getElementById("users-denied").style.display="none";
  try{
    const d=await api("/api/users");
    document.getElementById("us-status").textContent=d.items.length+" console user(s)";
    const box=document.getElementById("us-list"); box.textContent="";
    document.getElementById("us-policy").textContent=d.policy?("Policy: "+d.policy+" · max age "+(d.max_age_days||"?")+" days"):"";
    const tb=el("table"); const hr=el("tr"); ["user","reddit","role","subs","active","created","last login","pw age","actions"].forEach(h=>hr.appendChild(el("th","",h))); tb.appendChild(hr);
    d.items.forEach(u=>{
      const tr=el("tr");
      tr.appendChild(el("td","",u.username));
      tr.appendChild(el("td","",u.reddit_name?("u/"+u.reddit_name):""));
      // Edits to an existing user (role + subreddits) are staged and applied with Save.
      const saveB=el("button","mini","Save"); saveB.disabled=true; saveB.title="no changes yet";
      const markDirty=()=>{ saveB.disabled=false; saveB.className="mini ok"; saveB.title="apply the changes to this user"; tr.style.outline="1px solid #a1782f"; };
      const roleTd=el("td"); const sel=el("select"); ["admin","mod"].forEach(r=>{const o=el("option","",r); o.value=r; if(u.role===r)o.selected=true; sel.appendChild(o);});
      sel.onchange=markDirty;
      roleTd.appendChild(sel); tr.appendChild(roleTd);
      const subsTd=el("td");
      if(u.role==="admin") subsTd.appendChild(el("span","meta","all subs"));
      else (d.all_subs||[]).forEach(sub=>{
        const lab=el("label","chk"); lab.style.marginRight="8px";
        const cb=el("input"); cb.type="checkbox"; cb.value=sub; cb.checked=(u.subs||[]).some(x=>x.toLowerCase()===sub.toLowerCase());
        cb.onchange=markDirty;
        lab.appendChild(cb); lab.appendChild(document.createTextNode("r/"+sub)); subsTd.appendChild(lab);
      });
      tr.appendChild(subsTd);
      tr.appendChild(el("td","",u.active?"yes":"no"));
      tr.appendChild(el("td","",u.created_at||""));
      tr.appendChild(el("td","",u.last_login||"never"));
      const pwTd=el("td","",(u.pw_age_days==null?"?":u.pw_age_days+" d")+(u.must_change_pw?" · must change":"")); if(u.pw_expired)pwTd.className="tag r"; tr.appendChild(pwTd);
      const act=el("td");
      saveB.onclick=async()=>{
        saveB.disabled=true;
        try{
          let changed=0;
          if(sel.value!==u.role){
            const r=await post("/api/users/"+u.id+"/role",{role:sel.value});
            if(!r.ok){alert(errText(r)); saveB.disabled=false; return;}
            changed++;
          }
          if(u.role!=="admin"){
            const picked=[...subsTd.querySelectorAll("input[type=checkbox]")].filter(i=>i.checked).map(i=>i.value);
            const before=(u.subs||[]).map(x=>x.toLowerCase()).sort().join(",");
            const after=picked.map(x=>x.toLowerCase()).sort().join(",");
            if(before!==after){
              const r=await post("/api/users/"+u.id+"/subs",{subs:picked});
              if(!r.ok){alert(errText(r)); saveB.disabled=false; return;}
              changed++;
            }
          }
          if(changed){ loadUsers(); } else { saveB.disabled=true; saveB.className="mini"; saveB.title="no changes yet"; tr.style.outline=""; }
        }catch(e){alert(e.message); saveB.disabled=false;}
      };
      const b1=el("button","mini",u.active?"Disable":"Enable"); b1.onclick=async()=>{const r=await post("/api/users/"+u.id+"/active",{active:!u.active}); if(!r.ok)alert(r.error||JSON.stringify(r)); loadUsers();};
      const b2=el("button","mini","Reset pw"); b2.onclick=async()=>{const pw=prompt("__PWPOLICY__",""); if(pw===null)return; const r=await post("/api/users/"+u.id+"/password",{password:pw}); if(!r.ok)alert(r.error||JSON.stringify(r)); else alert("password set ("+(r.policy||"")+")");};
      const b3=el("button","mini","Delete"); b3.onclick=async()=>{if(!confirm("Delete user "+u.username+"?"))return; const r=await api("/api/users/"+u.id,{method:"DELETE"}); if(!r.ok)alert(r.error||JSON.stringify(r)); loadUsers();};
      const b4=el("button","mini",u.must_change_pw?"Clear pw change":"Require pw change"); b4.title="require a new password at the user's next login"; b4.onclick=async()=>{const r=await post("/api/users/"+u.id+"/require-pw-change",{value:!u.must_change_pw}); if(!r.ok)alert(r.error||JSON.stringify(r)); loadUsers();};
      act.appendChild(saveB); act.appendChild(b1); act.appendChild(b2); act.appendChild(b4); act.appendChild(b3); tr.appendChild(act);
      tb.appendChild(tr);
    });
    box.appendChild(tb);
  }catch(e){document.getElementById("us-status").textContent="error: "+e.message;}
}
document.getElementById("nu-add").onclick=async()=>{
  const msg=document.getElementById("nu-msg"); msg.className="msg"; msg.textContent="…";
  try{const r=await post("/api/users",{username:document.getElementById("nu-name").value,password:document.getElementById("nu-pw").value,reddit_name:document.getElementById("nu-reddit").value,role:document.getElementById("nu-role").value,must_change:document.getElementById("nu-must").checked});
    if(r.ok){msg.className="msg ok"; msg.textContent="added"+(r.role?" as "+r.role:"")+(r.perms&&r.perms.length?" (perms: "+r.perms.join(",")+")":"")+(document.getElementById("nu-must").checked?" — must change password at next login":""); document.getElementById("nu-name").value=""; document.getElementById("nu-pw").value=""; document.getElementById("nu-reddit").value=""; document.getElementById("nu-must").checked=false; loadUsers();}
    else {msg.className="msg err"; msg.textContent=r.error||"failed";}}catch(e){msg.className="msg err"; msg.textContent=e.message;}
};
document.getElementById("logs-export").onclick=()=>{
  const msg=document.getElementById("logs-export-msg"); msg.textContent="building the archive…";
  const a=document.createElement("a"); a.href="/api/logs/export.zip"; a.download=""; document.body.appendChild(a); a.click(); a.remove();
  setTimeout(()=>{msg.textContent="download started — app log + rotations + audit log";}, 1500);
};
document.getElementById("us-sync").onclick=async()=>{
  try{const r=await post("/api/users/sync",{});
    if(!r.ok){alert(r.error||"failed");return;}
    alert("mod perms synced: "+r.changed.length+" role change(s), "+r.disabled.length+" disabled (no longer mod), "+r.unchanged+" unchanged"); loadUsers();
  }catch(e){alert(e.message);}
};

// ---- rules (edit / add / delete)
async function loadRules(){
  const box=document.getElementById("sub-rules"); box.textContent="";
  try{
    const d=await api("/api/rules");
    if(!d.ok){box.textContent="error loading rules"; return;}
    if(!(d.items||[]).length){box.appendChild(el("div","meta","no rules")); return;}
    d.items.forEach((r,i)=>{
      const c=el("div","card");
      c.appendChild(el("h3","","Rule "+(i+1)));
      const row=el("div","formrow");
      const nameI=el("input"); nameI.value=r.short_name||""; nameI.placeholder="short name"; nameI.style.minWidth="180px";
      const kindS=el("select"); ["all","link","comment"].forEach(k=>{const o=el("option","",k); o.value=k; if((r.kind||"all")===k)o.selected=true; kindS.appendChild(o);});
      const violI=el("input"); violI.value=r.violation_reason||""; violI.placeholder="violation reason"; violI.style.minWidth="180px";
      const descI=el("input"); descI.value=r.description||""; descI.placeholder="description"; descI.style.flex="1"; descI.style.minWidth="220px";
      const saveB=el("button","mini ok","Save");
      saveB.onclick=async()=>{saveB.disabled=true; try{const res=await post("/api/rules/update",{old_short_name:r.short_name,short_name:nameI.value,kind:kindS.value,violation_reason:violI.value,description:descI.value}); if(!res.ok)alert("failed: "+(res.error||JSON.stringify(res.errors||res))); else loadRules();}catch(e){alert(e.message);} saveB.disabled=false;};
      const delB=el("button","mini bad","Delete");
      delB.onclick=async()=>{if(!confirm('Delete rule "'+r.short_name+'"?'))return; try{const res=await post("/api/rules/remove",{short_name:r.short_name}); if(!res.ok)alert("failed: "+(res.error||JSON.stringify(res.errors||res))); else loadRules();}catch(e){alert(e.message);}};
      row.appendChild(nameI); row.appendChild(kindS); row.appendChild(violI); row.appendChild(descI); row.appendChild(saveB); row.appendChild(delB);
      c.appendChild(row); box.appendChild(c);
    });
  }catch(e){box.textContent="error: "+e.message;}
}
document.getElementById("rule-add").onclick=async()=>{
  const m=document.getElementById("rule-msg"); m.className="msg"; m.textContent="…";
  try{const r=await post("/api/rules/add",{short_name:document.getElementById("rule-short").value,violation_reason:document.getElementById("rule-viol").value,kind:document.getElementById("rule-kind").value,description:document.getElementById("rule-desc").value});
    if(r.ok){m.className="msg ok"; m.textContent="added"; document.getElementById("rule-short").value=""; document.getElementById("rule-viol").value=""; document.getElementById("rule-desc").value=""; loadRules();}
    else {m.className="msg err"; m.textContent=r.error||"failed";}}catch(e){m.className="msg err"; m.textContent=e.message;}
};

// ---- sync
async function loadSync(){
  try{
    const d=await api("/api/status");
    let s="r/"+d.subreddit+" · "+d.repo+"@"+d.branch+" · every "+d.interval+"s"+(d.sync_running?" · SYNC RUNNING":"");
    if(d.last_sync){s+=" · last sync "+(d.last_sync.ok?"ok":"FAILED")+" at "+d.last_sync.at; if(d.last_sync.summary)s+=" ("+JSON.stringify(d.last_sync.summary)+")"; if(d.last_sync.error)s+=" — "+d.last_sync.error;}
    document.getElementById("sync-status").textContent=s;
    document.getElementById("sync-log").textContent=(d.log||[]).join("\n");
    const a=document.getElementById("actions"); a.textContent="";
    (d.actions||[]).slice(0,40).forEach(x=>a.appendChild(el("div","meta",x.at+" ["+x.user+"] "+x.action+" "+x.detail+" → "+(x.ok?"ok":"fail"))));
    if(!(d.actions||[]).length)a.textContent="none";
  }catch(e){document.getElementById("sync-status").textContent="error: "+e.message;}
}
document.getElementById("sync-now").onclick=async()=>{await post("/api/sync",{}); setTimeout(loadSync,1500);};

// ---- sub info + moderator management
async function loadSub(){
  try{const d=await api("/api/subinfo");
    document.getElementById("sub-info").textContent="r/"+d.subreddit+" — "+d.title+" · "+(d.subscribers||0).toLocaleString()+" subscribers";
    const md=document.getElementById("sub-mods"); md.textContent="";
    (d.moderators||[]).forEach(n=>{
      const row=el("div","meta"); row.appendChild(el("span","",n+" "));
      const b=el("button","mini","Remove");
      b.onclick=async()=>{ if(!confirm("Remove moderator u/"+n+"?"))return; const res=await post("/api/moderatorremove",{username:n}); alert(res.ok?"removed u/"+n:"failed: "+JSON.stringify(res)); loadSub(); };
      row.appendChild(b); md.appendChild(row);
    });
  }catch(e){document.getElementById("sub-info").textContent="error: "+e.message;}
}
document.getElementById("mi-send").onclick=async()=>{
  const perms=Array.from(document.querySelectorAll(".mi-perm:checked")).map(x=>x.value);
  const m=document.getElementById("mi-msg"); m.className="msg"; m.textContent="…";
  try{const r=await post("/api/moderatorinvite",{username:document.getElementById("mi-name").value, permissions: perms.length?perms:null});
    m.className="msg "+(r.ok?"ok":"err"); m.textContent=r.ok?"invited":"failed: "+(r.error||errText(r));
  }catch(e){m.className="msg err"; m.textContent=e.message;}
};

if(!ADMIN) document.getElementById("nav-users").textContent="Users (admin only)";
if(INITIAL_TAB && INITIAL_TAB!=="modqueue"){const tb=document.querySelector('nav button[data-tab="'+INITIAL_TAB+'"]'); if(tb) tb.click();}
// ---- right-side item preview pane (click a reddit comment/post link)
let IP_CUR=null;
function ipEsc(t){const d=document.createElement("div"); d.textContent=t==null?"":String(t); return d.innerHTML;}
async function ipLoad(fullname){
  const pane=document.getElementById("item-pane");
  pane.classList.add("on"); IP_CUR=fullname;
  pane.innerHTML='<div class="card"><div class="meta">loading…</div></div>';
  try{
    const d=await api("/api/item/"+encodeURIComponent(fullname));
    if(!d.ok){pane.innerHTML='<div class="card"><div class="meta error">error: '+ipEsc(d.error)+'</div></div>'+ipBar();return;}
    const it=d.item||{};
    const title=(it.kind==="t1"?"[comment] ":"[post] ")+(it.title||(it.link_title?"on: "+it.link_title:"(untitled)"));
    let h='<div class="card"><button id="item-close" title="close">✕</button>';
    h+='<h3>'+ipEsc(title)+'</h3>';
    h+='<div class="meta">u/'+ipEsc(it.author)+' · '+ago(it.created_utc)+(it.edited_utc?" · edited "+ago(it.edited_utc):"")+' · score '+ipEsc(it.score)+(it.num_comments!=null?" · "+it.num_comments+" comments":"")+(it.removed_by_category?" · removed: "+ipEsc(it.removed_by_category):"")+(it.locked?" · locked":"")+'</div>';
    if(it.body) h+='<div class="body">'+ipEsc(String(it.body).slice(0,4000))+'</div>';
    if(it.url) h+='<div class="meta">link: <a href="'+ipEsc(it.url)+'" target="_blank" rel="noopener">'+ipEsc(it.url)+'</a></div>';
    if(it.permalink) h+='<div class="meta"><a href="'+ipEsc(it.permalink)+'" target="_blank" rel="noopener">open on Reddit</a></div>';
    h+='</div>';
    h+='<div class="card"><div class="meta">Moderate this item</div><div class="btns" id="ip-tools"></div><div class="msg" id="ip-msg"></div></div>';
    pane.innerHTML=h+ipBar();
    document.getElementById("item-close").onclick=ipClose;
    const tools=document.getElementById("ip-tools"), msg=document.getElementById("ip-msg");
    if(REASONS.length){
      const rs=document.createElement("select"); const o0=document.createElement("option"); o0.value=""; o0.textContent="removal reason…"; rs.appendChild(o0);
      REASONS.forEach(r=>{const o=document.createElement("option"); o.value=r.id; o.textContent=r.title||r.id; rs.appendChild(o);});
      tools.appendChild(rs);
    }
    function mk(label,cls,fn){const b=document.createElement("button"); b.className=cls; b.textContent=label; b.onclick=async()=>{b.disabled=true; msg.className="msg"; msg.textContent="…"; try{await fn();}catch(e){msg.className="msg err"; msg.textContent=e.message;} b.disabled=false;}; return b;}
    function refreshed(ok){if(ok){setTimeout(()=>ipLoad(IP_CUR),600); if(document.getElementById("tab-modqueue").classList.contains("on"))loadMQ();}}
    tools.appendChild(mk("Approve","ok",async()=>{const r=await post("/api/moderate",{id:it.id,action:"approve"}); msg.className="msg "+(r.ok?"ok":"err"); msg.textContent=r.ok?"approved":"failed: "+errText(r); refreshed(r.ok);}));
    tools.appendChild(mk("Deny (remove)","bad",async()=>{const b={id:it.id,action:"remove"}; const rs=tools.querySelector("select"); if(rs&&rs.value)b.reason_id=rs.value; const r=await post("/api/moderate",b); msg.className="msg "+(r.ok?"ok":"err"); msg.textContent=r.ok?"removed":"failed: "+errText(r); refreshed(r.ok);}));
    tools.appendChild(mk("Spam","bad",async()=>{const r=await post("/api/moderate",{id:it.id,action:"spam"}); msg.className="msg "+(r.ok?"ok":"err"); msg.textContent=r.ok?"spammed":"failed: "+errText(r); refreshed(r.ok);}));
    if(it.author&&it.author!=="[deleted]") tools.appendChild(mk("Approve user","ok",async()=>{const r=await post("/api/useraction",{username:it.author,action:"approve_user"}); msg.className="msg "+(r.ok?"ok":"err"); msg.textContent=r.ok?"u/"+it.author+" approved as a user":"failed: "+errText(r);}));
    if(document.getElementById("tab-modqueue").classList.contains("on")){/* keep drawer over the queue */}
  }catch(e){pane.innerHTML='<div class="card"><div class="meta error">error: '+ipEsc(e.message)+'</div></div>'+ipBar();}
}
function ipBar(){return '<div class="meta" style="opacity:.6">esc or ✕ to close</div>';}
function ipClose(){document.getElementById("item-pane").classList.remove("on"); IP_CUR=null;}
document.addEventListener("keydown",e=>{if(e.key==="Escape")ipClose();});
document.addEventListener("click",e=>{
  const a=e.target&&e.target.closest?e.target.closest("a"):null;
  if(!a||!a.href)return;
  if(a.closest("#item-pane"))return; // links inside the drawer behave like normal links
  if(e.metaKey||e.ctrlKey||e.shiftKey||e.button!==0)return; // let ctrl/cmd-click open normally
  let m;try{m=new URL(a.href,location.origin);}catch(_){return;}
  if(!/(^|\.)reddit\.com$/.test(m.hostname))return;
  const seg=m.pathname.split("/").filter(Boolean);
  const ci=seg.indexOf("comments");
  if(ci<0)return;
  let fid=null;
  for(let i=seg.length-1;i>ci;i--){if(/^t[13]_[A-Za-z0-9]+$/.test(seg[i])){fid=seg[i];break;}}
  if(!fid&&seg.length>ci+1) fid="t3_"+seg[ci+1];
  if(!fid)return;
  e.preventDefault();
  ipLoad(fid);
},true);

loadSubs(); loadMeta().then(()=>loadMQ()); loadSync(); loadRules();
setInterval(()=>{if(document.getElementById("tab-modqueue").classList.contains("on"))loadMQ(); if(document.getElementById("tab-sync").classList.contains("on"))loadSync();},30000);
</script></body></html>"""


def main():
    file_ok = setup_logging()
    log(f"reddit-mod console starting: r/{SUBREDDIT} db={DB_PATH} audit={AUDIT_FILE} idle={IDLE_TIMEOUT}s trust_proxy={TRUST_PROXY} log_level={LOG_LEVEL_NAME} log_file={LOG_FILE}")
    if not file_ok:
        log(f"[log] file logging unavailable for {LOG_FILE}", "warning")
    gone = purge_old_logs()
    if gone:
        log(f"[log] purged {gone} rotated log file(s) older than {LOG_RETENTION_DAYS} days")
    load_audit_log()
    loop.start()
    try:
        from waitress import serve

        serve(app, host="0.0.0.0", port=PORT, threads=8)  # nosec B104
    except ImportError:
        app.run(host="0.0.0.0", port=PORT, threaded=True)  # nosec B104


if __name__ == "__main__":
    main()
