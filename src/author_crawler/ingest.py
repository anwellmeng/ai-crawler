"""
Ingest stage.

Reads the first column of authors.csv and inserts each URL into the
database.  Every run is safe to re-run: a URL already in the database
(matched by page_key, so "http://www.x.com" finds a stored "https://x.com/")
is not inserted again, and its crawl/analyze progress is preserved.  Only
its batch and provenance are restamped.
"""

from __future__ import annotations

import csv
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

from .config import AUTHORS_CSV
from .db import get_conn, init_db
from .utils import clean_url, is_blocked_url, page_key, site

logger = logging.getLogger(__name__)

_HEADER_WORDS = {"url", "author_url", "author website", "author_website"}
# Dotted labels of letters, digits and hyphens (non-ASCII letters allowed), at least two.
_HOST_RE = re.compile(r"[\w-]+(\.[\w-]+)+\.?")
_SHOWN = 10  # unusable cells listed on screen; all of them go to the log


def _looks_like_header(value: str) -> bool:
    normalized = value.strip().lower()
    return normalized in _HEADER_WORDS or ("://" not in normalized and "." not in normalized)


def _is_url(cell: str) -> bool:
    """Exactly one http(s) URL: a dotted host, no whitespace, no second URL
    glued on (a query string may hold one, e.g. a redirect target)."""
    if any(c.isspace() for c in cell) or cell.split("?", 1)[0].count("://") != 1:
        return False
    try:
        parts = urlsplit(cell)
        host = parts.hostname or ""
        return parts.scheme in ("http", "https") and bool(_HOST_RE.fullmatch(host))
    except ValueError:
        return False


def _key(url: str) -> str | None:
    """page_key of a URL, or None if it is too malformed to have one."""
    try:
        return page_key(clean_url(url))
    except ValueError:
        return None


def ingest(csv_path: Path | None = None) -> int:
    init_db()

    path = Path(csv_path) if csv_path else AUTHORS_CSV

    if not path.exists():
        logger.error("Authors CSV not found: %s", path)
        print(f"Error: {path} not found.")
        return 1

    unusable: list[tuple[int, str]] = []  # (line number, raw cell)
    blocked = 0
    repeated = 0
    wanted: list[tuple[str, str, str | None, str]] = []  # (key, url, source_url, source_award)
    seen: set[str] = set()

    with path.open(newline="", encoding="utf-8-sig") as f:  # -sig: Excel's BOM
        reader = csv.reader(f)
        first_row = next(reader, None)
        if first_row and first_row[0].strip().lower() == "url" and "contact_links" in first_row:
            print(f"Error: {path} looks like an export, not an input list. "
                  "Nothing was ingested.")
            return 1
        rows = [first_row] if first_row and not _looks_like_header(first_row[0]) else []
        lines = [reader.line_num] * len(rows)
        for row in reader:
            rows.append(row)
            lines.append(reader.line_num)

    for row, line in zip(rows, lines):
        if not row or not row[0].strip():
            continue
        cell = row[0].strip()
        if not _is_url(cell):
            unusable.append((line, cell))
            continue
        if is_blocked_url(cell):
            blocked += 1
            continue
        url = clean_url(cell)
        key = page_key(url)
        if key in seen:
            repeated += 1
            continue
        seen.add(key)
        source_url = row[1].strip() if len(row) > 1 and _is_url(row[1].strip()) else None
        award = site(source_url) if source_url else path.stem
        wanted.append((key, url, source_url, award))

    for line, cell in unusable:
        logger.warning("Not ingested (line %d): %s", line, cell)
    if unusable:
        print(f"{len(unusable)} cell(s) are not a single web address and were not ingested:")
        for line, cell in unusable[:_SHOWN]:
            print(f"  line {line}: {cell[:100]}{'…' if len(cell) > 100 else ''}")
        if len(unusable) > _SHOWN:
            print(f"  and {len(unusable) - _SHOWN} more (see logs/pipeline.log)")

    if not wanted:
        why = f" ({blocked} blocked domain(s) skipped)" if blocked else ""
        print(f"Error: {path} has no usable URL{why}. Nothing was ingested.")
        return 1

    inserted = 0
    existing = 0
    with get_conn() as conn:
        # One batch per ingest run.  Every URL in this file is stamped with it
        # (new and pre-existing alike) so export can scope to the latest run.
        batch_id = conn.execute(
            "SELECT COALESCE(MAX(batch_id), 0) + 1 FROM authors"
        ).fetchone()[0]

        stored: dict[str, list[str]] = {}  # page key -> stored URLs, oldest first
        for r in conn.execute("SELECT url FROM authors ORDER BY rowid"):
            k = _key(r["url"])
            if k is not None:
                stored.setdefault(k, []).append(r["url"])

        for key, url, source_url, award in wanted:
            if key in stored:
                # Restamp the stored URL. Without a source URL, one already
                # known is kept along with its award.
                conn.execute(
                    """UPDATE authors
                       SET batch_id     = :batch,
                           source_award = CASE WHEN :src IS NULL AND source_url IS NOT NULL
                                               THEN source_award ELSE :award END,
                           source_url   = COALESCE(:src, source_url),
                           updated_at   = datetime('now')
                       WHERE url = :url""",
                    {"batch": batch_id, "src": source_url, "award": award, "url": stored[key][0]},
                )
                existing += 1
            else:
                conn.execute(
                    """INSERT INTO authors (url, batch_id, source_award, source_url)
                       VALUES (?, ?, ?, ?)""",
                    (url, batch_id, award, source_url),
                )
                inserted += 1

    logger.info(
        "Ingest complete (%s, batch %d): %d new, %d already present, %d repeated, %d blocked, %d unusable",
        path, batch_id, inserted, existing, repeated, blocked, len(unusable),
    )
    extras = "".join([
        f" {repeated} repeated in the file." if repeated else "",
        f" {blocked} blocked domain(s) skipped." if blocked else "",
        f" {len(unusable)} unusable." if unusable else "",
    ])
    print(f"Ingested {inserted} new author(s). ({existing} already in database.{extras})")
    return 0
