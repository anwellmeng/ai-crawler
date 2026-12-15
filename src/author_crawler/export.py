"""
Export stage.

Two responsibilities:
1. export()     — write a fresh CSV with one row per site in scope, whatever
                  happened to it, so nothing silently disappears.
                  Defaults to the most recent ingestion (latest batch_id);
                  pass all_batches=True to export every site.
2. dump_markdown() — write markdown from the DB back to disk for inspection.

The CSV is always written fresh (not appended) so re-running export
never produces duplicates or stale rows.  The URL column is included
so every row can be traced back to its source.

Each row gets a status that says what to do with it:
  ok             author_emails / rep_emails can be bulk-sent
  form only      no email, but a contact form link was found
  check by hand  a person should look: unverified emails, failed or odd pages
  nothing found  the page was read and has no contact info
"""

from __future__ import annotations

import csv
import hashlib
import logging
from pathlib import Path
from typing import Optional

from .config import AUTHORS_CONTACTS_CSV, OUTPUTS_DIR
from .db import get_conn
from .utils import is_blocked_url

logger = logging.getLogger(__name__)

_COLUMNS = ["url", "status", "author_emails", "rep_emails", "check_emails", "contact_links", "note"]
_STATUSES = ["ok", "form only", "check by hand", "nothing found"]


# ── CSV export ────────────────────────────────────────────────────────────────

def _join(value: str | None) -> str:
    """Re-join a stored list with one "; " separator, dropping blanks."""
    return "; ".join(v.strip() for v in (value or "").split(";") if v.strip())


def _filter_links(links_str: str | None) -> str:
    if not links_str:
        return ""
    return "; ".join(
        l.strip() for l in links_str.split(";") if l.strip() and not is_blocked_url(l.strip())
    )


def _status(row, links: str) -> str:
    """First matching rule wins. See the module docstring for the meanings."""
    if row["author_emails"] or row["rep_emails"]:
        return "ok"
    if row["check_emails"]:
        return "check by hand"
    if row["crawl_status"] != "crawled" or row["analyze_status"] != "done":
        return "check by hand"
    if row["author_emails"] is None:
        return "check by hand"  # analyzed by the old model; its results are not trusted
    if links:
        return "form only"
    if row["crawl_error"] or row["page_status"] not in (None, "", "ok"):
        return "check by hand"
    return "nothing found"


def _note(row) -> str:
    """Short reasons a person might want to know, joined with "; "."""
    notes = []
    if row["author_emails"] or row["rep_emails"] or row["check_emails"]:
        notes += [f"from {u}" for u in _join(row["email_pages"]).split("; ") if u]
    if row["crawl_error"]:
        notes.append(row["crawl_error"])
    if row["analyze_error"]:
        notes.append(row["analyze_error"])
    if row["crawl_status"] == "pending":
        notes.append("not crawled yet")
    elif row["crawl_status"] == "crawled" and row["analyze_status"] == "pending":
        notes.append("not analyzed yet")
    if row["analyze_status"] == "done" and row["author_emails"] is None:
        notes.append("analyzed before the Haiku switch")
    if row["page_status"] not in (None, "", "ok"):
        notes.append(f"page_status: {row['page_status']}")
    if row["check_emails"]:
        notes.append("check_emails: not for bulk sending")
    return "; ".join(notes)


def export(all_batches: bool = False) -> int:
    query = """SELECT url, crawl_status, crawl_error, analyze_status, analyze_error,
                      author_emails, rep_emails, check_emails, contact_links, page_status,
                      email_pages
               FROM authors"""
    if not all_batches:
        # Scope to the most recent ingestion only.
        query += " WHERE batch_id = (SELECT MAX(batch_id) FROM authors)"
    with get_conn() as conn:
        rows = conn.execute(query + " ORDER BY rowid").fetchall()

    scope = "all batches" if all_batches else "latest ingestion"
    if not rows:
        print(f"No authors to export ({scope}).")
        return 0

    AUTHORS_CONTACTS_CSV.parent.mkdir(parents=True, exist_ok=True)

    counts = dict.fromkeys(_STATUSES, 0)
    with AUTHORS_CONTACTS_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(_COLUMNS)
        for row in rows:
            links = _filter_links(row["contact_links"])
            status = _status(row, links)
            counts[status] += 1
            writer.writerow([
                row["url"],
                status,
                _join(row["author_emails"]),
                _join(row["rep_emails"]),
                _join(row["check_emails"]),
                links,
                _note(row),
            ])

    print(f"Exported {len(rows)} row(s) to {AUTHORS_CONTACTS_CSV} ({scope})")
    for status in _STATUSES:
        print(f"  {status:<14} {counts[status]}")
    logger.info("Exported %d rows to %s (%s): %s", len(rows), AUTHORS_CONTACTS_CSV, scope, counts)
    return 0


# ── Markdown dump (troubleshooting / on-demand) ───────────────────────────────

def dump_markdown(url: Optional[str] = None) -> int:
    """
    Write markdown back to disk for inspection.

    If `url` is given, dumps only that author.
    If `url` is None, dumps every author that has markdown in the DB.

    Files are written to data/outputs/md_dumps/{12-char url hash}.md
    so the name is deterministic and collision-free.
    """
    dump_dir = OUTPUTS_DIR / "md_dumps"
    dump_dir.mkdir(parents=True, exist_ok=True)

    with get_conn() as conn:
        if url:
            rows = conn.execute(
                "SELECT url, markdown FROM authors WHERE url = ?", (url,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT url, markdown FROM authors WHERE markdown IS NOT NULL"
            ).fetchall()

    if not rows:
        print("No matching rows found in database.")
        return 1

    for row in rows:
        slug    = hashlib.md5(row["url"].encode()).hexdigest()[:12]
        out     = dump_dir / f"{slug}.md"
        content = row["markdown"] or ""
        out.write_text(content, encoding="utf-8")
        print(f"  {row['url']}")
        print(f"    → {out}")

    print(f"\nDumped {len(rows)} file(s) to {dump_dir}/")
    return 0
