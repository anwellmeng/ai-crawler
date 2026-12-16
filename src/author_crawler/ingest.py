"""
Ingest stage.

Reads a CSV or .xlsx (first sheet) and inserts each author URL into the
database.  The URLs come from the first column; if that has none, from the
one column that is clearly the website column.  Every run is safe to re-run:
a URL already in the database (matched by page_key, so "http://www.x.com"
finds a stored "https://x.com/") is not inserted again, and its crawl/analyze
progress is preserved.  Only its batch and provenance are restamped.
"""

from __future__ import annotations

import csv
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

from openpyxl import load_workbook

from .config import AUTHORS_CSV
from .db import get_conn, init_db
from .utils import clean_url, is_blocked_url, page_key, site

logger = logging.getLogger(__name__)

_HEADER_WORDS = {"url", "author_url", "author website", "author_website"}
# Headers that name the website column when it isn't the first one.
_WEBSITE_HEADERS = _HEADER_WORDS | {"author url", "author_website_url", "website", "web site",
                                    "website url", "link"}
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


def _is_bare_address(cell: str) -> bool:
    """A web address typed without its scheme: "janedoe.com", "www.x.org/about"."""
    if "://" in cell or "@" in cell or any(c.isspace() for c in cell):
        return False
    host = re.split(r"[/?#]", cell, maxsplit=1)[0]
    if not _HOST_RE.fullmatch(host):
        return False
    tld = host.rstrip(".").rsplit(".", 1)[1]  # letters only, so not "3.5" or "J.K."
    return len(tld) > 1 and tld.isalpha()


def _key(url: str) -> str | None:
    """page_key of a URL, or None if it is too malformed to have one."""
    try:
        return page_key(clean_url(url))
    except ValueError:
        return None


def _csv_rows(path: Path) -> list[tuple[int, list[str], list[str]]]:
    with path.open(newline="", encoding="utf-8-sig") as f:  # -sig: Excel's BOM
        reader = csv.reader(f)
        rows = []
        for row in reader:
            cells = [c.strip() for c in row]
            rows.append((reader.line_num, cells, cells))
    return rows


def _xlsx_rows(path: Path) -> list[tuple[int, list[str], list[str]]]:
    # Not read_only: that mode drops hyperlinks.
    book = load_workbook(path, data_only=True)
    rows = []
    for line, row in enumerate(book.worksheets[0].iter_rows(), start=1):
        text = ["" if c.value is None else str(c.value).strip() for c in row]
        cells = list(text)
        for i, c in enumerate(row):
            link = c.hyperlink
            if not link or not link.target or _is_url(text[i]) or text[i].lower() in _WEBSITE_HEADERS:
                continue
            # Excel stores a URL's fragment apart from the rest of it.
            target = link.target + (f"#{link.location}" if link.location else "")
            if _is_url(target):
                cells[i] = target
        rows.append((line, cells, text))
    return rows


def _read_rows(path: Path) -> list[tuple[int, list[str], list[str]]]:
    """The non-blank rows as (line number, cells, visible text). The two differ
    only where an Excel hyperlink stands in for a cell's text."""
    read = _xlsx_rows if path.suffix.lower() in (".xlsx", ".xlsm") else _csv_rows
    return [row for row in read(path) if any(row[1])]


def _url_columns(rows: list[tuple[int, list[str], list[str]]]) -> list[int]:
    """Which column(s) could hold the author websites. [0] whenever column 0
    shows a URL; more than one result means we can't tell."""
    if any(text and _is_url(text[0]) for _, _, text in rows):
        return [0]
    header = [c.lower() for c in rows[0][1]] if rows else []
    for words in ({"url"}, _WEBSITE_HEADERS):
        named = [i for i, c in enumerate(header) if c in words]
        if named:
            return named
    found = {i for _, cells, _ in rows for i, c in enumerate(cells)
             if _is_url(c) and not (i < len(header) and header[i] == "source_url")}
    if len(found) == 1 and found != {0}:
        # Picked only for being the one column with URLs. If another holds
        # addresses without "http", that may be the websites and this one the
        # award pages.
        data = rows if any(_is_url(c) for c in rows[0][1]) else rows[1:]  # no header
        found |= {i for _, cells, _ in data for i, c in enumerate(cells)
                  if _is_bare_address(c) and not (i < len(header) and header[i] == "source_url")}
    return sorted(found) or [0]


def ingest(csv_path: Path | None = None) -> int:
    init_db()

    path = Path(csv_path) if csv_path else AUTHORS_CSV

    if not path.exists():
        logger.error("Authors CSV not found: %s", path)
        print(f"Error: {path} not found.")
        return 1

    if path.suffix.lower() == ".xls":
        print(f"Error: {path} is an old-style .xls file. Save it as .xlsx or CSV "
              "and try again. Nothing was ingested.")
        return 1
    try:
        rows = _read_rows(path)
    except Exception:  # openpyxl raises many unrelated types for a bad file
        logger.error("Could not read %s", path, exc_info=True)
        print(f"Error: {path} could not be read. It may be damaged or not really a CSV "
              "or .xlsx file. Nothing was ingested.")
        return 1

    header = [c.lower() for c in rows[0][1]] if rows else []
    if "url" in header and "contact_links" in header:
        print(f"Error: {path} looks like an export, not an input list. "
              "Nothing was ingested.")
        return 1

    columns = _url_columns(rows)
    if len(columns) > 1:
        names = ", ".join(
            f"column {i + 1}" + (f' "{header[i]}"' if i < len(header) and header[i]
                                 and not (_is_url(header[i]) or _is_bare_address(header[i])) else "")
            for i in columns
        )
        print(f"Error: {path} has more than one column that could hold the author websites "
              f'({names}). Name the right one "url" in the first row. Nothing was ingested.')
        return 1
    column = columns[0]
    if column == 0:
        source = 1
    else:
        source = header.index("source_url") if "source_url" in header else None

    def at(cells: list[str], i: int | None) -> str:
        return cells[i] if i is not None and i < len(cells) else ""

    if rows and _looks_like_header(at(rows[0][1], column)):
        rows = rows[1:]

    unusable: list[tuple[int, str]] = []  # (line number, raw cell)
    blocked = 0
    repeated = 0
    wanted: list[tuple[str, str, str | None, str]] = []  # (key, url, source_url, source_award)
    seen: set[str] = set()

    for line, cells, _ in rows:
        cell = at(cells, column)
        if not cell:
            continue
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
        source_url = at(cells, source) if _is_url(at(cells, source)) else None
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
