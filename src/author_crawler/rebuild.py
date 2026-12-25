"""Rebuild the lists of app runs made before schema v2 (called by db._migrate).

Before v2 a run's sites were "the rows stamped with its batch", which a later
ingest could take over, so the list is rebuilt from the run's own CSV first and
from the batch second. What can't be known for sure is said in the run's
`history_note`, a plain sentence that never names an address.
"""

from __future__ import annotations

import csv
import logging
import shutil
import sqlite3
from pathlib import Path

from .utils import clean_url, page_key

logger = logging.getLogger(__name__)

_BACKUP_FOLDER = "runs-before-v2"


def _key(url: str) -> str | None:
    try:
        return page_key(clean_url(url))
    except ValueError:
        return None


def _copy_csvs(runs: list[sqlite3.Row], backups: Path) -> None:
    """Keep what the runs saved, in case the rebuild is questioned later."""
    for run in runs:
        if not run["csv_path"]:
            continue
        path = Path(run["csv_path"])
        for source in (path, path.with_name(f"{path.stem}-hypermail.csv")):
            try:
                if source.is_file():
                    backups.mkdir(parents=True, exist_ok=True)
                    target = backups / source.name
                    if not target.exists():
                        shutil.copy2(source, target)
            except OSError:
                logger.warning("Could not copy %s before the rebuild", source, exc_info=True)


def _read_csv(path_text: str | None) -> tuple[list[dict] | None, bool]:
    """The run CSV's rows (None if it can't be read) and whether it has the
    source columns."""
    if not path_text:
        return None, False
    try:
        with Path(path_text).open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames or "url" not in reader.fieldnames:
                return None, False
            names = set(reader.fieldnames)
            return list(reader), {"source_url", "source_award"} <= names
    except (OSError, UnicodeDecodeError, csv.Error):
        return None, False


def rebuild_runs(conn: sqlite3.Connection) -> None:
    """For each run: its members, their sources and pins, and a history note.
    Part of the migration's transaction; changes nothing else."""
    from . import db

    conn.row_factory = sqlite3.Row
    runs = conn.execute("SELECT * FROM runs ORDER BY id").fetchall()
    if not runs:
        return
    _copy_csvs(runs, db.db_path().parent / "backups" / _BACKUP_FOLDER)

    stored: dict[str, sqlite3.Row] = {}  # page key -> first stored row, oldest first
    for row in conn.execute("SELECT rowid, url, batch_id, source_url, source_award, updated_at "
                            "FROM authors ORDER BY rowid"):
        key = _key(row["url"])
        if key is not None:
            stored.setdefault(key, row)

    for run in runs:
        reasons: list[str] = []
        members: list[sqlite3.Row] = []        # authors rows, in list order
        sources: dict[str, tuple[str, str]] = {}  # url -> (source_url, source_award)

        csv_rows, has_sources = _read_csv(run["csv_path"])
        if csv_rows is None:
            reasons.append("its results file could not be found")
        if run["batch_id"] is None:
            reasons.append("it stopped before its list was read")
        else:
            seen: set[str] = set()
            unmatched = False
            for line in csv_rows or []:
                key = _key(line["url"] or "")
                row = stored.get(key) if key is not None else None
                if row is None:
                    unmatched = True
                    continue
                if row["url"] in seen:
                    continue
                seen.add(row["url"])
                members.append(row)
                if has_sources and (line["source_url"] or line["source_award"]):
                    sources[row["url"]] = (line["source_url"] or "", line["source_award"] or "")
            if unmatched:
                reasons.append("its results file named websites that are no longer stored")
            for row in stored.values():
                if row["batch_id"] == run["batch_id"] and row["url"] not in seen:
                    seen.add(row["url"])
                    members.append(row)
            for row in members:
                if row["url"] not in sources and row["batch_id"] == run["batch_id"] \
                        and (row["source_url"] or row["source_award"]):
                    sources[row["url"]] = (row["source_url"] or "", row["source_award"] or "")
            if run["sites"] is not None and len(members) != run["sites"]:
                reasons.append("the number of websites differs from the one recorded")
            if run["ended_at"]:
                if conn.execute("SELECT 1 FROM runs WHERE id > ? AND started_at < ?",
                                (run["id"], run["ended_at"])).fetchone():
                    reasons.append("another run was going at the same time")
                if any((m["updated_at"] or "") > run["ended_at"] for m in members):
                    reasons.append("some websites were updated after the run ended")

        for position, row in enumerate(members):
            latest = conn.execute("SELECT MAX(id) FROM site_results WHERE url = ?", (row["url"],)).fetchone()[0]
            conn.execute("INSERT OR IGNORE INTO run_sites (run_id, url, position, result_id) VALUES (?, ?, ?, ?)",
                         (run["id"], row["url"], position, latest))
            if row["url"] in sources:
                source_url, award = sources[row["url"]]
                conn.execute(
                    """INSERT OR IGNORE INTO run_sources (run_id, url, source_url, source_award, position)
                       VALUES (?, ?, ?, ?, 0)""",
                    (run["id"], row["url"], source_url, award),
                )

        if reasons:
            note = ("This run's list was rebuilt from older records, so it may not be exactly what was "
                    "run: " + "; ".join(reasons) + ".")
            conn.execute("UPDATE runs SET history_note = ? WHERE id = ?", (note, run["id"]))
