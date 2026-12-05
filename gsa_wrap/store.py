"""
Persistence for the sequencing control plane (SQLite, stdlib only).

Design rules (same spirit as `config_io`):

  * One file, one writer. WAL so a reader never blocks the writer, and a process
    lock so the FastAPI threadpool cannot interleave a transaction.
  * Migrations are **incremental and idempotent**: each has a version number and
    is recorded in `schema_migrations`. Every statement is `IF NOT EXISTS`, so a
    re-run (or a half-applied run) converges. No migration framework.
  * Nothing here is destructive. Send logs and events are append-only; a lead's
    status is the only mutable piece, and every change also lands in `events`.
  * Timestamps are epoch seconds (REAL) — absolute instants, so no timezone ever
    leaks into storage. Human-facing local time is derived at the edges from the
    campaign's tz.

The panel never drives GSA's browser. It writes rows into GSA's import file and
reads GSA's export files back; this module is the state those two actions share.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from urllib.parse import urlsplit
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

REPO_ROOT = Path(__file__).resolve().parent.parent

DB_ENV = "PANEL_DB_PATH"
DATA_ENV = "PANEL_DATA_DIR"
IMPORTS_ENV = "PANEL_IMPORTS_DIR"

# Statuses a lead can be in. `queued` means "written to the import buffer and
# awaiting GSA's export"; it is the unit of buffer accounting.
LEAD_STATUSES = (
    "pending",   # due to be queued for its current step
    "queued",    # sitting in the import file, un-consumed
    "sent",      # sequence finished (all steps done)
    "failed",    # terminal failure (hard reject / retries exhausted / non-retryable)
    # Terminal, deliberately ambiguous: a 2xx the server accepted but never
    # confirmed (no thanks page) and never rejected. Settled so a real business
    # is never double-submitted; NOT counted as delivered. Never auto-retried.
    "unconfirmed",
    "skipped",   # filtered/duplicate/skipped by GSA
    "replied",   # manual mark
    "paused",    # held back by hand
    # --- Lane B (browser submitter) lifecycle & outcomes ----------------------
    # These make the SAME leads table serve the browser lane as a durable
    # due-queue: a claim marks `in_flight` (so a parallel worker can't double-
    # claim), a soft failure parks the row as `retry` with a backoff, and a
    # terminal outcome lands the row in a status drawn from the SAME vocabulary
    # `campaigns.STATUSES` uses — so the browser lane never invents a string.
    # Non-terminal: `in_flight`, `retry`, `filled`. Terminal: `contacted`,
    # `completed`, plus the campaigns warn/fail terminals Lane B can produce.
    "in_flight",  # claimed by a Lane B worker, submit in progress
    "retry",      # soft failure, due again after a backoff
    "filled",     # mapped + filled, not submitted (dry run)
    "contacted",  # Lane B landed a submit (campaigns.SUBMITTED)
    "completed",  # Lane B funnel finished (campaigns.SUBMITTED)
    # campaigns terminal outcomes a browser run can record on the lead:
    "no_contact_page",
    "no_form",
    "unreachable",
    "blocked",
    "parse_error",
    "submit_failed",
    "validation_error",
    "rate_limited",
    "server_error",
    "timeout",
)

# Result codes for a send attempt. Reuses the vocabulary already established in
# upgrades-roadmap/import-schedule-and-proxies.md §7 (`success_confirmed`,
# `captcha_unsolved`, ...) so the split-test taxonomy and the runtime agree.
RESULT_CODES = (
    "queued",
    "success_confirmed",
    "unconfirmed",
    "captured",
    "captcha_unsolved",
    "captcha_solved_then_rejected",
    "silent_drop",
    "blocked_waf",
    "field_not_found",
    "timeout",
    "proxy_dead",
    "duplicate",
    "filtered",
    "failed_unknown",
    # --- task-B typed sub-reasons (frozen map: reference_test/TYPED-REASONS.md).
    # Written as the send_log/leads result_code for failures so the router + the
    # dashboard can bucket at the actionable class instead of one coarse code.
    "no_form",           # HTTP structurally can't see the form -> browser
    "dead_domain",       # prescreen DNS fails -> settle, negative-cached
    "waf_403",           # submit 403 / CF / ASN block -> ISP grade, then browser
    "fetch_403",         # landing GET refused pre-HTML -> ISP grade, then browser
    "endpoint_404",      # wrong/empty POST action -> resolve, retry HTTP
    "validation_reject", # server-side field/contract reject -> retry HTTP
    "json_reject",       # XHR answer ok=false/spam/validation_failed -> retry
    "http_422",          # contract reject
    "contract_401",      # 401/419/423 session/token
    "transient_5xx",     # 5xx/timeout -> another proxy
    "captcha",           # solved-but-rejected token
    "other",             # unclassified (explicit, so nothing silently hides)
)

_TX_LOCK = threading.RLock()             # writers only: BEGIN IMMEDIATE .. COMMIT
_LOCAL = threading.local()
_CONNS: list[sqlite3.Connection] = []
_CONNS_LOCK = threading.RLock()
_GEN = 1                                 # bumped by close(): retires every thread's conn
_CONN: sqlite3.Connection | None = None  # most recently opened conn (compat)
_CONN_PATH: Path | None = None
_COPY_GEN = 0                            # bumped by every copy edit (see copy_gen)


def copy_gen() -> int:
    """Monotonic counter bumped by every edit to the copy inputs.

    A reader (the renderer) memoises the campaign's variations + snippets and
    re-reads them only when this counter moves, so an operator editing a body or a
    subject while a lane runs sees the change on the very next lead.
    """
    return _COPY_GEN


def _bump_copy() -> None:
    global _COPY_GEN
    _COPY_GEN += 1


# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------
def _appdata() -> Path | None:
    appdata = os.environ.get("APPDATA")
    return Path(appdata) if appdata else None


def data_dir() -> Path:
    """
    Where panel-owned state lives.

    On the Windows box this is beside GSA's own dir (%APPDATA%) because that is
    the only place both sides can see; elsewhere (dev/CI on a Mac) it falls back
    to a repo-local `.panel/` so nothing needs an APPDATA to run.
    """
    override = os.environ.get(DATA_ENV)
    if override:
        return Path(override)
    appdata = _appdata()
    if appdata:
        return appdata / "GSA_WebsiteContact"
    return REPO_ROOT / ".panel"


_DB_PATH_CACHE: tuple[tuple, Path] | None = None


def db_path() -> Path:
    """Resolved DB path, memoised on the env it derives from.

    Called on every ``get()`` — twice per statement on the hot path — and the two
    branches each rebuilt a Path from os.environ. The cache key is the env tuple,
    so a test that repoints PANEL_DB_PATH/PANEL_DATA_DIR still resolves fresh.
    """
    global _DB_PATH_CACHE
    key = (os.environ.get(DB_ENV), os.environ.get(DATA_ENV), os.environ.get("APPDATA"))
    if _DB_PATH_CACHE is not None and _DB_PATH_CACHE[0] == key:
        return _DB_PATH_CACHE[1]
    override = os.environ.get(DB_ENV)
    path = Path(override) if override else data_dir() / "panel.db"
    _DB_PATH_CACHE = (key, path)
    return path


def imports_dir() -> Path:
    """
    The directory GSA imports from. Must match what `import_csv.imports_dir()`
    reports on Windows so a campaign's buffer file is one GSA can actually read.
    """
    override = os.environ.get(IMPORTS_ENV)
    if override:
        d = Path(override)
    else:
        appdata = _appdata()
        d = (appdata / "GSA_WebsiteContact" / "imports") if appdata else (data_dir() / "imports")
    d.mkdir(parents=True, exist_ok=True)
    return d


def slugify(name: str, *, fallback: str = "campaign") -> str:
    s = re.sub(r"[^A-Za-z0-9._ -]+", "_", str(name or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s or fallback


def csv_path_for(name: str) -> Path:
    """Where a campaign's rolling import buffer lives."""
    return imports_dir() / f"{slugify(name)}.csv"


def now() -> float:
    return time.time()


# Prescreen negative-cache TTLs (seconds). A dead domain comes back rarely, so a
# long TTL; an unreachable/no_form host is worth retrying sooner.
PRESCREEN_TTL: dict[str, float] = {
    "dead_domain": 45 * 86400.0,
    "unreachable": 2 * 86400.0,
    "no_form": 7 * 86400.0,
}

# A remembered contact URL. Long, because the answer is cheap to re-verify: a
# stale hit costs one probe GET, and a miss falls back to full discovery.
FORM_MEMORY_TTL = 30 * 86400.0


def cache_get(domain: str, *, now_ts: float | None = None) -> dict | None:
    """Return a live (non-expired) prescreen verdict for a domain, else None."""
    d = (domain or "").strip().lower()
    if not d:
        return None
    r = one("SELECT * FROM lane_cache WHERE domain=?", (d,))
    if not r:
        return None
    ts = now_ts if now_ts is not None else now()
    ttl = PRESCREEN_TTL.get(r["verdict"], 86400.0)
    if ts - float(r["checked_at"]) > ttl:
        return None
    return dict(r)


def cache_set(domain: str, verdict: str, detail: str = "", *, now_ts: float | None = None) -> None:
    with tx() as c:
        c.execute("INSERT OR REPLACE INTO lane_cache(domain, verdict, detail, checked_at) "
                  "VALUES (?,?,?,?)",
                  ((domain or "").strip().lower(), verdict, detail,
                   now_ts if now_ts is not None else now()))


def cache_purge(verdict: str | None = None) -> int:
    with tx() as c:
        if verdict:
            cur = c.execute("DELETE FROM lane_cache WHERE verdict=?", (verdict,))
        else:
            cur = c.execute("DELETE FROM lane_cache")
        return int(cur.rowcount)


def form_memory_get(domain: str, *, now_ts: float | None = None) -> str | None:
    """The last contact URL on which ``domain`` actually yielded a form.

    Whole-site key (:func:`domain_key`), so ``www.acme.co.uk`` and ``acme.co.uk``
    share one memory. Expired entries read as a miss and are re-learned.
    """
    d = (domain or "").strip().lower()
    if not d:
        return None
    r = one("SELECT * FROM form_memory WHERE domain=?", (d,))
    if not r:
        return None
    ts = now_ts if now_ts is not None else now()
    if ts - float(r["updated_at"]) > FORM_MEMORY_TTL:
        return None
    return str(r["form_url"] or "") or None


def form_memory_set(domain: str, form_url: str, *, now_ts: float | None = None) -> None:
    """Remember ``form_url`` as the form-bearing URL for ``domain`` (upsert)."""
    d = (domain or "").strip().lower()
    u = str(form_url or "").strip()
    if not d or not u:
        return
    with tx() as c:
        c.execute(
            "INSERT INTO form_memory(domain, form_url, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(domain) DO UPDATE SET form_url=excluded.form_url, "
            "updated_at=excluded.updated_at",
            (d, u, now_ts if now_ts is not None else now()),
        )


def proxy_grade_get(proxy_key: str) -> str:
    r = one("SELECT grade FROM proxy_grade WHERE proxy_key=?", (proxy_key,))
    return r["grade"] if r else "datacenter"


def proxy_grade_set(proxy_key: str, grade: str) -> None:
    with tx() as c:
        c.execute("INSERT OR REPLACE INTO proxy_grade(proxy_key, grade, updated_at) VALUES (?,?,?)",
                  (proxy_key, grade, now()))


def solver_health_get(provider: str) -> dict | None:
    r = one("SELECT * FROM solver_health WHERE provider=?", (provider,))
    return dict(r) if r else None


def solver_health_record(provider: str, *, ok: bool, elapsed_ms: int = 0,
                         error: str = "", cooldown_until: float | None = None) -> None:
    with tx() as c:
        c.execute("INSERT INTO solver_health(provider, ok, fail, total_ms, cooldown_until, "
                  "last_error, updated_at) VALUES (?,?,?,?,?,?,?) "
                  "ON CONFLICT(provider) DO UPDATE SET "
                  "ok=ok+excluded.ok, fail=fail+excluded.fail, total_ms=total_ms+excluded.total_ms, "
                  "cooldown_until=COALESCE(excluded.cooldown_until, cooldown_until), "
                  "last_error=excluded.last_error, updated_at=excluded.updated_at",
                  (provider, 1 if ok else 0, 0 if ok else 1, int(elapsed_ms),
                   cooldown_until, error, now()))


def row_hash(url: str) -> str:
    """Stable dedupe key: scheme/trailing-slash/case insensitive."""
    u = (url or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = u.rstrip("/")
    return hashlib.sha1(u.encode("utf-8")).hexdigest()


def domain_key(url: str) -> str:
    """
    The ONE place a URL (or bare domain) becomes a comparable whole-site key.

    Lowercases, strips nothing lossy: removes scheme, userinfo, port, path,
    query and fragment plus the default ``www.`` subdomain and a trailing dot —
    because in practice a lead captured as ``https://www.acme.co.uk/about`` and
    one captured as ``acme.co.uk`` are the same business, and a block keyed on
    one must catch the other (and the blocklist, the import exclusions and the
    live buffer all compare by this). A lead's stored key therefore always
    matches the key of the row sitting in its import file underneath it.
    """
    u = (url or "").strip().lower()
    if not u:
        return ""
    if "://" in u:
        u = urlsplit(u).netloc                       # drop scheme + path
    else:
        u = u.split("/", 1)[0]                       # bare domain or host
    u = u.rsplit("@", 1)[-1]          # drop userinfo
    u = u.split(":", 1)[0]            # drop explicit port
    if u.startswith("www."):          # the default www. subdomain is "same site"
        u = u[4:]
    return u.rstrip(".")


# --------------------------------------------------------------------------
# connection / migrations
# --------------------------------------------------------------------------
def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def get() -> sqlite3.Connection:
    """This thread's connection, opened on first use (and again after `close()`).

    One connection per thread, not one per process: under a single shared
    connection every call — including plain reads — had to hold a global lock,
    which pinned a whole tick to ~1k leads/s however many threads it was given.
    WAL means a reader never blocks a writer, so only writes need serialising.
    """
    global _CONN, _CONN_PATH
    path = db_path()
    conn = getattr(_LOCAL, "conn", None)
    if conn is not None and getattr(_LOCAL, "gen", 0) == _GEN and _LOCAL.path == path:
        return conn
    conn = _connect(path)
    # A fresh path (a test repointed APPDATA, or the data dir moved) has no schema.
    # Bring it up to date here so a bare `store.event(...)` on teardown cannot hit
    # "no such table" before anyone thought to call migrate().
    if not _has_schema(conn):
        _apply_migrations(conn)
    _LOCAL.conn, _LOCAL.gen, _LOCAL.path = conn, _GEN, path
    with _CONNS_LOCK:
        _CONNS.append(conn)
    _CONN, _CONN_PATH = conn, path
    return conn


def _has_schema(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
    return row is not None


def close() -> None:
    """Drop every thread's cached connection (so tests can swap PANEL_DB_PATH).

    Threads other than the caller re-open lazily on their next call: the
    generation counter retires their stale handle.
    """
    global _CONN, _CONN_PATH, _GEN, _MEMO_GEN
    with _CONNS_LOCK:
        _GEN += 1
        _MEMO_GEN += 1
        conns, _CONNS[:] = list(_CONNS), []
    for c in conns:
        try:
            c.close()
        except sqlite3.Error:
            pass
    _LOCAL.conn = None
    _CONN, _CONN_PATH = None, None


@contextmanager
def tx(conn: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
    """Serialise writers: BEGIN IMMEDIATE .. COMMIT, rolled back on error.

    Re-entrant on a thread's own connection: a nested ``with tx()`` joins the
    outermost transaction rather than opening a second one, so a caller groups
    many write helpers into one durable commit (one BEGIN/COMMIT per lead
    instead of ten). `conn` forces a specific connection and always begins.
    """
    depth = int(getattr(_LOCAL, "depth", 0)) if conn is None else 0
    if depth:
        _LOCAL.depth = depth + 1
        try:
            yield get()
        finally:
            _LOCAL.depth = depth
        return
    with _TX_LOCK:
        c = conn or get()
        c.execute("BEGIN IMMEDIATE")
        if conn is None:
            _LOCAL.depth = 1
        try:
            yield c
        except BaseException:
            if conn is None:
                _LOCAL.depth = 0
            c.execute("ROLLBACK")
            raise
        else:
            if conn is None:
                _LOCAL.depth = 0
            c.execute("COMMIT")


def q(sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
    """Read on the caller's own connection — no lock (WAL: readers never block)."""
    return list(get().execute(sql, tuple(params)))


def one(sql: str, params: Iterable = ()) -> sqlite3.Row | None:
    rows = q(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: Iterable = (), *, commit: bool = True) -> sqlite3.Cursor:
    """Bare statement on the caller's own connection (autocommit unless in `tx`)."""
    cur = get().execute(sql, tuple(params))
    if commit and not int(getattr(_LOCAL, "depth", 0)):
        cur.connection.execute("COMMIT")
    return cur


def _in_tx() -> bool:
    return bool(get().in_transaction)


# --------------------------------------------------------------------------
# idempotent migrations
# --------------------------------------------------------------------------
MIGRATIONS: list[tuple[int, list[str]]] = [
    (1, [
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)
        """,
        """
        CREATE TABLE IF NOT EXISTS campaigns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'paused',
            tz TEXT NOT NULL DEFAULT 'UTC',
            starts_on TEXT,
            ends_on TEXT,
            prj_path TEXT,
            import_path TEXT,
            sent_export TEXT,
            failed_export TEXT,
            filtered_export TEXT,
            proxy_arm TEXT,
            notes TEXT,
            retry_failed INTEGER NOT NULL DEFAULT 1,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            control TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS schedules (
            campaign_id INTEGER PRIMARY KEY REFERENCES campaigns(id) ON DELETE CASCADE,
            mon INTEGER NOT NULL DEFAULT 1,
            tue INTEGER NOT NULL DEFAULT 1,
            wed INTEGER NOT NULL DEFAULT 1,
            thu INTEGER NOT NULL DEFAULT 1,
            fri INTEGER NOT NULL DEFAULT 1,
            sat INTEGER NOT NULL DEFAULT 0,
            sun INTEGER NOT NULL DEFAULT 0,
            window_start TEXT NOT NULL DEFAULT '08:30',
            window_end TEXT NOT NULL DEFAULT '16:30',
            daily_limit INTEGER NOT NULL DEFAULT 0,
            min_gap_secs INTEGER NOT NULL DEFAULT 20,
            max_per_tick INTEGER NOT NULL DEFAULT 200,
            buffer_size INTEGER NOT NULL DEFAULT 60,
            export_format INTEGER NOT NULL DEFAULT 1,
            start_other_prj INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS sequence_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
            order_idx INTEGER NOT NULL,
            day_offset INTEGER NOT NULL DEFAULT 0,
            name TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            UNIQUE(campaign_id, order_idx)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS variations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            step_id INTEGER NOT NULL REFERENCES sequence_steps(id) ON DELETE CASCADE,
            label TEXT,
            weight INTEGER NOT NULL DEFAULT 1,
            subject_tpl TEXT NOT NULL DEFAULT '',
            body_tpl TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS custom_vars (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
            token TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'column',
            column_name TEXT,
            static_value TEXT,
            fallback TEXT,
            UNIQUE(campaign_id, token)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS snippets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER REFERENCES campaigns(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            UNIQUE(campaign_id, name)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
            row_hash TEXT NOT NULL,
            url TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            current_step INTEGER NOT NULL DEFAULT 0,
            next_due_at REAL,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_send_at REAL,
            created_at REAL NOT NULL,
            UNIQUE(campaign_id, row_hash)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS lead_data (
            lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            key TEXT NOT NULL,
            value TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (lead_id, key)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS send_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
            lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            step_id INTEGER,
            variation_id INTEGER,
            rendered_subject TEXT NOT NULL DEFAULT '',
            rendered_body TEXT NOT NULL DEFAULT '',
            raw_line TEXT NOT NULL DEFAULT '',
            result_code TEXT NOT NULL DEFAULT 'queued',
            detail TEXT,
            queued_at REAL NOT NULL,
            confirmed_at REAL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            kind TEXT NOT NULL,
            campaign_id INTEGER,
            message TEXT NOT NULL DEFAULT '',
            data TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS cursors (
            key TEXT PRIMARY KEY,
            offset INTEGER NOT NULL DEFAULT 0,
            size INTEGER NOT NULL DEFAULT 0,
            mtime REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS scheduler_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_leads_due ON leads(campaign_id, status, next_due_at)",
        "CREATE INDEX IF NOT EXISTS ix_leads_status ON leads(campaign_id, status)",
        "CREATE INDEX IF NOT EXISTS ix_logs_campaign ON send_logs(campaign_id, queued_at)",
        "CREATE INDEX IF NOT EXISTS ix_logs_lead ON send_logs(lead_id)",
        "CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts)",
        "CREATE INDEX IF NOT EXISTS ix_steps_campaign ON sequence_steps(campaign_id, order_idx)",
    ]),
    (2, [
        # What the contact form's name/email/phone/… boxes get filled with.
        # One row per field; `mode` is 'map' (per-lead from a CSV column) or
        # 'fixed' (the same literal for every lead). `manual` means the operator
        # edits this field in GSA by hand, so the panel must not rewrite it.
        """
        CREATE TABLE IF NOT EXISTS campaign_identity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
            field TEXT NOT NULL,
            mode TEXT NOT NULL DEFAULT '',
            column_name TEXT,
            value TEXT,
            manual INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL,
            UNIQUE(campaign_id, field)
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_ident_campaign ON campaign_identity(campaign_id)",
    ]),
    (3, [
        # Proxy pools: one row per pool of real proxies on disk, so a campaign
        # can be pinned to a pool and the pool's capacity (threads / sends per
        # day) can be split across the campaigns that share it.
        """
        CREATE TABLE IF NOT EXISTS proxy_pools (
            slug TEXT PRIMARY KEY,
            label TEXT NOT NULL DEFAULT '',
            file TEXT NOT NULL DEFAULT '',
            count INTEGER NOT NULL DEFAULT 0,
            live INTEGER NOT NULL DEFAULT 0,
            grade TEXT NOT NULL DEFAULT 'dedicated_dc',
            cost_per_ip REAL NOT NULL DEFAULT 0,
            host_note TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        )
        """,
        # campaigns.proxy_pool_slug — which pool this campaign draws from.
        # Idempotent ALTER: `_apply_migrations` runs this only once (version 3),
        # and the column is added with a guarded ALTER for already-migrated rows.
        "ALTER TABLE campaigns ADD COLUMN proxy_pool_slug TEXT",
    ]),
    (4, [
        # Drop the "bounced" lead status. It could never be produced by the live
        # sender (feedback.classify has no bounce pattern), so it was always 0.
        # Existing rows keep as terminal failures so totals stay honest.
        "UPDATE leads SET status='failed' WHERE status='bounced'",
    ]),
    (5, [
        # Single-copy model: one message per lead, no per-step subject.
        # 1. Merge any live subject_tpl content into the body (a subject box on
        #    the target is now an [ident] form field, mapped or fixed).
        "UPDATE variations SET body_tpl=subject_tpl || CHAR(10) || CHAR(10) || body_tpl "
        "WHERE TRIM(COALESCE(subject_tpl, '')) <> '' "
        "AND TRIM(COALESCE(body_tpl, '')) <> ''",
        "UPDATE variations SET body_tpl=COALESCE(subject_tpl, '') "
        "WHERE TRIM(COALESCE(subject_tpl, '')) <> '' AND TRIM(COALESCE(body_tpl, '')) = ''",
        # The whole batch is one transaction: a partial failure rolls back all
        # of it, so there is no "already dropped" state to guard against.
        "ALTER TABLE variations DROP COLUMN subject_tpl",
        # 2. Import-order ordinal: the A/B round-robin key. Later imports
        #    continue the rotation (MAX+1), never reshuffle past leads.
        "ALTER TABLE leads ADD COLUMN variation_ordinal INTEGER",
        "UPDATE leads SET variation_ordinal = (SELECT COUNT(*) FROM leads l2 "
        "  WHERE l2.campaign_id = leads.campaign_id AND l2.id < leads.id)",
    ]),
    (6, [
        # A/B split: even (weights ignored, every enabled variation gets an equal
        # share) vs custom (each variation's stored weight is used). Even is the
        # default so the common case needs no numbers.
        "ALTER TABLE campaigns ADD COLUMN split_even INTEGER NOT NULL DEFAULT 1",
    ]),
    (7, [
        # Global blocklist: URLs that must NEVER receive a contact-form pitch
        # again, in ANY campaign. Only ever added by hand (the lead hated the
        # cold approach through whatever channel brought them in). Matching is
        # on the site key, so a dropped "example.co.uk" catches
        # "https://www.example.co.uk/about" and any row of the same site in any
        # campaign. `note` keeps the human reason next to the URL.
        """
        CREATE TABLE IF NOT EXISTS blocklist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain TEXT NOT NULL UNIQUE,
            url TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )
        """,
        # Whole-site key on every lead, so cross-campaign "already here" and
        # "already sent" checks are a fast indexed lookup instead of a full
        # table scan + string math per candidate. Backfilled from url.
        "ALTER TABLE leads ADD COLUMN domain TEXT NOT NULL DEFAULT ''",
        "CREATE INDEX IF NOT EXISTS ix_leads_domain ON leads(domain)",
    ]),
    (8, [
        # Lane B (browser submitter) durable-queue columns. Additive and
        # idempotent (guarded ALTERs). The leads table already holds the
        # due-queue (`ix_leads_due`); these just carry the extra state a
        # browser worker needs: who/when claimed (crash recovery via
        # `reclaim_stale`), the last clean reason, and the last result code.
        "ALTER TABLE leads ADD COLUMN claimed_at REAL",
        "ALTER TABLE leads ADD COLUMN reason TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE leads ADD COLUMN last_result TEXT NOT NULL DEFAULT ''",
        # Proxy health (Phase 3): one row per proxy key, so rotation can skip a
        # proxy in cooldown and rank by recent health. Keyed by Proxy.key().
        """
        CREATE TABLE IF NOT EXISTS proxy_health (
            proxy_key TEXT PRIMARY KEY,
            last_ok REAL,
            last_fail REAL,
            consecutive_fails INTEGER NOT NULL DEFAULT 0,
            cooldown_until REAL,
            bans INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_leads_claim ON leads(status, claimed_at)",
    ]),
    (9, [
        # HTTP-lane (Lane A) prescreen negative cache (A2). One row per
        # registrable domain; a cached dead/unreachable/no_form verdict skips
        # re-resolving/re-GETing the host on a future run — no proxy byte spent.
        # TTL'd so a domain that comes back is re-probed (see PRESCREEN_TTL).
        """
        CREATE TABLE IF NOT EXISTS lane_cache (
            domain TEXT PRIMARY KEY,
            verdict TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            checked_at REAL NOT NULL
        )
        """,
        # egress grade per proxy key (Phase 4): datacenter|isp|residential|mobile,
        # so a selector can match egress grade to target hardness.
        """
        CREATE TABLE IF NOT EXISTS proxy_grade (
            proxy_key TEXT PRIMARY KEY,
            grade TEXT NOT NULL DEFAULT 'datacenter',
            updated_at REAL NOT NULL
        )
        """,
        # per-provider solver health (Phase 6): success/latency + breaker state.
        """
        CREATE TABLE IF NOT EXISTS solver_health (
            provider TEXT PRIMARY KEY,
            ok INTEGER NOT NULL DEFAULT 0,
            fail INTEGER NOT NULL DEFAULT 0,
            total_ms INTEGER NOT NULL DEFAULT 0,
            cooldown_until REAL,
            last_error TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        )
        """,
    ]),
    (10, [
        # Lane routing (scale-up): which submission engine this campaign uses.
        # 'http' (Lane A, default) keeps every existing campaign on the proven
        # path; 'browser' (Lane B) routes the campaign's tick to the Playwright
        # pool. Additive + idempotent so a re-run is safe.
        "ALTER TABLE campaigns ADD COLUMN lane TEXT NOT NULL DEFAULT 'http'",
        # Worker processes are SUPERVISED per campaign (the runner polls), so a
        # browser worker that crashes is replaced and a dev worker spawns to
        # survive Windows' non-inheriting console (CREATE_NO_WINDOW|DETACHED).
        "ALTER TABLE campaigns ADD COLUMN lane_workers INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE campaigns ADD COLUMN lane_workers_desired INTEGER NOT NULL DEFAULT 0",
    ]),
    (11, [
        # Full decouple from the desktop app: the panel's OWN settings store.
        # Previously the panel read/wrote the app's config.ini; that file is not
        # needed to send, so settings now live here. `panel_settings` is a flat
        # key->value table (key = "section::key" for GSA-schema keys, or a
        # "panel::" key for panel-only runtime knobs). One-time import from any
        # existing config.ini keeps behaviour unchanged on upgrade.
        """
        CREATE TABLE IF NOT EXISTS panel_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """,
        # Per-campaign concurrency override. Empty/0 = derive from the lane's
        # real bottleneck (proxies for HTTP, CPU/RAM for browser). See
        # gsa_wrap.settings.lane_params.
        "ALTER TABLE campaigns ADD COLUMN concurrency INTEGER NOT NULL DEFAULT 0",
    ]),
    (12, [
        # W5 — proof of delivery: the browser rung can capture a screenshot + the
        # post-submit DOM snapshot; store the path/ref on the send log so only a
        # `confirmed` send with evidence counts. Additive + idempotent.
        "ALTER TABLE send_logs ADD COLUMN proof_ref TEXT",
        "ALTER TABLE send_logs ADD COLUMN confirm_detail TEXT",
    ]),
    (13, [
        # The SEND GATE (2026-11-23): default 0 = capture-only. While unarmed a
        # campaign renders + finds forms but does NOT POST to real businesses;
        # it only POSTs to the owned test sink (testform.net). A deliberate arm
        # is required before any real domain is submitted to. Default off so a
        # stray Start can never re-spam a list that was already contacted by hand.
        "ALTER TABLE campaigns ADD COLUMN arm INTEGER NOT NULL DEFAULT 0",
    ]),
    (14, [
        # Lane A form memory: the URL that last yielded a *form* on a domain, so a
        # second lead on the same host probes there first instead of re-running the
        # whole contact discovery (up to _PROBE_MAX GETs) to the same answer. A
        # path, not a whole page: one working contact URL serves every lead on the
        # host, and a site that moves it self-heals on the next miss (TTL'd).
        """
        CREATE TABLE IF NOT EXISTS form_memory (
            domain TEXT PRIMARY KEY,
            form_url TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """,
    ]),
    (15, [
        # Variations carry the subject line again. Migration 5 had merged the old
        # subject into the body and DROPPED the column, which left the lane able
        # to set a form's subject field only from a CSV column or a fixed pin —
        # no template, no spintax, and no per-arm A/B on the subject. Defaulted,
        # so every existing variation keeps an empty template and falls back.
        "ALTER TABLE variations ADD COLUMN subject_tpl TEXT NOT NULL DEFAULT ''",
    ]),
]

SCHEMA_VERSION = max(v for v, _ in MIGRATIONS)


def _backfill_lead_domains(conn: sqlite3.Connection) -> None:
    """Populate leads.domain from url where it is still empty (post-migration-7).

    Idempotent: a lead whose domain is already set (one added after migration)
    is left alone, so this is safe to run on every fresh-DB bring-up.
    """
    rows = conn.execute(
        "SELECT id, url FROM leads WHERE domain IS NULL OR domain=''").fetchall()
    if not rows:
        return
    with tx(conn) as c:
        c.executemany(
            "UPDATE leads SET domain=? WHERE id=?",
            [(domain_key(r[1]), r[0]) for r in rows if domain_key(r[1])])


def migrate() -> int:
    """Apply every unapplied migration. Safe to re-run; returns final version."""
    conn = get()
    with _TX_LOCK:
        _apply_migrations(conn)
    _backfill_lead_domains(conn)
    try:
        from . import settings as _settings
        _settings.import_config_ini_once()
    except Exception:
        pass
    return SCHEMA_VERSION


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """The migration loop, separated so `get()` can call it on a fresh file."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)"
    )
    done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
    for version, statements in MIGRATIONS:
        if version in done:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in statements:
                try:
                    conn.execute(stmt)
                except sqlite3.OperationalError as exc:
                    # `ADD COLUMN` is not IF NOT EXISTS; tolerate a column that a
                    # hand-edit or a partially-applied run already created.
                    if "duplicate column name" in str(exc).lower():
                        continue
                    raise
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?,?)",
                (version, now()),
            )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")


def applied_version() -> int:
    try:
        rows = q("SELECT MAX(version) AS v FROM schema_migrations")
    except sqlite3.Error:
        return 0
    v = rows[0]["v"] if rows else None
    return int(v or 0)


# --------------------------------------------------------------------------
# events / state
# --------------------------------------------------------------------------
def event(kind: str, message: str = "", *, campaign_id: int | None = None,
          data: Any = None, ts: float | None = None) -> int:
    """Append to the audit trail. Everything a human could notice lands here."""
    payload = None if data is None else json.dumps(data, default=str)
    with tx() as c:
        cur = c.execute(
            "INSERT INTO events(ts, kind, campaign_id, message, data) VALUES (?,?,?,?,?)",
            (ts if ts is not None else now(), kind, campaign_id, message, payload),
        )
        return int(cur.lastrowid)


def state_get(key: str, default: str = "") -> str:
    r = one("SELECT value FROM scheduler_state WHERE key=?", (key,))
    return r["value"] if r else default


def state_set(key: str, value: str) -> None:
    with tx() as c:
        c.execute(
            "INSERT INTO scheduler_state(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, str(value), now()),
        )


def cursor_get(key: str) -> dict | None:
    r = one("SELECT key, offset, size, mtime FROM cursors WHERE key=?", (key,))
    return dict(r) if r else None


def cursor_set(key: str, offset: int, size: int, mtime: float) -> None:
    with tx() as c:
        c.execute(
            "INSERT INTO cursors(key, offset, size, mtime, updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET offset=excluded.offset, size=excluded.size, "
            "mtime=excluded.mtime, updated_at=excluded.updated_at",
            (key, int(offset), int(size), float(mtime), now()),
        )


# --------------------------------------------------------------------------
# campaigns
# --------------------------------------------------------------------------
CAMPAIGN_FIELDS = (
    "name", "status", "tz", "starts_on", "ends_on", "prj_path", "import_path",
    "sent_export", "failed_export", "filtered_export", "proxy_arm", "notes",
    "retry_failed", "max_attempts", "control", "proxy_pool_slug", "split_even",
    "lane", "lane_workers", "lane_workers_desired", "concurrency", "arm",
)
SCHEDULE_FIELDS = (
    "mon", "tue", "wed", "thu", "fri", "sat", "sun", "window_start",
    "window_end", "daily_limit", "min_gap_secs", "max_per_tick", "buffer_size",
    "export_format", "start_other_prj",
)


def create_campaign(**fields: Any) -> dict:
    name = str(fields.get("name") or "").strip()
    if not name:
        raise ValueError("campaign name is required")
    ts = now()
    # Drop explicit Nones so the column DEFAULT applies (e.g. `control` is NOT
    # NULL, and a caller passing control=None must not violate it).
    payload = {k: fields[k] for k in CAMPAIGN_FIELDS if k in fields and fields[k] is not None}
    payload["name"] = name
    if not payload.get("import_path"):
        payload["import_path"] = str(csv_path_for(name))
    payload.setdefault("status", "paused")
    payload.setdefault("tz", os.environ.get("PANEL_DEFAULT_TZ", "UTC"))
    cols = list(payload) + ["created_at", "updated_at"]
    vals = list(payload.values()) + [ts, ts]
    with tx() as c:
        cur = c.execute(
            f"INSERT INTO campaigns({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            vals,
        )
        cid = int(cur.lastrowid)
        c.execute(
            "INSERT INTO schedules(campaign_id, updated_at) VALUES (?,?)", (cid, ts)
        )
    event("campaign_created", name, campaign_id=cid)
    return get_campaign(cid)


def get_campaign(id_or_name: int | str) -> dict | None:
    if isinstance(id_or_name, int) or str(id_or_name).isdigit():
        r = one("SELECT * FROM campaigns WHERE id=?", (int(id_or_name),))
    else:
        r = one("SELECT * FROM campaigns WHERE name=?", (str(id_or_name),))
    return dict(r) if r else None


def list_campaigns() -> list[dict]:
    return [dict(r) for r in q("SELECT * FROM campaigns ORDER BY name COLLATE NOCASE")]


def update_campaign(campaign_id: int, **fields: Any) -> dict | None:
    payload = {k: fields[k] for k in CAMPAIGN_FIELDS if k in fields}
    if not payload:
        return get_campaign(campaign_id)
    payload["updated_at"] = now()
    sets = ",".join(f"{k}=?" for k in payload)
    with tx() as c:
        c.execute(f"UPDATE campaigns SET {sets} WHERE id=?", list(payload.values()) + [campaign_id])
    if "split_even" in payload:              # changes how variations are weighted
        _bump_copy()
    return get_campaign(campaign_id)


def delete_campaign(campaign_id: int) -> bool:
    with tx() as c:
        cur = c.execute("DELETE FROM campaigns WHERE id=?", (campaign_id,))
    return bool(cur.rowcount)


def set_campaign_status(campaign_id: int, status: str) -> dict | None:
    if status not in ("active", "paused", "draft", "done"):
        raise ValueError(f"bad campaign status {status!r}")
    return update_campaign(campaign_id, status=status)


# ---------------------------------------------------------------------------
# lane routing (Lane A http | Lane B browser) — scale-up switch
# ---------------------------------------------------------------------------
LANES = ("http", "browser")


def set_campaign_lane(campaign_id: int, lane: str) -> dict | None:
    """Point a campaign at a submission lane. 'http' = the proven GSA V2 path,
    'browser' = the Playwright Lane B pool. Everything else is unchanged."""
    lane = (lane or "").strip().lower()
    if lane not in LANES:
        raise ValueError(f"bad lane {lane!r}; expected one of {LANES}")
    return update_campaign(campaign_id, lane=lane)


def list_browser_campaigns() -> list[dict]:
    """Active campaigns routed to the browser lane — what the runner supervises."""
    return [dict(r) for r in q(
        "SELECT * FROM campaigns WHERE lane='browser' AND status='active' "
        "AND lane_workers_desired > 0 ORDER BY id")]


# --------------------------------------------------------------------------
# schedule
# --------------------------------------------------------------------------
def get_schedule(campaign_id: int) -> dict:
    r = one("SELECT * FROM schedules WHERE campaign_id=?", (campaign_id,))
    if r is None:
        with tx() as c:
            c.execute("INSERT INTO schedules(campaign_id, updated_at) VALUES (?,?)",
                      (campaign_id, now()))
        r = one("SELECT * FROM schedules WHERE campaign_id=?", (campaign_id,))
    return dict(r)


def upsert_schedule(campaign_id: int, **fields: Any) -> dict:
    get_schedule(campaign_id)  # ensure a row exists
    payload = {k: fields[k] for k in SCHEDULE_FIELDS if k in fields}
    payload["updated_at"] = now()
    sets = ",".join(f"{k}=?" for k in payload)
    with tx() as c:
        c.execute(f"UPDATE schedules SET {sets} WHERE campaign_id=?",
                  list(payload.values()) + [campaign_id])
    return get_schedule(campaign_id)


def day_toggles(schedule: dict) -> list[bool]:
    """Mon..Sun booleans, in the order the panel's day strip renders them."""
    return [bool(schedule.get(d)) for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")]


# --------------------------------------------------------------------------
# steps / variations / vars / snippets
# --------------------------------------------------------------------------
def add_step(campaign_id: int, *, day_offset: int = 0, name: str | None = None,
             order_idx: int | None = None, enabled: bool = True) -> dict:
    if order_idx is None:
        r = one("SELECT COALESCE(MAX(order_idx)+1, 0) AS n FROM sequence_steps WHERE campaign_id=?",
                (campaign_id,))
        order_idx = int(r["n"])
    with tx() as c:
        cur = c.execute(
            "INSERT INTO sequence_steps(campaign_id, order_idx, day_offset, name, enabled) "
            "VALUES (?,?,?,?,?)",
            (campaign_id, int(order_idx), int(day_offset), name, 1 if enabled else 0),
        )
        sid = int(cur.lastrowid)
    return get_step(sid)


def get_step(step_id: int) -> dict | None:
    r = one("SELECT * FROM sequence_steps WHERE id=?", (step_id,))
    return dict(r) if r else None


def list_steps(campaign_id: int, *, enabled_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM sequence_steps WHERE campaign_id=?"
    if enabled_only:
        sql += " AND enabled=1"
    sql += " ORDER BY order_idx"
    return [dict(r) for r in q(sql, (campaign_id,))]


def update_step(step_id: int, **fields: Any) -> dict | None:
    allowed = ("day_offset", "name", "enabled", "order_idx")
    payload = {k: fields[k] for k in allowed if k in fields}
    if not payload:
        return get_step(step_id)
    sets = ",".join(f"{k}=?" for k in payload)
    with tx() as c:
        c.execute(f"UPDATE sequence_steps SET {sets} WHERE id=?", list(payload.values()) + [step_id])
    return get_step(step_id)


def delete_step(step_id: int) -> bool:
    with tx() as c:
        cur = c.execute("DELETE FROM sequence_steps WHERE id=?", (step_id,))
    return bool(cur.rowcount)


def add_variation(step_id: int, *, label: str | None = None, weight: int = 1,
                  body_tpl: str = "", subject_tpl: str = "",
                  enabled: bool = True) -> dict:
    with tx() as c:
        cur = c.execute(
            "INSERT INTO variations(step_id, label, weight, body_tpl, subject_tpl, enabled) "
            "VALUES (?,?,?,?,?,?)",
            (step_id, label, max(1, int(weight)), body_tpl, subject_tpl,
             1 if enabled else 0),
        )
        vid = int(cur.lastrowid)
    _bump_copy()
    return get_variation(vid)


def get_variation(variation_id: int) -> dict | None:
    r = one("SELECT * FROM variations WHERE id=?", (variation_id,))
    return dict(r) if r else None


def list_variations(step_id: int, *, enabled_only: bool = True) -> list[dict]:
    sql = "SELECT * FROM variations WHERE step_id=?"
    if enabled_only:
        sql += " AND enabled=1"
    return [dict(r) for r in q(sql + " ORDER BY id", (step_id,))]


def update_variation(variation_id: int, **fields: Any) -> dict | None:
    allowed = ("label", "weight", "body_tpl", "subject_tpl", "enabled")
    payload = {k: fields[k] for k in allowed if k in fields}
    if not payload:
        return get_variation(variation_id)
    sets = ",".join(f"{k}=?" for k in payload)
    with tx() as c:
        c.execute(f"UPDATE variations SET {sets} WHERE id=?",
                  list(payload.values()) + [variation_id])
    _bump_copy()
    return get_variation(variation_id)


def delete_variation(variation_id: int) -> bool:
    with tx() as c:
        cur = c.execute("DELETE FROM variations WHERE id=?", (variation_id,))
    _bump_copy()
    return bool(cur.rowcount)


def set_var(campaign_id: int, token: str, *, source: str = "column",
            column_name: str | None = None, static_value: str | None = None,
            fallback: str | None = None) -> dict:
    with tx() as c:
        c.execute(
            "INSERT INTO custom_vars(campaign_id, token, source, column_name, static_value, fallback) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(campaign_id, token) DO UPDATE SET source=excluded.source, "
            "column_name=excluded.column_name, static_value=excluded.static_value, "
            "fallback=excluded.fallback",
            (campaign_id, token, source, column_name, static_value, fallback),
        )
    return one("SELECT * FROM custom_vars WHERE campaign_id=? AND token=?",
               (campaign_id, token)) and dict(
        one("SELECT * FROM custom_vars WHERE campaign_id=? AND token=?", (campaign_id, token)))


def list_vars(campaign_id: int) -> list[dict]:
    return [dict(r) for r in q(
        "SELECT * FROM custom_vars WHERE campaign_id=? ORDER BY token", (campaign_id,))]


# --------------------------------------------------------------------------
# campaign identity ([ident] field -> value/column)
# --------------------------------------------------------------------------
IDENTITY_FIELDS = ("name", "email", "phone", "Company", "first name", "last name",
                   "Title", "Website", "country", "state", "city", "zip", "street",
                   "county", "fax", "subject", "message")


def list_identity(campaign_id: int) -> list[dict]:
    return [dict(r) for r in q(
        "SELECT * FROM campaign_identity WHERE campaign_id=? ORDER BY id", (campaign_id,))]


def identity_map(campaign_id: int) -> dict[str, dict]:
    return {r["field"]: r for r in list_identity(campaign_id)}


def set_identity(campaign_id: int, field: str, *, mode: str = "",
                 column_name: str | None = None, value: str | None = None,
                 manual: bool | None = None) -> dict:
    """
    Upsert one identity field. `manual=None` keeps whatever was there; pass
    `manual=False` explicitly when the operator edits the field (which clears the
    hand-managed flag). Only the fields given are changed on an existing row.
    """
    field = str(field).strip()
    existing = one("SELECT * FROM campaign_identity WHERE campaign_id=? AND field=?",
                   (campaign_id, field))
    if existing is None:
        with tx() as c:
            c.execute(
                "INSERT INTO campaign_identity(campaign_id, field, mode, column_name, value, manual, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (campaign_id, field, str(mode or ""), column_name, value,
                 1 if manual else 0, now()))
    else:
        sets, vals = [], []
        if mode is not None:
            sets.append("mode=?"); vals.append(str(mode or ""))
        if column_name is not None:
            sets.append("column_name=?"); vals.append(column_name)
        if value is not None:
            sets.append("value=?"); vals.append(value)
        if manual is not None:
            sets.append("manual=?"); vals.append(1 if manual else 0)
        if not sets:
            return dict(existing)
        sets.append("updated_at=?"); vals.append(now())
        with tx() as c:
            c.execute(f"UPDATE campaign_identity SET {','.join(sets)} WHERE campaign_id=? AND field=?",
                      vals + [campaign_id, field])
    return dict(one("SELECT * FROM campaign_identity WHERE campaign_id=? AND field=?",
                    (campaign_id, field)))


def replace_identity(campaign_id: int, rows: list[dict]) -> list[dict]:
    """Wholesale replace: set every given field, delete ones no longer present."""
    want = {str(r.get("field") or "").strip() for r in rows if str(r.get("field") or "").strip()}
    for r in rows:
        field = str(r.get("field") or "").strip()
        if not field:
            continue
        set_identity(campaign_id, field, mode=str(r.get("mode") or ""),
                     column_name=r.get("column_name", r.get("column")),
                     value=r.get("value"), manual=bool(r.get("manual")))
    for r in list_identity(campaign_id):
        if r["field"] not in want:
            with tx() as c:
                c.execute("DELETE FROM campaign_identity WHERE campaign_id=? AND field=?",
                          (campaign_id, r["field"]))
    return list_identity(campaign_id)


# --------------------------------------------------------------------------
# proxy pools
# --------------------------------------------------------------------------
PROXY_POOL_FIELDS = ("label", "file", "count", "live", "grade", "cost_per_ip",
                     "host_note", "notes")


def list_pools() -> list[dict]:
    return [dict(r) for r in q("SELECT * FROM proxy_pools ORDER BY slug")]


def get_pool(slug: str) -> dict | None:
    r = one("SELECT * FROM proxy_pools WHERE slug=?", (str(slug),))
    return dict(r) if r else None


def upsert_pool(slug: str, **fields: Any) -> dict:
    slug = str(slug).strip()
    if not slug:
        raise ValueError("pool slug is required")
    payload = {k: fields[k] for k in PROXY_POOL_FIELDS if k in fields}
    existing = get_pool(slug)
    ts = now()
    if existing is None:
        payload["slug"] = slug
        payload.setdefault("label", slug)
        cols = list(payload) + ["updated_at"]
        with tx() as c:
            c.execute(f"INSERT INTO proxy_pools({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                      list(payload.values()) + [ts])
    else:
        if not payload:
            return existing
        sets = [f"{k}=?" for k in payload]
        with tx() as c:
            c.execute(f"UPDATE proxy_pools SET {','.join(sets)}, updated_at=? WHERE slug=?",
                      list(payload.values()) + [ts, slug])
    return get_pool(slug)


def delete_pool(slug: str) -> bool:
    with tx() as c:
        cur = c.execute("DELETE FROM proxy_pools WHERE slug=?", (str(slug),))
    return cur.rowcount > 0


def campaigns_for_pool(slug: str) -> list[dict]:
    return [dict(r) for r in q("SELECT * FROM campaigns WHERE proxy_pool_slug=? ORDER BY name",
                               (str(slug),))]


def campaigns_for_pool_with_limit(slug: str) -> list[dict]:
    """Sharing campaigns with their schedule's `daily_limit` merged in.

    Capacity splitting weights by each campaign's requested daily volume, and
    `daily_limit` lives on the schedule, not the campaign row.
    """
    out = []
    for c in campaigns_for_pool(slug):
        sched = get_schedule(int(c["id"]))
        out.append({**c, "daily_limit": int(sched.get("daily_limit") or 0)})
    return out


def delete_var(campaign_id: int, token: str) -> bool:
    with tx() as c:
        cur = c.execute("DELETE FROM custom_vars WHERE campaign_id=? AND token=?",
                        (campaign_id, token))
    return bool(cur.rowcount)


def set_snippet(name: str, body: str, *, campaign_id: int | None = None) -> dict:
    with tx() as c:
        c.execute(
            "INSERT INTO snippets(campaign_id, name, body) VALUES (?,?,?) "
            "ON CONFLICT(campaign_id, name) DO UPDATE SET body=excluded.body",
            (campaign_id, name, body),
        )
    _bump_copy()
    r = one("SELECT * FROM snippets WHERE name=? AND campaign_id IS ?", (name, campaign_id))
    return dict(r) if r else {}


def list_snippets(campaign_id: int | None = None) -> list[dict]:
    return [dict(r) for r in q(
        "SELECT * FROM snippets WHERE campaign_id IS ? OR campaign_id IS NULL ORDER BY name",
        (campaign_id,))]


def delete_snippet(name: str, *, campaign_id: int | None = None) -> bool:
    with tx() as c:
        cur = c.execute("DELETE FROM snippets WHERE name=? AND campaign_id IS ?",
                        (name, campaign_id))
    _bump_copy()
    return bool(cur.rowcount)


# --------------------------------------------------------------------------
# leads
# --------------------------------------------------------------------------
def add_leads(campaign_id: int, rows: list[tuple[str, dict[str, str]]]) -> dict:
    """
    Insert (url, data) rows, deduped by row_hash within the campaign.

    Idempotent: re-importing the same file inserts nothing the second time.
    Returns {inserted, duplicates, skipped}.
    """
    inserted = duplicates = skipped = 0
    ts = now()
    with tx() as c:
        for url, data in rows:
            url = (url or "").strip()
            if not url:
                skipped += 1
                continue
            h = row_hash(url)
            # The A/B round-robin key: import order. New batches continue the
            # rotation from the current top (MAX+1), never reshuffling old leads.
            o = int(one("SELECT COALESCE(MAX(variation_ordinal), -1) + 1 AS n "
                        "FROM leads WHERE campaign_id=?", (campaign_id,))["n"])
            cur = c.execute(
                "INSERT OR IGNORE INTO leads(campaign_id, row_hash, url, domain, status, "
                "next_due_at, created_at, variation_ordinal) VALUES (?,?,?,?,'pending', ?, ?, ?)",
                (campaign_id, h, url, domain_key(url), ts, ts, o),
            )
            if cur.rowcount == 0:
                duplicates += 1
                continue
            lid = int(cur.lastrowid)
            for k, v in (data or {}).items():
                c.execute("INSERT OR REPLACE INTO lead_data(lead_id, key, value) VALUES (?,?,?)",
                          (lid, str(k), str(v if v is not None else "")))
            o += 1
            inserted += 1
    return {"inserted": inserted, "duplicates": duplicates, "skipped": skipped}


def get_lead(lead_id: int) -> dict | None:
    r = one("SELECT * FROM leads WHERE id=?", (lead_id,))
    return dict(r) if r else None


def _chunks(seq: list, size: int = 900):
    """Slice a list so an `IN (...)` clause never exceeds SQLite's param cap."""
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def delete_lead(lead_id: int) -> int:
    """
    Hard-remove a lead. `lead_data` and `send_logs` cascade off a gone lead, so
    per-lead lookups and analytics can't be skewed by its history.

    Returns the number of audit rows removed; -1 if the lead did not exist.
    """
    with tx() as c:
        cur = c.execute("SELECT campaign_id, status FROM leads WHERE id=?", (lead_id,))
        row = cur.fetchone()
        if row is None:
            return -1
        cur = c.execute("DELETE FROM lead_data WHERE lead_id=?", (lead_id,))
        cur = c.execute("DELETE FROM send_logs WHERE lead_id=?", (lead_id,))
        removed_logs = int(cur.rowcount)
        cur = c.execute("DELETE FROM leads WHERE id=?", (lead_id,))
    return removed_logs


def lead_ids_for(campaign_id: int, *, status: str | None = None,
                 search: str | None = None) -> list[int]:
    """Every lead id matching a filter (used by "select all matching filter").

    Same WHERE as the leads list endpoint, so the ids are exactly the rows the
    operator is looking at — just without the page limit. `search` is named so
    it does not shadow this module's own `q()` query helper.
    """
    where, params = "campaign_id=?", [campaign_id]
    if status:
        where += " AND status=?"
        params.append(status)
    if search:
        where += " AND (url LIKE ? OR status LIKE ?)"
        params += [f"%{search}%", f"%{search}%"]
    return [int(r["id"]) for r in q(f"SELECT id FROM leads WHERE {where}", params)]


def delete_leads_bulk(campaign_id: int, lead_ids: list[int]) -> tuple[int, list[int], bool]:
    """
    Remove several leads of one campaign atomically (single transaction, so a
    crash can never delete some and leave the others half-done).

    Only ids that actually belong to this campaign are deleted; the rest are
    returned as `missing` so the caller can report them. Returns
    (deleted_count, missing_ids, any_were_queued) — the caller uses the flag
    to rebuild the import buffer when needed, because a queued row is a file on
    disk that GSA would send if nobody pulls it out.
    """
    ids = [int(i) for i in lead_ids if i]
    found: dict[int, int] = {}
    queued = False
    for chunk in _chunks(ids):
        for r in q("SELECT id, campaign_id, status FROM leads WHERE id IN (%s)"
                   % ",".join("?" * len(chunk)), chunk):
            found[int(r["id"])] = int(r["campaign_id"])
            if int(r["campaign_id"]) == int(campaign_id) and r["status"] == "queued":
                queued = True
    valid = [lid for lid in ids if found.get(lid) == int(campaign_id)]
    missing = [lid for lid in ids if lid not in valid]
    if not valid:
        return 0, missing, False
    deleted = 0
    with tx() as c:
        for chunk in _chunks(valid):
            marks = ",".join("?" * len(chunk))
            c.execute(f"DELETE FROM lead_data WHERE lead_id IN ({marks})", chunk)
            c.execute(f"DELETE FROM send_logs WHERE lead_id IN ({marks})", chunk)
            cur = c.execute(f"DELETE FROM leads WHERE id IN ({marks})", chunk)
            deleted += int(cur.rowcount)
    return deleted, missing, queued


_LEAD_DATA_MEMO = threading.local()
_MEMO_GEN = 0   # bumped by close(): every thread's memo retires, like the conns


def _lead_data_memo() -> dict:
    m = getattr(_LEAD_DATA_MEMO, "memo", None)
    if m is None or getattr(_LEAD_DATA_MEMO, "gen", -1) != _MEMO_GEN:
        m = _LEAD_DATA_MEMO.memo = {}
        _LEAD_DATA_MEMO.gen = _MEMO_GEN
    return m


def lead_data(lead_id: int) -> dict[str, str]:
    """Per-lead custom fields, memoised per thread.

    One lead is rendered and its extra columns projected back to back, and its
    row does not change mid-send, so re-reading it is pure store traffic
    (11 us of SQLite per call, 3 calls per lead on the send path).
    :func:`set_lead_data` invalidates. Returns a copy, so a caller may mutate it.
    """
    lid = int(lead_id)
    memo = _lead_data_memo()
    hit = memo.get(lid)
    if hit is not None:
        return dict(hit)
    data = {r["key"]: r["value"]
            for r in q("SELECT key, value FROM lead_data WHERE lead_id=?", (lid,))}
    if len(memo) > 256:
        memo.clear()
    memo[lid] = data
    return dict(data)


def set_lead_data(lead_id: int, key: str, value: str) -> None:
    """Upsert one per-lead field (used by Lane B to persist sticky choices —
    the assigned sender identity and egress proxy — so a later bump/reply
    reuses them for continuity)."""
    with tx() as c:
        c.execute("INSERT OR REPLACE INTO lead_data(lead_id, key, value) VALUES (?,?,?)",
                  (int(lead_id), str(key), str(value if value is not None else "")))
    _lead_data_memo().pop(int(lead_id), None)


def find_lead(campaign_id: int, *, url: str | None = None, hash_: str | None = None,
              row_hash_value: str | None = None) -> dict | None:
    if hash_ or row_hash_value:
        r = one("SELECT * FROM leads WHERE campaign_id=? AND row_hash=?",
                (campaign_id, hash_ or row_hash_value))
        if r:
            return dict(r)
    if url:
        r = one("SELECT * FROM leads WHERE campaign_id=? AND row_hash=?",
                (campaign_id, row_hash(url)))
        if r:
            return dict(r)
        r = one("SELECT * FROM leads WHERE campaign_id=? AND lower(url)=lower(?)",
                (campaign_id, url.strip()))
        if r:
            return dict(r)
    return None


# The statuses a due-queue read may pick up: a fresh lead, or one handed back to
# 'retry' by crash recovery / backoff. Every other status is terminal for the
# current step. The HTTP lane's claim_batch and this read must agree, or a
# reclaimed lead is invisible to whichever path did not produce it.
DUE_STATUSES = ("pending", "retry")


def due_leads(campaign_id: int, *, limit: int, now_ts: float | None = None) -> list[dict]:
    ts = now_ts if now_ts is not None else now()
    marks = ",".join("?" * len(DUE_STATUSES))
    return [dict(r) for r in q(
        f"SELECT * FROM leads WHERE campaign_id=? AND status IN ({marks}) "
        "AND (next_due_at IS NULL OR next_due_at<=?) ORDER BY COALESCE(next_due_at, 0), id LIMIT ?",
        (campaign_id, *DUE_STATUSES, ts, int(limit)))]


def queued_count(campaign_id: int) -> int:
    r = one("SELECT COUNT(*) AS n FROM leads WHERE campaign_id=? AND status='queued'", (campaign_id,))
    return int(r["n"] if r else 0)


def set_lead_status(lead_id: int, status: str, *, current_step: int | None = None,
                    next_due_at: float | None = None, bump_attempts: bool = False,
                    last_send_at: float | None = None, note: str = "",
                    reason: str | None = None, claimed_at: float | None = None,
                    last_result: str | None = None, clear_due: bool = False,
                    fetch: bool = True) -> dict | None:
    """Update a lead's status. ``fetch=False`` skips the trailing re-read — every
    hot-path caller ignores the returned row, and that SELECT was half the store
    traffic per lead."""
    if status not in LEAD_STATUSES:
        raise ValueError(f"bad lead status {status!r}")
    sets = ["status=?"]
    vals: list[Any] = [status]
    if current_step is not None:
        sets.append("current_step=?")
        vals.append(int(current_step))
    if next_due_at is not None:
        sets.append("next_due_at=?")
        vals.append(float(next_due_at))
    elif clear_due:
        sets.append("next_due_at=NULL")
    if bump_attempts:
        sets.append("attempts=attempts+1")
    if last_send_at is not None:
        sets.append("last_send_at=?")
        vals.append(float(last_send_at))
    if reason is not None:
        sets.append("reason=?")
        vals.append(str(reason))
    if claimed_at is not None:
        sets.append("claimed_at=?")
        vals.append(float(claimed_at))
    if last_result is not None:
        sets.append("last_result=?")
        vals.append(str(last_result))
    # ``note`` has no column of its own (leads cols end at ``last_result``): it was
    # being silently dropped by every caller. Persist it into the free-text
    # ``last_result`` bucket so the typed sub-reason actually reaches the DB/UI.
    if note and last_result is None:
        sets.append("last_result=?")
        vals.append(str(note))
    with tx() as c:
        c.execute(f"UPDATE leads SET {','.join(sets)} WHERE id=?", vals + [lead_id])
    return get_lead(lead_id) if fetch else None


def lead_counters(campaign_id: int) -> dict[str, int]:
    out = {s: 0 for s in LEAD_STATUSES}
    for r in q("SELECT status, COUNT(*) AS n FROM leads WHERE campaign_id=? GROUP BY status",
               (campaign_id,)):
        out[r["status"]] = int(r["n"])
    out["total"] = sum(out[s] for s in LEAD_STATUSES)
    return out


def outcome_breakdown(campaign_id: int) -> dict:
    """Per-lead outcome histogram for the campaign view, so failures are not a
    single opaque number and nothing sits hidden in 'retry'/'in_flight'.

    Only the LATEST send_log row per lead counts (retries would otherwise inflate
    a bucket). Buckets are the operator-facing taxonomy; the raw result codes are
    collapsed into the same groups the UI labels use.
    """
    rows = q("""
        SELECT l.status AS status, s.result_code AS code, s.detail AS detail, COUNT(*) AS n
        FROM leads l
        LEFT JOIN send_logs s ON s.id = (SELECT MAX(id) FROM send_logs WHERE lead_id=l.id)
        WHERE l.campaign_id=?
        GROUP BY l.status, s.result_code, s.detail""", (campaign_id,))
    buckets: dict[str, int] = {
        "sent": 0, "unconfirmed": 0, "failed": 0, "retrying": 0, "in_flight": 0,
        "skipped": 0, "pending": 0, "reasons": {},
    }
    for r in rows:
        n = int(r["n"] or 0)
        status = (r["status"] or "").lower()
        code = (r["code"] or "").lower()
        detail = (r["detail"] or "").lower()
        if status == "sent" or code == "success_confirmed":
            buckets["sent"] += n
            continue
        if status == "unconfirmed" or code == "unconfirmed":
            buckets["unconfirmed"] += n
            buckets["reasons"]["http200_unconfirmed"] = \
                buckets["reasons"].get("http200_unconfirmed", 0) + n
            continue
        if status in ("pending", "queued"):
            buckets["pending"] += n
            continue
        if status == "in_flight":
            buckets["in_flight"] += n
            continue
        if status == "retry":
            buckets["retrying"] += n
            continue
        if status in ("skipped", "filtered") or code == "filtered":
            buckets["skipped"] += n
            continue
        # failed (terminal) — bucket by the typed reason. New rows carry the typed
        # class directly on result_code (task B); old rows fall back to a detail
        # grep mirroring TYPED_REASONS.md so the historical 6,795 still buckets.
        if code in _TYPED_RESULT_CODES:
            key = code
        elif "fetch http 403" in detail:
            key = "fetch_403"
        elif "403" in detail or "429" in detail:
            key = "waf_403"
        elif "404" in detail:
            key = "http_404"
        elif "405" in detail:
            key = "endpoint_404"
        elif "400" in detail or "ok=false" in detail or "validation_failed" in detail \
                or "status=error" in detail or "reject marker" in detail:
            key = "validation_reject"
        elif "422" in detail:
            key = "http_422"
        elif "status=spam" in detail or "mail_failed" in detail:
            key = "json_reject"
        elif "401" in detail or "419" in detail or "423" in detail:
            key = "contract_401"
        elif "captcha" in detail or "recaptcha" in detail or "turnstile" in detail:
            key = "captcha"
        elif "no matching form" in detail or code == "field_not_found":
            key = "no_form"
        elif "no confirmation" in detail:
            key = "no_confirmation"
        elif "timeout" in detail:
            key = "timeout"
        elif any(s in detail for s in ("500", "502", "503", "504", "submit failed", "fetch failed")):
            key = "transient_5xx"
        elif code in ("captcha_unsolved", "captcha_solved_then_rejected", "blocked_waf",
                      "field_not_found", "silent_drop", "timeout", "proxy_dead"):
            key = code
        else:
            key = "other"
        buckets["failed"] += n
        buckets["reasons"][key] = buckets["reasons"].get(key, 0) + n
    return buckets


# The typed failure classes (task B) that may appear as a row's result_code. The
# router + dashboard treat these as first-class; `_TYPED_RESULT_CODES` mirrors the
# frozen map in reference_test/TYPED-REASONS.md (never includes sent/unconfirmed).
_TYPED_RESULT_CODES = frozenset({
    "no_form", "dead_domain", "waf_403", "fetch_403", "endpoint_404",
    "validation_reject", "json_reject", "http_422", "contract_401",
    "transient_5xx", "captcha", "other",
})


def next_step(campaign_id: int, current_order: int) -> dict | None:
    r = one("SELECT * FROM sequence_steps WHERE campaign_id=? AND enabled=1 AND order_idx>? "
            "ORDER BY order_idx LIMIT 1", (campaign_id, int(current_order)))
    return dict(r) if r else None


def first_step(campaign_id: int) -> dict | None:
    r = one("SELECT * FROM sequence_steps WHERE campaign_id=? AND enabled=1 ORDER BY order_idx LIMIT 1",
            (campaign_id,))
    return dict(r) if r else None


# --------------------------------------------------------------------------
# send logs
# --------------------------------------------------------------------------
def log_queue(campaign_id: int, lead_id: int, *, step_id: int | None, variation_id: int | None,
              subject: str, body: str, raw_line: str) -> int:
    with tx() as c:
        cur = c.execute(
            "INSERT INTO send_logs(campaign_id, lead_id, step_id, variation_id, rendered_subject, "
            "rendered_body, raw_line, result_code, queued_at) VALUES (?,?,?,?,?,?,?, 'queued', ?)",
            (campaign_id, lead_id, step_id, variation_id, subject, body, raw_line, now()),
        )
        return int(cur.lastrowid)


def log_for_lead(campaign_id: int, lead_id: int, *, queued_only: bool = True) -> dict | None:
    sql = "SELECT * FROM send_logs WHERE campaign_id=? AND lead_id=?"
    if queued_only:
        sql += " AND result_code='queued'"
    sql += " ORDER BY id DESC LIMIT 1"
    r = one(sql, (campaign_id, lead_id))
    return dict(r) if r else None


def pending_queue_logs(campaign_id: int) -> list[dict]:
    """Queued rows, in the order they were written — used to rebuild the buffer."""
    return [dict(r) for r in q(
        "SELECT * FROM send_logs WHERE campaign_id=? AND result_code='queued' ORDER BY id",
        (campaign_id,))]


def confirm_log(log_id: int, result_code: str, *, detail: str | None = None,
                ts: float | None = None, proof_ref: str | None = None,
                confirm_detail: str | None = None) -> None:
    if result_code not in RESULT_CODES:
        result_code = "failed_unknown"
    with tx() as c:
        c.execute(
            "UPDATE send_logs SET result_code=?, detail=?, confirmed_at=?, "
            "proof_ref=COALESCE(?, proof_ref), confirm_detail=COALESCE(?, confirm_detail) "
            "WHERE id=?",
            (result_code, detail, ts if ts is not None else now(),
             proof_ref, confirm_detail, log_id),
        )


def log_totals(campaign_id: int, *, since: float | None = None,
               until: float | None = None) -> dict[str, int]:
    sql = "SELECT result_code, COUNT(*) AS n FROM send_logs WHERE campaign_id=?"
    params: list[Any] = [campaign_id]
    if since is not None:
        sql += " AND queued_at>=?"
        params.append(since)
    if until is not None:
        sql += " AND queued_at<?"
        params.append(until)
    sql += " GROUP BY result_code"
    out: dict[str, int] = {}
    for r in q(sql, params):
        out[r["result_code"]] = int(r["n"])
    out["total"] = sum(out.values())
    return out


def recent_logs(campaign_id: int | None = None, *, limit: int = 50) -> list[dict]:
    if campaign_id is None:
        rows = q("SELECT * FROM send_logs ORDER BY id DESC LIMIT ?", (limit,))
    else:
        rows = q("SELECT * FROM send_logs WHERE campaign_id=? ORDER BY id DESC LIMIT ?",
                 (campaign_id, limit))
    return [dict(r) for r in rows]


def recent_events(limit: int = 50, campaign_id: int | None = None) -> list[dict]:
    if campaign_id is None:
        rows = q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
    else:
        rows = q("SELECT * FROM events WHERE campaign_id=? ORDER BY id DESC LIMIT ?",
                 (campaign_id, limit))
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------
# global blocklist
# --------------------------------------------------------------------------
def blocklist_set() -> set[str]:
    """Every blocklisted site key, as a set (chunked so a huge list is fine)."""
    out: set[str] = set()
    for chunk in _chunks([r["domain"] for r in q("SELECT domain FROM blocklist")]):
        out.update(chunk)
    return out


def add_to_blocklist(url: str, note: str = "") -> dict | None:
    """
    Block a site. Matches on the site key, so a bare domain, a full URL or a
    ``www`` variant all resolve to the same row. Idempotent: re-adding an
    already-blocked site keeps the original ``created_at`` and never
    duplicates the row. Returns the stored row, or ``None`` when the input is
    not a usable URL/hostname.
    """
    d = domain_key(url)
    if not d:
        return None
    with tx() as c:
        c.execute(
            "INSERT INTO blocklist(domain, url, note, created_at) VALUES (?,?,?,?) "
            "ON CONFLICT(domain) DO UPDATE SET note=CASE WHEN excluded.note<>'' "
            "THEN excluded.note ELSE blocklist.note END",
            (d, (url or "").strip(), (note or "").strip(), now()),
        )
    r = one("SELECT * FROM blocklist WHERE domain=?", (d,))
    return dict(r) if r else None


def remove_from_blocklist(domain: str) -> bool:
    d = domain_key(domain)
    if not d:
        return False
    with tx() as c:
        cur = c.execute("DELETE FROM blocklist WHERE domain=?", (d,))
    return bool(cur.rowcount)


def list_blocklist() -> list[dict]:
    return [dict(r) for r in q("SELECT * FROM blocklist ORDER BY created_at DESC")]


# --------------------------------------------------------------------------
# cross-campaign lookups (import exclusions, matched on the site key)
# --------------------------------------------------------------------------
def domain_exists_in_other_campaign(campaign_id: int, domain: str) -> bool:
    """True when some lead in a DIFFERENT campaign already carries this site."""
    if not domain:
        return False
    return one("SELECT 1 FROM leads WHERE domain=? AND campaign_id<>? LIMIT 1",
               (domain, campaign_id)) is not None


def has_been_sent(domain: str) -> bool:
    """
    True when this site already received a pitch anywhere in the workspace: a
    lead of that key reached terminal ``sent`` status someplace, or a confirmed
    send log exists for it. Option A — only a *successful* contact counts; a
    captcha rejection or a "no form" retry is still fair game in another run.
    """
    if not domain:
        return False
    if one("SELECT 1 FROM leads WHERE domain=? AND status='sent' LIMIT 1",
           (domain,)) is not None:
        return True
    # A lead already terminal-sent under a pre-backfill url is a weaker signal,
    # so fall back to the confirmed send log, which is the real proof of contact.
    return one(
        "SELECT 1 FROM send_logs l JOIN leads l2 ON l2.id=l.lead_id "
        "WHERE l2.domain=? AND l.result_code='success_confirmed' LIMIT 1",
        (domain,)) is not None


def sent_domain_set() -> set[str]:
    """
    Every site key already pitched successfully in this workspace, built in one
    pass. Same definition as :func:`has_been_sent` — terminal ``sent`` leads
    plus confirmed send logs. Batch form for import filters, so a 1,000-row
    upload is a couple of indexed queries instead of a thousand.
    """
    out = {r["domain"] for r in q("SELECT DISTINCT domain FROM leads WHERE status='sent' AND domain<>''")}
    out |= {r["d"] for r in q(
        "SELECT DISTINCT l2.domain AS d FROM send_logs l "
        "JOIN leads l2 ON l2.id=l.lead_id "
        "WHERE l.result_code='success_confirmed' AND l2.domain<>''")}
    return out


def other_campaign_domain_set(campaign_id: int) -> set[str]:
    """Every site key that is a lead on a campaign other than ``campaign_id``."""
    return {r["domain"] for r in q(
        "SELECT DISTINCT domain FROM leads WHERE domain<>'' AND campaign_id<>?",
        (campaign_id,))}


# --------------------------------------------------------------------------
# stats
# --------------------------------------------------------------------------
def campaign_stats(campaign_id: int, *, since: float | None = None) -> dict:
    counters = lead_counters(campaign_id)
    totals = log_totals(campaign_id, since=since)
    attempts = sum(v for k, v in totals.items() if k != "total")
    delivered = totals.get("success_confirmed", 0)
    per_step = [
        dict(r) for r in q(
            "SELECT s.order_idx, s.name, "
            "SUM(CASE WHEN l.result_code='success_confirmed' THEN 1 ELSE 0 END) AS sent, "
            "COUNT(l.id) AS attempts "
            "FROM send_logs l JOIN sequence_steps s ON s.id=l.step_id "
            "WHERE l.campaign_id=? AND l.result_code<>'queued' GROUP BY s.id ORDER BY s.order_idx",
            (campaign_id,),
        )
    ]
    return {
        "campaign_id": campaign_id,
        "leads": counters,
        "results": totals,
        "attempts": attempts,
        "delivered": delivered,
        "success_rate": round(delivered / attempts, 4) if attempts else None,
        "per_step": per_step,
    }


def overall_stats(*, per_campaign: bool = True) -> dict:
    totals: dict[str, int] = {}
    for r in q("SELECT result_code, COUNT(*) AS n FROM send_logs GROUP BY result_code"):
        totals[r["result_code"]] = int(r["n"])
    attempts = sum(v for k, v in totals.items() if k != "total")
    delivered = totals.get("success_confirmed", 0)
    out: dict[str, Any] = {
        "results": totals,
        "attempts": attempts,
        "delivered": delivered,
        "success_rate": round(delivered / attempts, 4) if attempts else None,
        "leads": {},
    }
    for r in q("SELECT status, COUNT(*) AS n FROM leads GROUP BY status"):
        out["leads"][r["status"]] = int(r["n"])
    if per_campaign:
        out["campaigns"] = [
            {"id": c["id"], "name": c["name"], "status": c["status"],
             **campaign_stats(c["id"])["leads"]}
            for c in list_campaigns()
        ]
    return out
