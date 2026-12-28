"""After the database is put back to an earlier moment, bring the shared
do-not-email list and the export fingerprints forward again, from the terminal.

    OLD_DATABASE_URL=... MIGRATE_DATABASE_URL=... python3 -m author_crawler.web.catch_up [--dry-run]

OLD_DATABASE_URL is the state from before the restore, and is only read.
MIGRATE_DATABASE_URL is the database in use now. Both are the owner's.

What OLD has and the current database lacks is added. Nothing is ever removed: an
entry somebody took off the list after the restored moment comes back too. Only
numbers are printed, and it is safe to run again.
"""

from __future__ import annotations

import os
import sys

import psycopg
from psycopg.conninfo import conninfo_to_dict

from .blocks import LOCK

CHUNK = 10_000  # add_digests takes at most 50,000 at once
_TABLES = ("app.users", "app.blocks", "app.block_changes", "app.export_digests")


class CatchUpError(RuntimeError):
    """Something that can't be done, in words for the terminal."""


def _check(conn: psycopg.Connection, which: str) -> None:
    # Without this, row security shows no rows, which would read as nothing missing.
    sees_all = conn.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone()
    if not sees_all[0]:
        raise CatchUpError(f"The login for the {which} database can't see every row (no BYPASSRLS). "
                           "Use the database owner's.")
    for table in _TABLES:
        if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is None:
            raise CatchUpError(f"The {which} database has no table {table}.")


def _read(conn: psycopg.Connection) -> tuple[set[str], set[bytes]]:
    return ({row[0] for row in conn.execute("SELECT entry FROM app.blocks")},
            {bytes(row[0]) for row in conn.execute("SELECT digest FROM app.export_digests")})


def catch_up(old_conn: psycopg.Connection, new_conn: psycopg.Connection, dry_run: bool = False) -> dict:
    """{"entries", "digests"}: how many were missing and, unless dry_run, are now added.
    Both connections: autocommit, default rows. All is added or nothing."""
    with old_conn.transaction():
        old_conn.execute("SET TRANSACTION READ ONLY")
        _check(old_conn, "old")
        old_entries, old_digests = _read(old_conn)
    with new_conn.transaction():
        _check(new_conn, "current")
        if not dry_run:
            new_conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        entries, digests = _read(new_conn)
        entries, digests = sorted(old_entries - entries), sorted(old_digests - digests)
        if not dry_run and (entries or digests):
            person = new_conn.execute(
                "SELECT id FROM app.users WHERE active ORDER BY created_at, id LIMIT 1").fetchone()
            if person is None:
                raise CatchUpError("The current database has no active person to add these as. "
                                   "Add one with web.people first.")
            new_conn.execute("SELECT set_config('app.user_id', %s, true)", (str(person[0]),))
            for start in range(0, len(entries), CHUNK):
                new_conn.execute("SELECT app.change_blocks(%s::text[], '{}'::text[])",
                                 (entries[start:start + CHUNK],))
            for start in range(0, len(digests), CHUNK):
                new_conn.execute("SELECT app.add_digests(%s::bytea[])", (digests[start:start + CHUNK],))
    return {"entries": len(entries), "digests": len(digests)}


def _where(url: str) -> tuple:
    """Which database a URL points at, pooled or not."""
    parts = conninfo_to_dict(url)
    host, dot, rest = str(parts.get("host", "")).lower().partition(".")
    return host.removesuffix("-pooler") + dot + rest, str(parts.get("port") or 5432), parts.get("dbname")


def _connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, autocommit=True, connect_timeout=15, prepare_threshold=None)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv not in ([], ["--dry-run"]):
        print("Usage: python3 -m author_crawler.web.catch_up [--dry-run]", file=sys.stderr)
        return 2
    old_url = os.environ.get("OLD_DATABASE_URL", "").strip()
    new_url = os.environ.get("MIGRATE_DATABASE_URL", "").strip()
    if not (old_url and new_url):
        print("Error: OLD_DATABASE_URL and MIGRATE_DATABASE_URL must be set.", file=sys.stderr)
        return 2
    dry_run = bool(argv)
    try:
        if _where(old_url) == _where(new_url):
            raise CatchUpError("OLD_DATABASE_URL and MIGRATE_DATABASE_URL are the same database.")
        with _connect(old_url) as old, _connect(new_url) as new:
            found = catch_up(old, new, dry_run)
            print(f"{'Would add' if dry_run else 'Added'}: {found['entries']} do-not-email entries, "
                  f"{found['digests']} export fingerprints.")
            if found["entries"]:
                print("Entries taken off the list since then are back too.")
            if not dry_run:
                if any(catch_up(old, new, dry_run=True).values()):
                    raise CatchUpError("Something is still missing.")
                print("Nothing is missing now.")
    except CatchUpError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:  # its message can quote the URL, or an entry
        print(f"Error: the database refused ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
