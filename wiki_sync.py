#!/usr/bin/env python3
"""Mirror wickedyoda/glinet-wiki reddit-wiki/ export into the r/glinet wiki.

    reddit-wiki/index.md   -> wiki page "index"
    reddit-wiki/<slug>.md  -> wiki page "index/pages/<slug>"
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request

import reddit_api

SUBREDDIT = reddit_api.SUBREDDIT
REPO = os.environ.get("GITHUB_REPO", "wickedyoda/glinet-wiki")
BRANCH = os.environ.get("GITHUB_BRANCH", "main")
EXPORT_DIR = os.environ.get("GITHUB_DIR", "reddit-wiki")
PAGE_PREFIX = os.environ.get("PAGE_PREFIX", "index/pages/")
SKIP = {"README.md", "launch-post.md"}
EDIT_REASON = f"Sync from github.com/{REPO}"


def log(logbuf, msg: str) -> None:
    line = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + msg
    logging.getLogger("reddit-mod.wiki").info(line)
    if logbuf is not None:
        logbuf.append(line)


def github_files():
    url = f"https://api.github.com/repos/{REPO}/contents/{EXPORT_DIR}?ref={BRANCH}"
    req = urllib.request.Request(url, headers={"User-Agent": "glinet-wiki-bot", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310
        listing = json.load(r)
    files = [e for e in listing if e.get("type") == "file" and e["name"].endswith(".md") and e["name"] not in SKIP]
    return sorted(files, key=lambda e: e["name"])


def github_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "glinet-wiki-bot"})
    with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310
        return r.read().decode("utf-8")


def page_name(filename: str) -> str:
    if filename == "index.md":
        return "index"
    return PAGE_PREFIX + filename[:-3]


def sync_once(logbuf=None) -> dict:
    """Run one full sync. Returns a summary dict; raises on fatal errors."""
    files = github_files()
    if not files:
        raise RuntimeError("no markdown files in the reddit-wiki export")
    changed = created = unchanged = failed = 0
    for f in files:
        page = page_name(f["name"])
        try:
            content = github_text(f["download_url"])
            qpage = urllib.parse.quote(page, safe="/")
            st, cur = reddit_api.http_json(f"https://oauth.reddit.com/r/{SUBREDDIT}/wiki/{qpage}?raw_json=1")
            existing = None
            rev = None
            if st == 200:
                data = cur.get("data", {})
                existing = data.get("content_md")
                rev = data.get("revision_id")
            elif st == 404:
                existing = None
            elif st in (401, 403):
                log(logbuf, f"[denied] {page}: HTTP {st}")
                failed += 1
                continue
            if existing is not None and existing.strip() == content.strip():
                unchanged += 1
                continue
            form = {"page": page, "content": content, "reason": EDIT_REASON, "api_type": "json"}
            if rev:
                form["previous"] = rev
            st2, res = reddit_api.http_json(
                f"https://oauth.reddit.com/r/{SUBREDDIT}/api/wiki/edit", method="POST", form=form
            )
            ok = st2 == 200 and not (isinstance(res, dict) and res.get("json", {}).get("errors"))
            if ok:
                if existing is None:
                    created += 1
                    log(logbuf, f"[created] {page} ({len(content)} chars)")
                else:
                    changed += 1
                    log(logbuf, f"[updated] {page} ({len(content)} chars)")
            else:
                failed += 1
                log(logbuf, f"[fail] {page}: HTTP {st2} {str(res)[:200]}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            logging.getLogger("reddit-mod.wiki").error(f"github sync error for {page}: {type(exc).__name__}: {exc}")
            log(logbuf, f"[error] {page}: {type(exc).__name__}")
    summary = {"pages": len(files), "updated": changed, "created": created, "unchanged": unchanged, "failed": failed}
    log(logbuf, f"sync done: {changed} updated, {created} created, {unchanged} unchanged, {failed} failed")
    return summary
