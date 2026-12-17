"""What has been exported, and when.

Only an explicit save of a run's mailing list records addresses (begin_export,
then finish_export once both files are in place). A run's own files, viewing
and cancelling record nothing. The CLI's `export` and `run` keep recording in
the older `exported` table through suppress.record_exported.

previously_exported reads both: the done events, and the old table, whose
rows are "legacy" (they say when, never which run).
"""

from __future__ import annotations

import logging
from pathlib import Path

from .db import get_conn

logger = logging.getLogger(__name__)


def previously_exported(keys) -> dict[str, dict]:
    """For each lowercase address in `keys` that was exported before:
    {"date", "run_id", "run_name", "legacy"}. The newest done event wins; an
    address with none falls back to the old `exported` table (legacy, no run)."""
    keys = sorted({k.lower() for k in keys})
    found: dict[str, dict] = {}
    with get_conn() as conn:
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"""SELECT x.address, e.id, e.run_id, date(e.created_at, 'localtime') AS day,
                           COALESCE(r.name, r.file_name) AS run_name
                    FROM export_recipients x
                    JOIN export_events e ON e.id = x.event_id AND e.status = 'done'
                    LEFT JOIN runs r ON r.id = e.run_id
                    WHERE x.address IN ({marks}) ORDER BY e.id""", chunk):
                found[r["address"]] = {"date": r["day"], "run_id": r["run_id"],
                                       "run_name": r["run_name"], "legacy": False}
            for r in conn.execute(
                f"""SELECT address, date(first_exported_at, 'localtime') AS day
                    FROM exported WHERE address IN ({marks})""", chunk):
                found.setdefault(r["address"], {"date": r["day"], "run_id": None,
                                                "run_name": None, "legacy": True})
    return found


def begin_export(run_id: int, path, recipients) -> int:
    """One transaction: a pending event and its recipients, each
    (address, type, site_url). Returns the event's id."""
    with get_conn() as conn:
        event = conn.execute("INSERT INTO export_events (run_id, path, status) VALUES (?, ?, 'pending')",
                             (run_id, str(path))).lastrowid
        conn.executemany(
            "INSERT OR IGNORE INTO export_recipients (event_id, address, type, site_url) VALUES (?, ?, ?, ?)",
            [(event, address.lower(), kind, site) for address, kind, site in recipients])
    return event


def finish_export(event_id: int) -> None:
    """Mark the event done and add its addresses to `exported` (so the terminal
    export knows them too), under the run's batch."""
    with get_conn() as conn:
        conn.execute("UPDATE export_events SET status = 'done' WHERE id = ?", (event_id,))
        conn.execute(
            """INSERT OR IGNORE INTO exported (address, batch_id, first_exported_at)
               SELECT x.address, r.batch_id, datetime('now')
               FROM export_recipients x
               JOIN export_events e ON e.id = x.event_id
               LEFT JOIN runs r ON r.id = e.run_id
               WHERE x.event_id = ?""", (event_id,))


def drop_export(event_id: int) -> None:
    """Delete a pending event and its recipients. A done event is never dropped."""
    with get_conn() as conn:
        conn.execute("DELETE FROM export_recipients WHERE event_id IN "
                     "(SELECT id FROM export_events WHERE id = ? AND status = 'pending')", (event_id,))
        conn.execute("DELETE FROM export_events WHERE id = ? AND status = 'pending'", (event_id,))


def _written_since(path, made: int | None) -> bool:
    """The file exists and is no older than the event (2 s of slack): an older
    list left at the path by an earlier save doesn't count."""
    try:
        return bool(path) and made is not None and Path(path).stat().st_mtime >= made - 2
    except OSError:
        return False


def recover_exports() -> tuple[int, int]:
    """At app start: a pending event whose mailing list exists is finished, one
    whose list is missing or older than the event is dropped. Returns (finished, dropped)."""
    with get_conn() as conn:
        pending = conn.execute(
            "SELECT id, path, CAST(strftime('%s', created_at) AS INTEGER) AS made "
            "FROM export_events WHERE status = 'pending'").fetchall()
    finished = dropped = 0
    for event in pending:
        if _written_since(event["path"], event["made"]):
            finish_export(event["id"])
            finished += 1
        else:
            drop_export(event["id"])
            dropped += 1
    return finished, dropped
