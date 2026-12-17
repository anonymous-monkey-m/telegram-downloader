#!/usr/bin/env python3
"""Private Telegram media downloader bot (v1 — clean video out, zero context).

Objective:
  Link in (DM, forwarded FixupX/feed message, or /dl reply in Sauce) ->
  one native Telegram video out with NO caption, NO reply-quote preview,
  NO author/source text, H.264/AAC MP4 <= 49 MB.

Storage:
  - If DATABASE_URL is set: uses Postgres (e.g., Neon) via psycopg with
    jobs queue, media_cache (Telegram file_id), and kv (update offset).
  - If DATABASE_URL is unset: uses local SQLite (STATE_DB, default state.db)
    with the exact same schema and zero external database required.

Modes:
  - LONG_POLL=1 : always-on worker loop (Fly.io / Railway / VPS)
  - LONG_POLL=0 : single-shot poll (GitHub Actions fallback)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Optional

MAX_UPLOAD = 49 * 1024 * 1024  # Telegram Bot API upload cap is 50 MB
URL_RE = re.compile(r"https?://[^\s<>'\"\)\]]+")
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".opus", ".flac", ".wav"}

X_HOSTS = {
    "x.com",
    "twitter.com",
    "mobile.twitter.com",
    "fixupx.com",
    "fxtwitter.com",
    "vxtwitter.com",
    "fixvx.com",
    "twittpr.com",
    "pxtwitter.com",
}
X_STATUS_RE = re.compile(r"^/([^/]+)/status/(\d+)(?:/.*)?$", re.IGNORECASE)

TRACKING_PARAMS = {
    "s", "t", "si", "igsh", "igshid", "fbclid", "gclid", "ref", "ref_src",
    "ref_url", "feature", "share_id", "is_from_webapp", "sender_device",
    "web_id", "rdid", "share_url",
}

GENERIC_ERROR_TEXT = (
    "⚠️ Couldn't download that link (private, broken, or unsupported)."
)


# --- Configuration -------------------------------------------------------

@dataclass
class Config:
    token: str = ""
    allowed_chats: set[int] = None  # type: ignore[assignment]
    allowed_user: int = 0
    auto_strip_chats: set[int] = None  # type: ignore[assignment]
    cookies_file: str = ""
    database_url: str = ""
    state_file: str = "state.json"
    state_db: str = "state.db"
    long_poll: bool = False
    bot_username: str = ""
    auto_update_ytdlp: bool = True

    def __post_init__(self) -> None:
        if self.allowed_chats is None:
            self.allowed_chats = set()
        if self.auto_strip_chats is None:
            self.auto_strip_chats = set()

    @property
    def setup_mode(self) -> bool:
        return not self.allowed_chats and not self.allowed_user

    @property
    def api_base(self) -> str:
        return f"https://api.telegram.org/bot{self.token}"

    @classmethod
    def from_env(cls) -> "Config":
        def parse_ids(val: str) -> set[int]:
            return {
                int(x)
                for x in (val or "").replace(" ", "").split(",")
                if x
            }

        return cls(
            token=os.environ.get("BOT_TOKEN", ""),
            allowed_chats=parse_ids(os.environ.get("ALLOWED_CHAT_IDS", "")),
            allowed_user=int(os.environ.get("ALLOWED_USER_ID") or 0),
            auto_strip_chats=parse_ids(os.environ.get("AUTO_STRIP_CHAT_IDS", "")),
            cookies_file=os.environ.get("COOKIES_FILE") or "",
            database_url=os.environ.get("DATABASE_URL") or "",
            state_file=os.environ.get("STATE_FILE", "state.json"),
            state_db=os.environ.get("STATE_DB", "state.db"),
            long_poll=os.environ.get("LONG_POLL", "0") in ("1", "true", "TRUE", "yes"),
            bot_username=os.environ.get("BOT_USERNAME", "").lstrip("@").lower(),
            auto_update_ytdlp=os.environ.get("AUTO_UPDATE_YTDLP", "1")
            not in ("0", "false", "FALSE", "no"),
        )


# --- URL extraction & normalisation --------------------------------------

def _utf16_slice(text: str, offset: int, length: int) -> str:
    """Slice a Python string using Telegram's UTF-16 code-unit offsets."""
    raw = text.encode("utf-16-le")
    start = offset * 2
    end = (offset + length) * 2
    return raw[start:end].decode("utf-16-le", errors="ignore")


def _clean_url(url: str) -> str:
    return url.strip().rstrip(".,;:!?)]}>\"'")


def extract_urls_from_message(msg: Optional[dict[str, Any]]) -> list[str]:
    """Extract URLs from entities, caption_entities, text, and caption.

    Order:
      1. message.entities & message.caption_entities (url + hidden text_link)
      2. bare https?:// regex over text & caption
    Deduplicated preserving first-seen order.
    """
    if not msg:
        return []

    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        cleaned = _clean_url(raw)
        if not cleaned or not re.match(r"^https?://", cleaned, re.IGNORECASE):
            return
        if cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)

    for text_key, ent_key in (("text", "entities"), ("caption", "caption_entities")):
        body = msg.get(text_key) or ""
        for ent in msg.get(ent_key) or []:
            etype = ent.get("type")
            if etype == "text_link" and ent.get("url"):
                add(ent["url"])
            elif etype == "url" and body:
                add(_utf16_slice(body, int(ent.get("offset", 0)), int(ent.get("length", 0))))

    for text_key in ("text", "caption"):
        body = msg.get(text_key) or ""
        for match in URL_RE.findall(body):
            add(match)

    return found


def is_dl_command(text: str, bot_username: str = "") -> bool:
    """Return True if text starts with /dl or /dl@<bot_username>."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    first = stripped.split()[0].lower()
    if first == "/dl":
        return True
    if bot_username and first == f"/dl@{bot_username.lower()}":
        return True
    if first.startswith("/dl@"):
        return not bot_username
    return False


def mentions_bot(msg: dict[str, Any], bot_username: str = "") -> bool:
    if not bot_username:
        return False
    target = f"@{bot_username.lower()}"
    text = (msg.get("text") or msg.get("caption") or "").lower()
    return target in text


def extract_trigger_urls(
    msg: dict[str, Any], bot_username: str = "", max_urls: int = 3
) -> list[str]:
    """Extract URLs from a trigger message, falling back to reply_to_message.

    Handles:
      - Direct DM with link (bare, buried, text_link, or forwarded message)
      - Reply with /dl (or bot mention) to a message containing a link
      - Deduplicates by canonical key so x.com + fixupx.com in one message
        don't trigger duplicate downloads.
    """
    urls = extract_urls_from_message(msg)
    if not urls and msg.get("reply_to_message"):
        text = msg.get("text") or msg.get("caption") or ""
        chat_type = (msg.get("chat") or {}).get("type", "")
        if (
            is_dl_command(text, bot_username)
            or mentions_bot(msg, bot_username)
            or chat_type == "private"
        ):
            urls = extract_urls_from_message(msg["reply_to_message"])

    deduped: list[str] = []
    seen_keys: set[str] = set()
    for url in urls:
        key, _canon = normalize_url(url)
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(url)
        if len(deduped) >= max_urls:
            break
    return deduped


def normalize_url(raw_url: str) -> tuple[str, str]:
    """Return (canonical_key, canonical_download_url) for dedup and yt-dlp.

    Canonicalises X/Twitter/FixupX-family URLs to x.com and strips tracking
    query parameters on other platforms.
    """
    cleaned = _clean_url(raw_url)
    parsed = urllib.parse.urlsplit(cleaned)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]

    # 1. X / Twitter / FixupX family
    if host in X_HOSTS or host == "m.twitter.com":
        m = X_STATUS_RE.match(parsed.path or "")
        if m:
            handle, status_id = m.group(1), m.group(2)
            canon_url = f"https://x.com/{handle}/status/{status_id}"
            return f"x:{status_id}", canon_url

    # 2. Strip tracking params for all other hosts
    kept_qs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    clean_query = urllib.parse.urlencode(kept_qs, doseq=True)
    clean_path = parsed.path.rstrip("/") or "/"
    canon_url = urllib.parse.urlunsplit(
        (parsed.scheme.lower() or "https", parsed.netloc.lower(), clean_path, clean_query, "")
    )

    # 3. Trivial platform IDs for better cache hits
    if host in ("youtube.com", "m.youtube.com", "music.youtube.com"):
        qs = dict(kept_qs)
        if parsed.path == "/watch" and qs.get("v"):
            return f"yt:{qs['v']}", f"https://www.youtube.com/watch?v={qs['v']}"
        m = re.match(r"^/(?:shorts|live)/([A-Za-z0-9_-]{6,})", parsed.path)
        if m:
            return f"yt:{m.group(1)}", f"https://www.youtube.com/watch?v={m.group(1)}"
    elif host == "youtu.be":
        vid = parsed.path.strip("/").split("/")[0]
        if vid:
            return f"yt:{vid}", f"https://www.youtube.com/watch?v={vid}"
    elif host.endswith("tiktok.com"):
        m = re.search(r"/video/(\d+)", parsed.path)
        if m:
            return f"tiktok:{m.group(1)}", canon_url
    elif host.endswith("instagram.com"):
        m = re.match(r"^/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", parsed.path)
        if m:
            return f"ig:{m.group(1)}", canon_url
    elif host.endswith("reddit.com"):
        m = re.search(r"/comments/([a-z0-9]+)", parsed.path, re.IGNORECASE)
        if m:
            return f"reddit:{m.group(1).lower()}", canon_url

    digest = hashlib.sha256(canon_url.encode("utf-8")).hexdigest()
    return f"url:{digest}", canon_url


# --- Access control & trigger filtering ----------------------------------

def is_allowed(chat_id: int, user_id: int, cfg: Config) -> bool:
    return chat_id in cfg.allowed_chats or (
        bool(cfg.allowed_user) and user_id == cfg.allowed_user
    )


def should_process_message(msg: dict[str, Any], cfg: Config) -> bool:
    """Apply allowlist, bot-author filter, and auto-strip rules."""
    chat = msg.get("chat") or {}
    chat_id = chat.get("id", 0)
    sender = msg.get("from") or {}
    user_id = sender.get("id", 0)
    is_bot = bool(sender.get("is_bot", False))

    if not is_allowed(chat_id, user_id, cfg):
        return False

    # Ignore bot-authored messages (e.g., @TweetFeeds_TS_bot in Sauce)
    # unless AUTO_STRIP_CHAT_IDS explicitly opts that chat in.
    if is_bot and chat_id not in cfg.auto_strip_chats:
        return False

    return True


# --- Storage (Postgres when DATABASE_URL is set, else local SQLite) ------

SQLITE_SCHEMA = """
create table if not exists kv (
  key text primary key,
  value text not null,
  updated_at text not null default (datetime('now'))
);

create table if not exists jobs (
  id integer primary key autoincrement,
  update_id integer not null,
  chat_id integer not null,
  thread_id integer,
  trigger_msg_id integer not null,
  user_id integer not null,
  raw_url text not null,
  canonical_key text not null,
  canonical_url text not null,
  status text not null default 'queued'
    check (status in ('queued','running','done','failed')),
  attempts integer not null default 0,
  error_code text,
  created_at text not null default (datetime('now')),
  updated_at text not null default (datetime('now')),
  unique (update_id, canonical_key)
);
create index if not exists jobs_status_created_idx on jobs (status, created_at);
create index if not exists jobs_canonical_key_idx on jobs (canonical_key);

create table if not exists media_cache (
  canonical_key text primary key,
  canonical_url text not null,
  telegram_file_id text not null,
  file_unique_id text,
  duration_sec integer,
  width integer,
  height integer,
  size_bytes integer,
  created_at text not null default (datetime('now')),
  last_used_at text not null default (datetime('now'))
);
"""

PG_SCHEMA = """
create table if not exists kv (
  key text primary key,
  value text not null,
  updated_at timestamptz not null default now()
);

create table if not exists jobs (
  id             bigint generated always as identity primary key,
  update_id      bigint not null,
  chat_id        bigint not null,
  thread_id      bigint,
  trigger_msg_id bigint not null,
  user_id        bigint not null,
  raw_url        text not null,
  canonical_key  text not null,
  canonical_url  text not null,
  status         text not null default 'queued'
                 check (status in ('queued','running','done','failed')),
  attempts       int not null default 0,
  error_code     text,
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now(),
  unique (update_id, canonical_key)
);
create index if not exists jobs_status_created_idx on jobs (status, created_at);
create index if not exists jobs_canonical_key_idx on jobs (canonical_key);

create table if not exists media_cache (
  canonical_key    text primary key,
  canonical_url    text not null,
  telegram_file_id text not null,
  file_unique_id   text,
  duration_sec     int,
  width            int,
  height           int,
  size_bytes       bigint,
  created_at       timestamptz not null default now(),
  last_used_at     timestamptz not null default now()
);
"""


class Store:
    """Persistence layer for jobs, media_cache, and update offset."""

    def __init__(self, database_url: str = "", sqlite_path: str = "state.db") -> None:
        self.database_url = database_url
        self.sqlite_path = sqlite_path
        self.is_pg = bool(database_url)
        self._conn: Any = None
        self._init_db()

    def _connect(self) -> Any:
        if self._conn is not None:
            return self._conn
        if self.is_pg:
            import psycopg  # type: ignore[import-not-found]
            from psycopg.rows import dict_row  # type: ignore[import-not-found]

            self._conn = psycopg.connect(
                self.database_url, row_factory=dict_row, autocommit=False
            )
        else:
            conn = sqlite3.connect(self.sqlite_path)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            self._conn = conn
        return self._conn

    def _init_db(self) -> None:
        conn = self._connect()
        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(PG_SCHEMA)
            conn.commit()
        else:
            conn.executescript(SQLITE_SCHEMA)
            conn.commit()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _ph(self, n: int) -> str:
        token = "%s" if self.is_pg else "?"
        return ", ".join([token] * n)

    def get_offset(self, fallback_state_file: str = "") -> int:
        conn = self._connect()
        q = "select value from kv where key = %s" if self.is_pg else "select value from kv where key = ?"
        cur = conn.cursor()
        cur.execute(q, ("telegram_offset",))
        row = cur.fetchone()
        if row:
            return int(row["value"])
        if fallback_state_file and os.path.exists(fallback_state_file):
            try:
                with open(fallback_state_file) as fh:
                    return int(json.load(fh).get("offset", 0))
            except Exception:
                pass
        return 0

    def set_offset(self, offset: int) -> None:
        conn = self._connect()
        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(
                    "insert into kv (key, value, updated_at) values (%s, %s, now()) "
                    "on conflict (key) do update set value = excluded.value, updated_at = now()",
                    ("telegram_offset", str(offset)),
                )
        else:
            conn.execute(
                "insert into kv (key, value, updated_at) values (?, ?, datetime('now')) "
                "on conflict (key) do update set value = excluded.value, updated_at = datetime('now')",
                ("telegram_offset", str(offset)),
            )
        conn.commit()

    def enqueue_job(
        self,
        update_id: int,
        chat_id: int,
        thread_id: Optional[int],
        trigger_msg_id: int,
        user_id: int,
        raw_url: str,
        canonical_key: str,
        canonical_url: str,
    ) -> Optional[int]:
        """Idempotently enqueue a job. Returns job id or None if duplicate."""
        conn = self._connect()
        vals = (
            update_id,
            chat_id,
            thread_id,
            trigger_msg_id,
            user_id,
            raw_url,
            canonical_key,
            canonical_url,
        )
        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(
                    "insert into jobs (update_id, chat_id, thread_id, trigger_msg_id, "
                    "user_id, raw_url, canonical_key, canonical_url) "
                    "values (%s, %s, %s, %s, %s, %s, %s, %s) "
                    "on conflict (update_id, canonical_key) do nothing returning id",
                    vals,
                )
                row = cur.fetchone()
            conn.commit()
            return int(row["id"]) if row else None
        else:
            cur = conn.execute(
                "insert or ignore into jobs (update_id, chat_id, thread_id, trigger_msg_id, "
                "user_id, raw_url, canonical_key, canonical_url) "
                "values (?, ?, ?, ?, ?, ?, ?, ?)",
                vals,
            )
            conn.commit()
            return int(cur.lastrowid) if cur.rowcount > 0 else None

    def reclaim_stuck_jobs(self, stale_minutes: int = 15, max_attempts: int = 2) -> list[dict[str, Any]]:
        """Recover jobs stuck in 'running' > stale_minutes.

        Jobs with attempts >= max_attempts are marked failed and returned so
        the caller can notify ❌; others return to 'queued'.
        """
        conn = self._connect()
        failed_jobs: list[dict[str, Any]] = []
        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(
                    "update jobs set status = 'failed', error_code = 'stuck_timeout', "
                    "updated_at = now() "
                    "where status = 'running' and attempts >= %s "
                    "and updated_at < now() - (%s * interval '1 minute') "
                    "returning *",
                    (max_attempts, stale_minutes),
                )
                failed_jobs = [dict(r) for r in cur.fetchall()]
                cur.execute(
                    "update jobs set status = 'queued', updated_at = now() "
                    "where status = 'running' and attempts < %s "
                    "and updated_at < now() - (%s * interval '1 minute')",
                    (max_attempts, stale_minutes),
                )
            conn.commit()
        else:
            modifier = f"-{stale_minutes} minutes"
            rows = conn.execute(
                "select * from jobs where status = 'running' and attempts >= ? "
                "and updated_at < datetime('now', ?)",
                (max_attempts, modifier),
            ).fetchall()
            failed_jobs = [dict(r) for r in rows]
            conn.execute(
                "update jobs set status = 'failed', error_code = 'stuck_timeout', "
                "updated_at = datetime('now') "
                "where status = 'running' and attempts >= ? "
                "and updated_at < datetime('now', ?)",
                (max_attempts, modifier),
            )
            conn.execute(
                "update jobs set status = 'queued', updated_at = datetime('now') "
                "where status = 'running' and attempts < ? "
                "and updated_at < datetime('now', ?)",
                (max_attempts, modifier),
            )
            conn.commit()
        return failed_jobs

    def claim_next_job(self) -> Optional[dict[str, Any]]:
        conn = self._connect()
        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(
                    "with next_job as ("
                    "  select id from jobs where status = 'queued' "
                    "  order by created_at asc, id asc "
                    "  for update skip locked limit 1"
                    ") "
                    "update jobs set status = 'running', attempts = attempts + 1, "
                    "updated_at = now() "
                    "from next_job where jobs.id = next_job.id "
                    "returning jobs.*"
                )
                row = cur.fetchone()
            conn.commit()
            return dict(row) if row else None
        else:
            row = conn.execute(
                "select * from jobs where status = 'queued' order by created_at asc, id asc limit 1"
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "update jobs set status = 'running', attempts = attempts + 1, "
                "updated_at = datetime('now') where id = ?",
                (row["id"],),
            )
            conn.commit()
            updated = conn.execute("select * from jobs where id = ?", (row["id"],)).fetchone()
            return dict(updated) if updated else None

    def mark_job_done(self, job_id: int) -> None:
        conn = self._connect()
        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(
                    "update jobs set status = 'done', error_code = null, updated_at = now() where id = %s",
                    (job_id,),
                )
        else:
            conn.execute(
                "update jobs set status = 'done', error_code = null, updated_at = datetime('now') where id = ?",
                (job_id,),
            )
        conn.commit()

    def requeue_or_fail_job(self, job_id: int, attempts: int, error_code: str, max_attempts: int = 2) -> bool:
        """Requeue for retry if attempts < max_attempts, else mark failed.

        Returns True if the job was permanently failed, False if requeued.
        """
        conn = self._connect()
        if attempts < max_attempts:
            if self.is_pg:
                with conn.cursor() as cur:
                    cur.execute(
                        "update jobs set status = 'queued', error_code = %s, updated_at = now() where id = %s",
                        (error_code[:80], job_id),
                    )
            else:
                conn.execute(
                    "update jobs set status = 'queued', error_code = ?, updated_at = datetime('now') where id = ?",
                    (error_code[:80], job_id),
                )
            conn.commit()
            return False

        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(
                    "update jobs set status = 'failed', error_code = %s, updated_at = now() where id = %s",
                    (error_code[:80], job_id),
                )
        else:
            conn.execute(
                "update jobs set status = 'failed', error_code = ?, updated_at = datetime('now') where id = ?",
                (error_code[:80], job_id),
            )
        conn.commit()
        return True

    def get_cached_media(self, canonical_key: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        q = (
            "select * from media_cache where canonical_key = %s"
            if self.is_pg
            else "select * from media_cache where canonical_key = ?"
        )
        cur = conn.cursor()
        cur.execute(q, (canonical_key,))
        row = cur.fetchone()
        return dict(row) if row else None

    def touch_cached_media(self, canonical_key: str) -> None:
        conn = self._connect()
        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(
                    "update media_cache set last_used_at = now() where canonical_key = %s",
                    (canonical_key,),
                )
        else:
            conn.execute(
                "update media_cache set last_used_at = datetime('now') where canonical_key = ?",
                (canonical_key,),
            )
        conn.commit()

    def put_cached_media(
        self,
        canonical_key: str,
        canonical_url: str,
        telegram_file_id: str,
        file_unique_id: Optional[str] = None,
        duration_sec: Optional[int] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        size_bytes: Optional[int] = None,
    ) -> None:
        conn = self._connect()
        vals = (
            canonical_key,
            canonical_url,
            telegram_file_id,
            file_unique_id,
            duration_sec,
            width,
            height,
            size_bytes,
        )
        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(
                    "insert into media_cache (canonical_key, canonical_url, telegram_file_id, "
                    "file_unique_id, duration_sec, width, height, size_bytes, last_used_at) "
                    "values (%s, %s, %s, %s, %s, %s, %s, %s, now()) "
                    "on conflict (canonical_key) do update set "
                    "telegram_file_id = excluded.telegram_file_id, "
                    "file_unique_id = excluded.file_unique_id, "
                    "duration_sec = excluded.duration_sec, "
                    "width = excluded.width, height = excluded.height, "
                    "size_bytes = excluded.size_bytes, last_used_at = now()",
                    vals,
                )
        else:
            conn.execute(
                "insert into media_cache (canonical_key, canonical_url, telegram_file_id, "
                "file_unique_id, duration_sec, width, height, size_bytes, last_used_at) "
                "values (?, ?, ?, ?, ?, ?, ?, ?, datetime('now')) "
                "on conflict (canonical_key) do update set "
                "telegram_file_id = excluded.telegram_file_id, "
                "file_unique_id = excluded.file_unique_id, "
                "duration_sec = excluded.duration_sec, "
                "width = excluded.width, height = excluded.height, "
                "size_bytes = excluded.size_bytes, last_used_at = datetime('now')",
                vals,
            )
        conn.commit()

    def delete_cached_media(self, canonical_key: str) -> None:
        conn = self._connect()
        if self.is_pg:
            with conn.cursor() as cur:
                cur.execute(
                    "delete from media_cache where canonical_key = %s",
                    (canonical_key,),
                )
        else:
            conn.execute(
                "delete from media_cache where canonical_key = ?",
                (canonical_key,),
            )
        conn.commit()


# --- Telegram Bot API client ---------------------------------------------

class TelegramClient:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def call(self, method: str, params: Optional[dict[str, Any]] = None, timeout: int = 120) -> Any:
        data = json.dumps(params).encode() if params else None
        req = urllib.request.Request(
            f"{self.cfg.api_base}/{method}",
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read().decode())
        if not out.get("ok"):
            raise RuntimeError(f"{method}: {out.get('description', out)}")
        return out["result"]

    def upload(
        self,
        method: str,
        fields: dict[str, str],
        files: dict[str, str],
        timeout: int = 900,
    ) -> Any:
        boundary = f"----dlbot{int(time.time() * 1000)}"
        chunks: list[bytes] = []
        for k, v in fields.items():
            chunks.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            )
        for k, path in files.items():
            with open(path, "rb") as fh:
                payload = fh.read()
            chunks.append(
                (
                    f'--{boundary}\r\nContent-Disposition: form-data; '
                    f'name="{k}"; filename="{os.path.basename(path)}"\r\n'
                    f"Content-Type: application/octet-stream\r\n\r\n"
                ).encode()
            )
            chunks.append(payload + b"\r\n")
        chunks.append(f"--{boundary}--\r\n".encode())
        body = b"".join(chunks)
        req = urllib.request.Request(
            f"{self.cfg.api_base}/{method}",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read().decode())
        if not out.get("ok"):
            raise RuntimeError(f"{method}: {out.get('description', out)}")
        return out["result"]

    def react(self, chat_id: int, message_id: int, emoji: str) -> None:
        """Best-effort status reaction; never fatal."""
        try:
            self.call(
                "setMessageReaction",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reaction": [{"type": "emoji", "emoji": emoji}] if emoji else [],
                },
            )
        except Exception as e:
            print(f"reaction failed: {e}", flush=True)

    def send_clean_video_file(
        self,
        chat_id: int,
        path: str,
        thread_id: Optional[int] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        duration: Optional[int] = None,
    ) -> dict[str, Any]:
        """Send a native Telegram video with ZERO caption and ZERO reply_to."""
        fields: dict[str, str] = {
            "chat_id": str(chat_id),
            "supports_streaming": "true",
        }
        if thread_id is not None:
            fields["message_thread_id"] = str(thread_id)
        if width:
            fields["width"] = str(int(width))
        if height:
            fields["height"] = str(int(height))
        if duration:
            fields["duration"] = str(int(duration))
        return self.upload("sendVideo", fields, {"video": path})

    def send_clean_video_cached(
        self,
        chat_id: int,
        file_id: str,
        thread_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Resend a cached Telegram video file_id with ZERO caption and ZERO reply_to."""
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "video": file_id,
            "supports_streaming": True,
        }
        if thread_id is not None:
            params["message_thread_id"] = thread_id
        return self.call("sendVideo", params)

    def send_error(
        self, chat_id: int, thread_id: Optional[int] = None
    ) -> None:
        """Send one short generic error without echoing any post text."""
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": GENERIC_ERROR_TEXT,
        }
        if thread_id is not None:
            params["message_thread_id"] = thread_id
        try:
            self.call("sendMessage", params)
        except Exception as e:
            print(f"send_error failed: {e}", flush=True)


# --- Downloading & media preparation -------------------------------------

def cookie_args(cookies_file: str) -> list[str]:
    if cookies_file and os.path.exists(cookies_file):
        return ["--cookies", cookies_file]
    return []


def run_cmd(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
    print("+ " + " ".join(cmd[:2]) + " ...", flush=True)
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        tail = (p.stderr or p.stdout or "").strip().splitlines()
        raise RuntimeError(tail[-1] if tail else f"exit {p.returncode}")
    return p


def list_media_files(destdir: str, before: set[str], recursive: bool = False) -> list[str]:
    out: list[str] = []
    if recursive:
        for root, _dirs, names in os.walk(destdir):
            for n in sorted(names):
                p = os.path.join(root, n)
                if p not in before and os.path.isfile(p):
                    ext = os.path.splitext(n)[1].lower()
                    if ext in VIDEO_EXTS | IMAGE_EXTS | AUDIO_EXTS or ext == ".gif":
                        out.append(p)
    else:
        for name in sorted(os.listdir(destdir)):
            p = os.path.join(destdir, name)
            if p in before or not os.path.isfile(p):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in VIDEO_EXTS | IMAGE_EXTS | AUDIO_EXTS or ext == ".gif":
                out.append(p)
    return out


def filter_videos_only(files: list[str]) -> list[str]:
    """Return only video/gif files (v1 scope: video-only, drop stray images)."""
    return [
        p
        for p in files
        if os.path.splitext(p)[1].lower() in VIDEO_EXTS or p.lower().endswith(".gif")
    ]


def download_videos(url: str, destdir: str, cookies_file: str = "") -> list[str]:
    """yt-dlp first, gallery-dl fallback. Returns only video files."""
    before = {os.path.join(destdir, n) for n in os.listdir(destdir)}
    try:
        run_cmd(
            [
                "yt-dlp",
                "--no-playlist",
                "--no-warnings",
                "-f",
                "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b",
                "--merge-output-format",
                "mp4",
                "--max-filesize",
                "400M",
                "-o",
                os.path.join(destdir, "media_%(autonumber)s.%(ext)s"),
            ]
            + cookie_args(cookies_file)
            + [url],
            timeout=600,
        )
    except Exception as e:
        print(f"yt-dlp: {e}", flush=True)

    videos = filter_videos_only(list_media_files(destdir, before, recursive=False))
    if videos:
        return videos

    try:
        run_cmd(
            ["gallery-dl", "-d", destdir] + cookie_args(cookies_file) + [url],
            timeout=600,
        )
    except Exception as e:
        print(f"gallery-dl: {e}", flush=True)

    return filter_videos_only(list_media_files(destdir, before, recursive=True))


def probe(path: str) -> dict[str, Any]:
    p = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            path,
        ],
        capture_output=True,
        text=True,
    )
    return json.loads(p.stdout or "{}")


def video_metadata(path: str) -> dict[str, Optional[int]]:
    info = probe(path)
    width = height = duration = None
    for s in info.get("streams", []):
        if s.get("codec_type") == "video":
            width = int(s["width"]) if s.get("width") else None
            height = int(s["height"]) if s.get("height") else None
            break
    try:
        dur_f = float(info["format"]["duration"])
        if dur_f > 0:
            duration = max(1, round(dur_f))
    except Exception:
        pass
    return {
        "width": width,
        "height": height,
        "duration": duration,
        "size_bytes": os.path.getsize(path) if os.path.exists(path) else None,
    }


def prepare_video(path: str) -> str:
    """Normalise to Telegram-friendly H.264 + AAC MP4, yuv420p, fast-start, <= 49 MB."""
    info = probe(path)
    streams = {s.get("codec_type"): s.get("codec_name") for s in info.get("streams", [])}
    size = os.path.getsize(path)
    out = path + ".tg.mp4"

    if (
        streams.get("video") == "h264"
        and streams.get("audio") in ("aac", None)
        and size <= MAX_UPLOAD
        and path.lower().endswith(".mp4")
    ):
        run_cmd(
            [
                "ffmpeg", "-y", "-v", "error", "-i", path,
                "-c", "copy", "-movflags", "+faststart", out,
            ],
            timeout=300,
        )
        return out

    run_cmd(
        [
            "ffmpeg", "-y", "-v", "error", "-i", path,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
            "-crf", "23", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out,
        ],
        timeout=900,
    )

    if os.path.getsize(out) > MAX_UPLOAD:
        dur = 0.0
        try:
            dur = float(info["format"]["duration"])
        except Exception:
            meta = video_metadata(out)
            dur = float(meta["duration"] or 0)
        if dur > 0:
            total_kbps = int(MAX_UPLOAD * 8 / dur / 1000 * 0.94)
            v_kbps = max(120, total_kbps - 96)
            smaller = path + ".sm.mp4"
            run_cmd(
                [
                    "ffmpeg", "-y", "-v", "error", "-i", path,
                    "-vf", "scale='min(720,iw)':-2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
                    "-b:v", f"{v_kbps}k", "-maxrate", f"{v_kbps}k",
                    "-bufsize", f"{v_kbps * 2}k",
                    "-c:a", "aac", "-b:a", "96k",
                    "-movflags", "+faststart", smaller,
                ],
                timeout=1200,
            )
            return smaller

    return out


# --- Worker orchestration ------------------------------------------------

def classify_error(err: Exception) -> tuple[str, bool]:
    """Return (short_error_code, is_transient_retryable)."""
    msg = str(err).lower()
    if any(k in msg for k in ("timed out", "timeout", "temporary failure", "connection reset", "502", "503", "429")):
        return "transient_network", True
    if "no video" in msg or "no media" in msg:
        return "no_video_found", False
    if any(k in msg for k in ("login", "sign in", "cookies", "private", "protected", "unavailable", "deleted")):
        return "access_or_unavailable", False
    return "download_failed", False


def ingest_update(
    update: dict[str, Any],
    cfg: Config,
    store: Store,
    tg: TelegramClient,
) -> int:
    """Inspect one Telegram update, handle /id, and enqueue matching URLs."""
    update_id = int(update["update_id"])
    msg = update.get("message") or update.get("channel_post")
    if not msg:
        return 0

    chat_id = int(msg["chat"]["id"])
    thread_id = msg.get("message_thread_id")
    msg_id = int(msg["message_id"])
    user_id = int((msg.get("from") or {}).get("id", 0))
    text = msg.get("text") or msg.get("caption") or ""

    if text.strip().startswith("/id"):
        if cfg.setup_mode or is_allowed(chat_id, user_id, cfg):
            params: dict[str, Any] = {
                "chat_id": chat_id,
                "text": f"chat_id: {chat_id}\nuser_id: {user_id}\nthread_id: {thread_id}",
            }
            if thread_id is not None:
                params["message_thread_id"] = thread_id
            tg.call("sendMessage", params)
        return 0

    if not should_process_message(msg, cfg):
        return 0

    urls = extract_trigger_urls(msg, bot_username=cfg.bot_username, max_urls=3)
    if not urls:
        return 0

    enqueued = 0
    for raw_url in urls:
        canonical_key, canonical_url = normalize_url(raw_url)
        job_id = store.enqueue_job(
            update_id=update_id,
            chat_id=chat_id,
            thread_id=thread_id,
            trigger_msg_id=msg_id,
            user_id=user_id,
            raw_url=raw_url,
            canonical_key=canonical_key,
            canonical_url=canonical_url,
        )
        if job_id is not None:
            enqueued += 1

    if enqueued > 0:
        tg.react(chat_id, msg_id, "⏳")
    return enqueued


def execute_job(
    job: dict[str, Any],
    cfg: Config,
    store: Store,
    tg: TelegramClient,
    workroot: str,
    download_fn=download_videos,
    prepare_fn=prepare_video,
    meta_fn=video_metadata,
) -> None:
    """Process one claimed job: cache lookup -> download -> clean send."""
    job_id = int(job["id"])
    chat_id = int(job["chat_id"])
    thread_id = job.get("thread_id")
    trigger_msg_id = int(job["trigger_msg_id"])
    canonical_key = job["canonical_key"]
    canonical_url = job["canonical_url"]

    # 1. Cache hit path (instant resend, zero caption, zero re-download)
    cached = store.get_cached_media(canonical_key)
    if cached:
        try:
            tg.send_clean_video_cached(
                chat_id=chat_id,
                file_id=cached["telegram_file_id"],
                thread_id=thread_id,
            )
            store.touch_cached_media(canonical_key)
            store.mark_job_done(job_id)
            tg.react(chat_id, trigger_msg_id, "✅")
            print(f"job={job_id} cache_hit key={canonical_key}", flush=True)
            return
        except Exception as e:
            print(f"job={job_id} stale cache for {canonical_key}: {e}", flush=True)
            store.delete_cached_media(canonical_key)

    # 2. Fresh download & normalise
    destdir = tempfile.mkdtemp(dir=workroot)
    try:
        raw_videos = download_fn(canonical_url, destdir, cfg.cookies_file)
        if not raw_videos:
            raise RuntimeError("no video found")

        prepared_paths = [prepare_fn(p) for p in raw_videos]
        first_sent: Optional[dict[str, Any]] = None
        first_meta: Optional[dict[str, Optional[int]]] = None

        for idx, vpath in enumerate(prepared_paths):
            meta = meta_fn(vpath)
            sent = tg.send_clean_video_file(
                chat_id=chat_id,
                path=vpath,
                thread_id=thread_id,
                width=meta.get("width"),
                height=meta.get("height"),
                duration=meta.get("duration"),
            )
            if idx == 0:
                first_sent = sent
                first_meta = meta

        # Cache single-video posts so repeat links resend instantly
        if len(prepared_paths) == 1 and first_sent and first_sent.get("video"):
            vid = first_sent["video"]
            store.put_cached_media(
                canonical_key=canonical_key,
                canonical_url=canonical_url,
                telegram_file_id=vid["file_id"],
                file_unique_id=vid.get("file_unique_id"),
                duration_sec=(first_meta or {}).get("duration") or vid.get("duration"),
                width=(first_meta or {}).get("width") or vid.get("width"),
                height=(first_meta or {}).get("height") or vid.get("height"),
                size_bytes=(first_meta or {}).get("size_bytes") or vid.get("file_size"),
            )

        store.mark_job_done(job_id)
        tg.react(chat_id, trigger_msg_id, "✅")
        print(f"job={job_id} done key={canonical_key} videos={len(prepared_paths)}", flush=True)

    except Exception as e:
        code, retryable = classify_error(e)
        print(f"job={job_id} FAILED key={canonical_key} code={code}: {e}", flush=True)
        perm_failed = store.requeue_or_fail_job(
            job_id=job_id,
            attempts=int(job["attempts"]),
            error_code=code,
            max_attempts=2 if retryable else 1,
        )
        if perm_failed:
            tg.react(chat_id, trigger_msg_id, "❌")
            tg.send_error(chat_id, thread_id=thread_id)
    finally:
        shutil.rmtree(destdir, ignore_errors=True)


def maybe_refresh_ytdlp(last_refresh: float) -> float:
    """Refresh yt-dlp roughly once every 24h in long-poll mode."""
    now = time.time()
    if now - last_refresh < 86400:
        return last_refresh
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "-U", "yt-dlp"],
            timeout=180,
            check=False,
        )
        print("refreshed yt-dlp", flush=True)
    except Exception as e:
        print(f"yt-dlp refresh skipped: {e}", flush=True)
    return now


def drain_queue(cfg: Config, store: Store, tg: TelegramClient, workroot: str) -> None:
    for stuck in store.reclaim_stuck_jobs():
        tg.react(int(stuck["chat_id"]), int(stuck["trigger_msg_id"]), "❌")
        tg.send_error(int(stuck["chat_id"]), thread_id=stuck.get("thread_id"))
    while True:
        job = store.claim_next_job()
        if not job:
            break
        execute_job(job, cfg, store, tg, workroot)


def poll_once(cfg: Config, store: Store, tg: TelegramClient, workroot: str, poll_timeout: int = 0) -> None:
    offset = store.get_offset(fallback_state_file=cfg.state_file)
    updates = tg.call(
        "getUpdates",
        {
            "offset": offset,
            "timeout": poll_timeout,
            "allowed_updates": ["message", "channel_post"],
        },
        timeout=poll_timeout + 30,
    )
    if updates:
        print(f"{len(updates)} update(s); setup_mode={cfg.setup_mode}", flush=True)
    new_offset = offset
    for u in updates:
        new_offset = max(new_offset, int(u["update_id"]) + 1)
        ingest_update(u, cfg, store, tg)
    if new_offset != offset:
        store.set_offset(new_offset)
        if not cfg.database_url and cfg.state_file:
            try:
                with open(cfg.state_file, "w") as fh:
                    json.dump({"offset": new_offset}, fh)
            except Exception:
                pass
    drain_queue(cfg, store, tg, workroot)


def main() -> int:
    cfg = Config.from_env()
    if not cfg.token:
        print("BOT_TOKEN is required", file=sys.stderr)
        return 1

    tg = TelegramClient(cfg)
    if not cfg.bot_username:
        try:
            me = tg.call("getMe", timeout=30)
            cfg.bot_username = (me.get("username") or "").lower()
        except Exception as e:
            print(f"getMe warning: {e}", flush=True)

    store = Store(database_url=cfg.database_url, sqlite_path=cfg.state_db)
    workroot = tempfile.mkdtemp(prefix="dlbot-")
    stop = {"flag": False}

    def handle_signal(_sig: int, _frame: Any) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        if cfg.long_poll:
            print(
                f"starting long-poll worker (db={'postgres' if cfg.database_url else cfg.state_db}, "
                f"bot=@{cfg.bot_username or 'unknown'})",
                flush=True,
            )
            last_refresh = time.time()
            while not stop["flag"]:
                try:
                    poll_once(cfg, store, tg, workroot, poll_timeout=30)
                    if cfg.auto_update_ytdlp:
                        last_refresh = maybe_refresh_ytdlp(last_refresh)
                except Exception as e:
                    print(f"poll loop error: {e}", flush=True)
                    time.sleep(5)
        else:
            poll_once(cfg, store, tg, workroot, poll_timeout=0)
    finally:
        store.close()
        shutil.rmtree(workroot, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
