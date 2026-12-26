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
from dataclasses import dataclass, field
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


class ListError(Exception):
    """The list can't be used at all. `message` is the sentence the CLI prints
    after "Error: "; `unusable` holds the (line, cell) pairs found before the
    problem was known, which the CLI still lists."""

    def __init__(self, message: str, unusable: list[tuple[int, str]] | None = None):
        super().__init__(message)
        self.message = message
        self.unusable = unusable or []


@dataclass
class PlannedSite:
    url: str                       # as ingest would store it (utils.clean_url)
    key: str                       # utils.page_key
    # Every (source_url, source_award) the file gives this site, in file order,
    # without repeats. source_url is "" when the row has none. The first pair is
    # the one the `authors` row records.
    sources: list[tuple[str, str]] = field(default_factory=list)
    # A collection's associations: (award_id, edition_key, source_url), in collection order. Empty for a file.
    awards: list[tuple[str, str, str]] = field(default_factory=list)


@dataclass
class ListPlan:
    file_name: str
    sites: list[PlannedSite] = field(default_factory=list)   # ordered, one per page_key
    unusable: list[tuple[int, str]] = field(default_factory=list)  # (line number, cell text)
    blocked: int = 0
    repeated: int = 0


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


def read_list(csv_path: Path | str | None = None) -> ListPlan:
    """Read a list and say what ingest would do with it. Pure: nothing is
    written to the database. Raises ListError if the list can't be used."""
    path = Path(csv_path) if csv_path else AUTHORS_CSV

    if not path.exists():
        logger.error("Authors CSV not found: %s", path)
        raise ListError(f"{path} not found.")

    if path.suffix.lower() == ".xls":
        raise ListError(f"{path} is an old-style .xls file. Save it as .xlsx or CSV "
                        "and try again. Nothing was ingested.")
    try:
        rows = _read_rows(path)
    except Exception:  # openpyxl raises many unrelated types for a bad file
        logger.error("Could not read %s", path, exc_info=True)
        raise ListError(f"{path} could not be read. It may be damaged or not really a CSV "
                        "or .xlsx file. Nothing was ingested.") from None

    header = [c.lower() for c in rows[0][1]] if rows else []
    if "url" in header and "contact_links" in header:
        raise ListError(f"{path} looks like an export, not an input list. Nothing was ingested.")

    columns = _url_columns(rows)
    if len(columns) > 1:
        names = ", ".join(
            f"column {i + 1}" + (f' "{header[i]}"' if i < len(header) and header[i]
                                 and not (_is_url(header[i]) or _is_bare_address(header[i])) else "")
            for i in columns
        )
        raise ListError(f"{path} has more than one column that could hold the author websites "
                        f'({names}). Name the right one "url" in the first row. Nothing was ingested.')
    column = columns[0]
    if column == 0:
        source = 1
    else:
        source = header.index("source_url") if "source_url" in header else None

    def at(cells: list[str], i: int | None) -> str:
        return cells[i] if i is not None and i < len(cells) else ""

    if rows and _looks_like_header(at(rows[0][1], column)):
        rows = rows[1:]

    plan = ListPlan(file_name=path.name)
    by_key: dict[str, PlannedSite] = {}

    for line, cells, _ in rows:
        cell = at(cells, column)
        if not cell:
            continue
        if not _is_url(cell):
            plan.unusable.append((line, cell))
            continue
        if is_blocked_url(cell):
            plan.blocked += 1
            continue
        url = clean_url(cell)
        key = page_key(url)
        source_url = at(cells, source) if _is_url(at(cells, source)) else ""
        pair = (source_url, site(source_url) if source_url else path.stem)
        planned = by_key.get(key)
        if planned is None:
            planned = by_key[key] = PlannedSite(url, key)
            plan.sites.append(planned)
        else:
            plan.repeated += 1
        if pair not in planned.sources:
            planned.sources.append(pair)

    if not plan.sites:
        why = f" ({plan.blocked} blocked domain(s) skipped)" if plan.blocked else ""
        raise ListError(f"{path} has no usable URL{why}. Nothing was ingested.", plan.unusable)
    return plan


MAX_FILE_NAME = 120


def plan_from_collections(collection_ids, kept: dict | None = None) -> ListPlan:
    """The list a review and a run take from collected editions of one or several awards: one site per
    `page_key`, in the order of the ids given, each with every page it was found on and the (award, edition,
    page) behind it. Only complete and partial collections that are not samples can be planned: anything else
    raises ListError with a sentence fit to show. Reads the database; writes nothing.
    `kept`: {(award id, edition key): (award name, edition label)} as they were when collected, for an
    award or edition the library no longer has."""
    from . import awards   # not at the top: ingest is imported by the CLI before anything else

    ids = list(dict.fromkeys(int(i) for i in collection_ids))
    if not ids:
        raise ListError("Choose at least one collected edition.")
    with get_conn() as conn:
        rows = {}
        for cid in ids:
            row = conn.execute("SELECT * FROM collections WHERE id = ?", (cid,)).fetchone()
            if row is None:
                raise ListError("That collection no longer exists.")
            rows[cid] = row
        for row in rows.values():
            if row["sample"]:
                raise ListError("A sample is only for looking at; collect the edition to review it.")
            if row["state"] not in ("complete", "partial"):
                raise ListError(f"An edition that is {row['state']} has no list to review.")
        pairs = {cid: [(r["url"], r["source_url"]) for r in conn.execute(
            "SELECT url, source_url FROM collection_sites WHERE collection_id = ? ORDER BY position", (cid,))]
            for cid in ids}
    library = {a.id: a for a in awards.library().awards}
    kept = kept or {}
    names = {award_id: name for (award_id, _), (name, _) in kept.items() if name}
    parts: dict[str, list[str]] = {}      # award id -> edition labels, in the order given
    for cid in ids:
        award_id, edition = rows[cid]["award_id"], rows[cid]["edition_key"]
        found = library.get(award_id)
        label = next((e.label for e in found.editions if e.key == edition), None) if found else None
        label = label or kept.get((award_id, edition), (None, None))[1] or edition
        if label not in parts.setdefault(award_id, []):
            parts[award_id].append(label)
    text = " + ".join(f"{library[a].name if a in library else names.get(a, a)}: {', '.join(labels)}" for a, labels in parts.items())
    plan = ListPlan(file_name=text if len(text) <= MAX_FILE_NAME else text[:MAX_FILE_NAME - 1] + "\u2026")
    by_key: dict[str, PlannedSite] = {}
    blocked: set[str] = set()
    for cid in ids:
        award_id, edition = rows[cid]["award_id"], rows[cid]["edition_key"]
        for raw, source_url in pairs[cid]:
            if is_blocked_url(raw):
                blocked.add(page_key(raw))
                continue
            url = clean_url(raw)
            key = page_key(url)
            planned = by_key.get(key)
            if planned is None:
                planned = by_key[key] = PlannedSite(url, key)
                plan.sites.append(planned)
            else:
                plan.repeated += 1
            pair = (source_url, site(source_url) if source_url else award_id)
            if pair not in planned.sources:
                planned.sources.append(pair)
            link = (award_id, edition, source_url)
            if link not in planned.awards:
                planned.awards.append(link)
    plan.blocked = len(blocked)
    if not plan.sites:
        raise ListError("These collections hold no usable website.")
    return plan


def stored_urls(conn, keys) -> dict[str, str]:
    """page_key -> the stored URL (the oldest row with that key), for the keys
    asked about. The one way a list's sites are matched to stored rows."""
    wanted = set(keys)
    found: dict[str, str] = {}
    for r in conn.execute("SELECT url FROM authors ORDER BY rowid"):
        k = _key(r["url"])
        if k in wanted and k not in found:
            found[k] = r["url"]
    return found


def _store(plan: ListPlan, run_id: int | None = None) -> tuple[int, int, int]:
    """store_list's work: (batch id, rows inserted, rows already there)."""
    inserted = 0
    existing = 0
    with get_conn() as conn:
        # One batch per ingest run.  Every URL in this file is stamped with it
        # (new and pre-existing alike) so export can scope to the latest run.
        batch_id = conn.execute(
            "SELECT COALESCE(MAX(batch_id), 0) + 1 FROM authors"
        ).fetchone()[0]

        stored = stored_urls(conn, [p.key for p in plan.sites])

        for position, planned in enumerate(plan.sites):
            source_url, award = planned.sources[0]
            source_url = source_url or None
            if planned.key in stored:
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
                    {"batch": batch_id, "src": source_url, "award": award, "url": stored[planned.key]},
                )
                existing += 1
                url = stored[planned.key]
            else:
                conn.execute(
                    """INSERT INTO authors (url, batch_id, source_award, source_url)
                       VALUES (?, ?, ?, ?)""",
                    (planned.url, batch_id, award, source_url),
                )
                inserted += 1
                url = planned.url
            if run_id is not None:
                conn.execute("INSERT OR IGNORE INTO run_sites (run_id, url, position) VALUES (?, ?, ?)",
                             (run_id, url, position))
                if planned.awards:   # a collection: one row per (source, award, edition)
                    host = dict(planned.sources)
                    rows = [(run_id, url, src, host.get(src, ""), award_id, edition, i)
                            for i, (award_id, edition, src) in enumerate(planned.awards)]
                else:
                    rows = [(run_id, url, src, award_name, "", "", i)
                            for i, (src, award_name) in enumerate(planned.sources)]
                conn.executemany(
                    """INSERT OR IGNORE INTO run_sources
                       (run_id, url, source_url, source_award, award_id, edition, position)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""", rows)
    return batch_id, inserted, existing


def store_list(plan: ListPlan, run_id: int | None = None) -> int:
    """Write the plan to `authors` as ingest always did: new rows inserted, the
    batch stamped on every URL in the list, provenance updated (the list's first
    source per site; the latest file wins, a known source_url is never erased).
    Sites are matched to stored rows by page_key, so the stored URL is reused.
    With run_id, also records the run's sites (in list order) and every source of
    each, in the same transaction. Returns the batch id."""
    return _store(plan, run_id)[0]


def ingest(csv_path: Path | None = None, *, plan: ListPlan | None = None, run_id: int | None = None,
           on_batch=None) -> int:
    """The CLI's stage: read_list + store_list and the text people see. The
    app's run passes a `plan` it has read already (and its run_id), and a
    callable to tell the batch to the moment it is stamped."""
    init_db()

    path = Path(csv_path) if csv_path else AUTHORS_CSV

    if plan is None:
        try:
            plan = read_list(path)
        except ListError as exc:
            _report_unusable(exc.unusable)
            print(f"Error: {exc.message}")
            return 1
    _report_unusable(plan.unusable)

    batch_id, inserted, existing = _store(plan, run_id)
    if on_batch:
        on_batch(batch_id)

    logger.info(
        "Ingest complete (%s, batch %d): %d new, %d already present, %d repeated, %d blocked, %d unusable",
        path, batch_id, inserted, existing, plan.repeated, plan.blocked, len(plan.unusable),
    )
    extras = "".join([
        f" {plan.repeated} repeated in the file." if plan.repeated else "",
        f" {plan.blocked} blocked domain(s) skipped." if plan.blocked else "",
        f" {len(plan.unusable)} unusable." if plan.unusable else "",
    ])
    print(f"Ingested {inserted} new author(s). ({existing} already in database.{extras})")
    return 0


def _report_unusable(unusable: list[tuple[int, str]]) -> None:
    for line, cell in unusable:
        logger.warning("Not ingested (line %d): %s", line, cell)
    if unusable:
        print(f"{len(unusable)} cell(s) are not a single web address and were not ingested:")
        for line, cell in unusable[:_SHOWN]:
            print(f"  line {line}: {cell[:100]}{'…' if len(cell) > 100 else ''}")
        if len(unusable) > _SHOWN:
            print(f"  and {len(unusable) - _SHOWN} more (see logs/pipeline.log)")
