"""
Thin SQLite layer.

All pipeline state lives in the `authors` table.  Every stage
reads the status columns it cares about and writes only its own.
The `exported` table is export's history of the addresses it has listed.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Generator

from .config import DB_PATH

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 5
_V3 = 3
_V4 = 4
_V2 = 2   # below this a database is migrated by rebuild_runs and backed up first


# Columns added after the first release; init_db adds any an old database lacks.
_ADDED_COLUMNS = {
    "batch_id": "INTEGER",
    "author_emails": "TEXT",
    "rep_emails": "TEXT",
    "check_emails": "TEXT",
    "page_status": "TEXT",
    "contact_page_url": "TEXT",
    "email_pages": "TEXT",
    "rescanned": "INTEGER DEFAULT 0",
    "source_award": "TEXT",
    "source_url": "TEXT",
    "contact_links": "TEXT",
    "crawl_error": "TEXT",
    "crawled_at": "TEXT",   # set by a successful crawl only (crawl._mark_crawled)
}


# The hosted app works on a throwaway database per person and job (web/workspace.py).
# A context variable, so requests and jobs running at once never see each other's.
_PATH: ContextVar[Path | None] = ContextVar("db_path", default=None)


def db_path() -> Path:
    """The database in use: the one `using` named, else DB_PATH."""
    return _PATH.get() or DB_PATH


@contextmanager
def using(path) -> Generator[None, None, None]:
    """Everything in this context (and tasks started in it) works on `path`.
    A thread does not inherit it unless given the context."""
    token = _PATH.set(Path(path))
    try:
        yield
    finally:
        _PATH.reset(token)


@contextmanager
def get_conn() -> Generator[sqlite3.Connection, None, None]:
    """
    Yield a WAL-mode connection that auto-commits on clean exit
    and rolls back on exception.
    """
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # safe for repeated opens
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Create schema if it doesn't exist.  Safe to call on every startup."""
    backup_before_migration()
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS authors (
                url              TEXT PRIMARY KEY,

                -- crawl stage
                crawl_status     TEXT NOT NULL DEFAULT 'pending',
                markdown         TEXT,
                crawl_error      TEXT,

                -- analyze stage
                analyze_status   TEXT NOT NULL DEFAULT 'pending',
                analyze_error    TEXT,
                emails           TEXT,   -- legacy (pre-Haiku model), no longer written
                author_emails    TEXT,   -- semicolon-separated; safe to bulk-send
                rep_emails       TEXT,   -- agent / publicist / booking; safe to bulk-send
                check_emails     TEXT,   -- not verified or not clearly the author's; by hand
                contact_links    TEXT,   -- semicolon-separated
                page_status      TEXT,   -- model's verdict on the page (ok, blocked, ...)
                contact_page_url TEXT,   -- unread contact page the site links to
                email_pages      TEXT,   -- pages the emails were found on; semicolon-separated
                rescanned        INTEGER DEFAULT 0,

                -- ingestion batch: stamped by ingest, scopes export to a single run
                batch_id         INTEGER,

                -- provenance: where the input file got the URL (latest file wins)
                source_award     TEXT,   -- host of source_url, else the CSV file's name
                source_url       TEXT,   -- page the URL was scraped from (CSV column 2)

                created_at       TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        # Kept by a plain `reset`: what was mailed stays mailed.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS exported (
                address           TEXT PRIMARY KEY,  -- lowercased
                batch_id          INTEGER,           -- batch that first exported it
                first_exported_at TEXT
            )
        """)
        # Migrate older databases: add any missing column, and fold pre-batch rows
        # into batch 0 so the first new ingest becomes batch 1+ and export can scope.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(authors)")}
        for name, decl in _ADDED_COLUMNS.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE authors ADD COLUMN {name} {decl}")
        conn.execute("UPDATE authors SET batch_id = 0 WHERE batch_id IS NULL")
        # Indexes on status columns so stage queries stay fast at 6k rows.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_crawl_status
            ON authors (crawl_status)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_analyze_status
            ON authors (analyze_status)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_batch_id
            ON authors (batch_id)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                file_name     TEXT,              -- the input file's name
                name          TEXT,              -- what the user called the run; NULL: file_name
                batch_id      INTEGER,           -- set once ingest has stamped the rows
                state         TEXT NOT NULL DEFAULT 'running',  -- running, finished, stopped, failed
                started_at    TEXT NOT NULL DEFAULT (datetime('now')),
                ended_at      TEXT,
                sites         INTEGER,
                counts        TEXT,              -- JSON: export status -> number of rows
                input_tokens  INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cost          REAL NOT NULL DEFAULT 0,   -- US dollars
                csv_path      TEXT,
                error         TEXT
            )
        """)
        if "name" not in {r["name"] for r in conn.execute("PRAGMA table_info(runs)")}:
            conn.execute("ALTER TABLE runs ADD COLUMN name TEXT")
    _migrate()
    with get_conn() as conn:   # added after PR 3.1 shipped v4 without it
        _ensure_column(conn, "collections", "job", "TEXT")
    reconcile_snapshots()


# ── Schema versions ───────────────────────────────────────────────────────────
# PRAGMA user_version: 0 for a database made before schema v2 (or a new file),
# 2 after the v2 step of _migrate, 3 after the v3 step, 4 after the v4 step and 5 after the v5 step (v3 to v5 only add new, empty tables). Older code ignores the version and keeps working on a
# v2 database: nothing it uses was renamed or dropped.

_V2_TABLES = (
    """CREATE TABLE IF NOT EXISTS site_results (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        url             TEXT NOT NULL,             -- authors.url, exactly
        created_at      TEXT NOT NULL DEFAULT (datetime('now')),
        crawled_at      TEXT,                      -- authors.crawled_at at analysis time; NULL if legacy
        analyzed_at     TEXT,                      -- when this analysis finished; NULL if legacy
        legacy          INTEGER NOT NULL DEFAULT 0,
        author_emails   TEXT, rep_emails TEXT, check_emails TEXT, contact_links TEXT,
        page_status     TEXT, contact_page_url TEXT, email_pages TEXT,
        email_sources   TEXT,                      -- JSON {address: page url}; NULL if legacy
        crawl_note      TEXT,                      -- authors.crawl_error at analysis time
        input_tokens    INTEGER, output_tokens INTEGER
    )""",
    "CREATE INDEX IF NOT EXISTS site_results_by_url ON site_results(url, id)",
    """CREATE TABLE IF NOT EXISTS run_sites (
        run_id               INTEGER NOT NULL,
        url                  TEXT NOT NULL,        -- authors.url, exactly
        position             INTEGER NOT NULL,     -- order in the list, from 0
        result_id            INTEGER,              -- pinned site_results.id; NULL = none yet
        refresh_requested_at TEXT,
        refresh_error        TEXT,
        PRIMARY KEY (run_id, url)
    )""",
    """CREATE TABLE IF NOT EXISTS run_sources (
        run_id       INTEGER NOT NULL,
        url          TEXT NOT NULL,
        source_url   TEXT NOT NULL DEFAULT '',
        source_award TEXT NOT NULL DEFAULT '',
        award_id     TEXT NOT NULL DEFAULT '',     -- empty until phase 3
        edition      TEXT NOT NULL DEFAULT '',     -- empty until phase 3
        position     INTEGER NOT NULL,             -- order within the site, from 0
        PRIMARY KEY (run_id, url, source_url, source_award, award_id, edition)
    )""",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)

# Schema v3: additive. Older code ignores these tables.
_V3_TABLES = (
    """CREATE TABLE IF NOT EXISTS run_exclusions (
        run_id      INTEGER NOT NULL,
        address     TEXT NOT NULL,                 -- lowercase
        excluded_at TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (run_id, address)
    )""",
    """CREATE TABLE IF NOT EXISTS domain_checks (
        domain     TEXT PRIMARY KEY,
        problem    TEXT NOT NULL,                  -- '' = takes mail, else mail._problem's reason
        checked_at TEXT NOT NULL DEFAULT (datetime('now'))
    )""",
    """CREATE TABLE IF NOT EXISTS export_events (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id     INTEGER NOT NULL,
        path       TEXT NOT NULL,                  -- the mailing list written
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        status     TEXT NOT NULL DEFAULT 'pending' -- pending, done
    )""",
    """CREATE TABLE IF NOT EXISTS export_recipients (
        event_id INTEGER NOT NULL,
        address  TEXT NOT NULL,                    -- lowercase
        type     TEXT,
        site_url TEXT,
        PRIMARY KEY (event_id, address)
    )""",
)

# Schema v4: additive. The award library's collection history (PR 3.1; PR 3.2 writes it).
_V4_TABLES = (
    """CREATE TABLE IF NOT EXISTS collections (
        id           INTEGER PRIMARY KEY,
        award_id     TEXT NOT NULL,
        edition_key  TEXT NOT NULL,
        started_at   TEXT,                         -- ISO text
        finished_at  TEXT,
        state        TEXT NOT NULL,                -- running, complete, partial, failed, stopped
        sample       INTEGER NOT NULL DEFAULT 0,
        sites        INTEGER,                      -- unique sites collected
        error        TEXT,
        job          TEXT                          -- one collect click: the editions it ran share it
    )""",
    "CREATE INDEX IF NOT EXISTS collections_by_award ON collections(award_id, edition_key)",
    """CREATE TABLE IF NOT EXISTS collection_sites (
        collection_id INTEGER NOT NULL,
        url           TEXT NOT NULL,
        source_url    TEXT NOT NULL DEFAULT '',
        position      INTEGER NOT NULL,
        PRIMARY KEY (collection_id, url, source_url)
    )""",
)

# Schema v5: additive. What the app knows about an award it made itself (PR 3.3), kept out of the award
# file, which is shared as it is.
_V5_TABLES = (
    """CREATE TABLE IF NOT EXISTS award_meta (
        award_id             TEXT PRIMARY KEY,
        created_at           TEXT,
        discovered_from      TEXT,                 -- the page the user gave
        discovery_cost       REAL,                 -- US dollars, Claude's part of finding the rule
        discovery_tokens_in  INTEGER,
        discovery_tokens_out INTEGER
    )""",
)


def backup_db(suffix: str = "") -> Path:
    """Copy the database with SQLite's backup API, which includes WAL contents.
    The copy goes to backups/pipeline-<time><suffix>.db beside the database."""
    backup_dir = db_path().parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / ".gitignore").write_text("*\n")  # keep backups out of git
    target = backup_dir / f"pipeline-{datetime.now():%Y%m%d-%H%M%S-%f}{suffix}.db"
    source = sqlite3.connect(db_path())
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    return target


def _holds_rows() -> bool:
    """True if the database file below schema v2 has any row in authors or runs."""
    conn = sqlite3.connect(db_path())
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= _V2:
            return False
        for table in ("authors", "runs"):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                            (table,)).fetchone() and conn.execute(f"SELECT 1 FROM {table}").fetchone():
                return True
        return False
    finally:
        conn.close()


def backup_before_migration() -> Path | None:
    """Called first thing in init_db: the database as it was, if it is old and not empty."""
    if db_path().exists() and _holds_rows():
        return backup_db("-before-v2")
    return None


def _ensure_column(conn: sqlite3.Connection, table: str, name: str, decl: str) -> None:
    if name not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def _migrate() -> None:
    """Bring the schema to the current version. A fresh file gets it directly.
    Runs on its own connection in one transaction; if anything fails nothing
    changes (the backup stays) and the error is raised."""
    conn = sqlite3.connect(db_path(), isolation_level=None, timeout=30)
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Another process may have migrated while this one waited for the lock.
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= SCHEMA_VERSION:
                conn.execute("ROLLBACK")
                return
            if version < _V2:
                _ensure_column(conn, "authors", "crawled_at", "TEXT")
                _ensure_column(conn, "runs", "history_note", "TEXT")
                for statement in _V2_TABLES:
                    conn.execute(statement)
                _insert_legacy_snapshots(conn)
                from .rebuild import rebuild_runs
                rebuild_runs(conn)
            if version < _V3:
                for statement in _V3_TABLES:
                    conn.execute(statement)
            if version < _V4:
                for statement in _V4_TABLES:
                    conn.execute(statement)
            for statement in _V5_TABLES:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


_SNAPSHOT_COLUMNS = ("author_emails", "rep_emails", "check_emails", "contact_links",
                     "page_status", "contact_page_url", "email_pages")


def _insert_legacy_snapshots(conn: sqlite3.Connection) -> int:
    """One statement: a legacy snapshot for every analyzed row that has none, or
    whose latest one differs (older code wrote it). Returns how many."""
    differs = " OR ".join(f"s.{c} IS NOT a.{c}" for c in _SNAPSHOT_COLUMNS)
    return conn.execute(
        f"""INSERT INTO site_results (url, legacy, {', '.join(_SNAPSHOT_COLUMNS)}, crawl_note)
            SELECT a.url, 1, {', '.join('a.' + c for c in _SNAPSHOT_COLUMNS)}, a.crawl_error
            FROM authors a
            LEFT JOIN site_results s
                   ON s.id = (SELECT MAX(id) FROM site_results WHERE url = a.url)
            WHERE a.analyze_status = 'done' AND a.author_emails IS NOT NULL
              AND (s.id IS NULL OR {differs})"""
    ).rowcount


def reconcile_snapshots() -> int:
    """Every init_db: a done row the snapshots don't show gets a legacy one. This
    covers the first migration and any return from older code, which writes
    results to `authors` only."""
    with get_conn() as conn:
        return _insert_legacy_snapshots(conn)


# The run's sites that still need work: unpinned, or with a refresh request. A
# pinned site shows its snapshot whatever its `authors` row says (another run may
# be refreshing it), so this run must not spend the browser or the model on it.
WORK_SITES = "SELECT url FROM run_sites WHERE run_id = ? AND (result_id IS NULL OR refresh_requested_at IS NOT NULL)"


# Which rows rescan() may fetch a contact page for. One definition: runstate.has_work
# uses it too, to know whether a run still needs the browser and the model. Here, so
# that code without the crawler's dependencies can read it.
RESCAN_CANDIDATE = """crawl_status = 'crawled' AND analyze_status = 'done'
                 AND rescanned = 0 AND page_status = 'contact_page_missing'
                 AND COALESCE(contact_page_url, '') != ''
                 AND COALESCE(author_emails, '') = ''
                 AND COALESCE(rep_emails, '') = ''
                 AND COALESCE(check_emails, '') = ''"""


def scope(run_id: int | None = None, batch_id: int | None = None) -> tuple[str, tuple]:
    """A condition to append to a WHERE on `authors` that already has one: the
    run's sites that need work (they win), else the batch, else nothing (every
    row, as the CLI)."""
    if run_id is not None:
        return f" AND url IN ({WORK_SITES})", (run_id,)
    if batch_id is not None:
        return " AND batch_id = ?", (batch_id,)
    return "", ()


# ── Settings ──────────────────────────────────────────────────────────────────

def get_setting(key: str, default: str | None = None) -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value) -> None:
    with get_conn() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


# ── Runs ──────────────────────────────────────────────────────────────────────

_RUN_COLUMNS = {"batch_id", "history_note", "state", "ended_at", "sites", "counts", "input_tokens",
                "output_tokens", "cost", "csv_path", "error", "name"}


def create_run(file_name: str | None) -> int:
    with get_conn() as conn:
        return conn.execute("INSERT INTO runs (file_name) VALUES (?)", (file_name,)).lastrowid


def update_run(run_id: int, **fields) -> None:
    unknown = set(fields) - _RUN_COLUMNS
    if unknown:
        raise ValueError(f"unknown run column(s): {', '.join(sorted(unknown))}")
    if fields:
        with get_conn() as conn:
            conn.execute(
                f"UPDATE runs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                (*fields.values(), run_id),
            )


def get_run(run_id: int) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def list_runs() -> list[sqlite3.Row]:
    """Newest first."""
    with get_conn() as conn:
        return conn.execute("SELECT * FROM runs ORDER BY id DESC").fetchall()


def stop_orphaned_collections() -> int:
    """Mark collections still 'running' as 'stopped' (the app was closed or crashed mid-edition).
    For app start, next to stop_orphaned_runs."""
    with get_conn() as conn:
        return conn.execute(
            "UPDATE collections SET state = 'stopped', finished_at = strftime('%Y-%m-%dT%H:%M:%S', 'now') "
            "WHERE state = 'running'").rowcount


def stop_orphaned_runs() -> int:
    """Mark runs still 'running' as 'stopped' so they can be resumed. Call it when
    the app starts, after a crash. Not part of init_db: a terminal command may be
    running right now and init_db runs at the start of each one."""
    with get_conn() as conn:
        return conn.execute(
            "UPDATE runs SET state = 'stopped', ended_at = datetime('now') WHERE state = 'running'"
        ).rowcount
