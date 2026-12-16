"""
Thin SQLite layer.

All pipeline state lives in the `authors` table.  Every stage
reads the status columns it cares about and writes only its own.
The `exported` table is export's history of the addresses it has listed.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Generator

from .config import DB_PATH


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
}


@contextmanager
def get_conn() -> Generator[sqlite3.Connection, None, None]:
    """
    Yield a WAL-mode connection that auto-commits on clean exit
    and rolls back on exception.
    """
    conn = sqlite3.connect(DB_PATH)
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


# ── Runs ──────────────────────────────────────────────────────────────────────

_RUN_COLUMNS = {"batch_id", "state", "ended_at", "sites", "counts", "input_tokens",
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


def stop_orphaned_runs() -> int:
    """Mark runs still 'running' as 'stopped' so they can be resumed. Call it when
    the app starts, after a crash. Not part of init_db: a terminal command may be
    running right now and init_db runs at the start of each one."""
    with get_conn() as conn:
        return conn.execute(
            "UPDATE runs SET state = 'stopped', ended_at = datetime('now') WHERE state = 'running'"
        ).rowcount
