-- Optional Postgres (Neon) schema for telegram-downloader v1.
-- Applied automatically on startup when DATABASE_URL is set, or run manually
-- with: psql "$DATABASE_URL" -f migrations/001_init.sql
--
-- Privacy by design: stores no post text, author handle, caption, or quoted text.

create table if not exists kv (
  key        text primary key,
  value      text not null,
  updated_at timestamptz not null default now()
);

create table if not exists jobs (
  id             bigint generated always as identity primary key,
  update_id      bigint not null,              -- Telegram update_id
  chat_id        bigint not null,
  thread_id      bigint,                       -- forum topic, if any
  trigger_msg_id bigint not null,
  user_id        bigint not null,
  raw_url        text not null,                -- as received (for debugging)
  canonical_key  text not null,                -- e.g. 'x:1234567890'
  canonical_url  text not null,
  status         text not null default 'queued'
                 check (status in ('queued','running','done','failed')),
  attempts       int not null default 0,
  error_code     text,                         -- short code, not raw output
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now(),
  unique (update_id, canonical_key)            -- idempotent per update + link (up to 3 links/msg)
);
create index if not exists jobs_status_created_idx on jobs (status, created_at);
create index if not exists jobs_canonical_key_idx on jobs (canonical_key);

create table if not exists media_cache (
  canonical_key    text primary key,           -- one clean video per post
  canonical_url    text not null,
  telegram_file_id text not null,              -- resend without re-downloading
  file_unique_id   text,
  duration_sec     int,
  width            int,
  height           int,
  size_bytes       bigint,
  created_at       timestamptz not null default now(),
  last_used_at     timestamptz not null default now()
);
