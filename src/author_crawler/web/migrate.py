"""Bring the hosted database up to date with web/migrations/NNNN_*.sql.

    MIGRATE_DATABASE_URL=... python3 -m author_crawler.web.migrate

The URL is the database owner's, which the running app never gets; it is never
printed. Each file runs once, in its own transaction together with the record of
it, so a failure leaves nothing half done.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path

import psycopg

MIGRATIONS = Path(__file__).resolve().parent / "migrations"
_FILE = re.compile(r"(\d{4})_\w+\.sql")
_LOCK = 781201  # any number of our own: held until the transaction ends


class MigrationError(RuntimeError):
    """The database and the files don't agree, or it couldn't be reached."""


def _files() -> list[tuple[str, str, str]]:
    """(version, sha256, sql) in order; each number once."""
    found: list[tuple[str, str, str]] = []
    for path in sorted(MIGRATIONS.glob("*.sql")):
        name = _FILE.fullmatch(path.name)
        if not name or (found and found[-1][0] == name[1]):
            raise MigrationError(f"unexpected migration file: {path.name}")
        data = path.read_bytes()
        found.append((name[1], hashlib.sha256(data).hexdigest(), data.decode("utf-8")))
    if not found:
        raise MigrationError("no migration files found")
    return found


def _pending(files: list, applied: dict[str, str]) -> list:
    """The files still to run, after checking that the applied ones are the first of these."""
    unknown = sorted(set(applied) - {version for version, _, _ in files})
    if unknown:
        raise MigrationError(f"the database has migration {unknown[0]}, which this code doesn't know")
    for number, (version, digest, _) in enumerate(files[:len(applied)]):
        if version not in applied:
            raise MigrationError(f"the database skipped migration {version}")
        if applied[version] != digest:
            raise MigrationError(f"migration {version} has changed since it was applied")
    return files[len(applied):]


def migrate(url: str) -> list[str]:
    """Apply what is missing and return those versions."""
    files = _files()
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=15, prepare_threshold=None)
    except psycopg.Error as exc:  # its message can quote the URL
        raise MigrationError(f"could not connect to the database ({type(exc).__name__})") from None
    done = []
    with conn:
        while True:
            with conn.transaction():
                # Two starting together take turns, and the second finds it done.
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
                conn.execute("CREATE TABLE IF NOT EXISTS public.schema_migrations ("
                             "version text PRIMARY KEY, sha256 text NOT NULL, "
                             "applied_at timestamptz NOT NULL DEFAULT now())")
                applied = dict(conn.execute("SELECT version, sha256 FROM public.schema_migrations").fetchall())
                pending = _pending(files, applied)
                if not pending:
                    return done
                version, digest, sql = pending[0]
                conn.execute(sql)
                conn.execute("INSERT INTO public.schema_migrations (version, sha256) VALUES (%s, %s)",
                             (version, digest))
            done.append(version)


def main() -> int:
    url = os.environ.get("MIGRATE_DATABASE_URL", "").strip()
    if not url:
        print("Error: MIGRATE_DATABASE_URL must be set.", file=sys.stderr)
        return 2
    try:
        done = migrate(url)
    except (MigrationError, psycopg.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Applied: {', '.join(done)}" if done else "Nothing to apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
