"""
Export stage.

Two responsibilities:
1. export()     — write a fresh CSV with one row per site in scope, whatever
                  happened to it, so nothing silently disappears.
                  Defaults to the most recent ingestion (latest batch_id);
                  pass all_batches=True to export every site.
                  Also writes hypermail.csv next to it: the mailing list, one
                  row per sendable address. An export to another file (the
                  app's runs) gets <name>-hypermail.csv beside that file.
                  Addresses on the do-not-email list appear nowhere in either,
                  and ones an earlier batch exported are marked (see suppress.py).
2. dump_markdown() — write markdown from the DB back to disk for inspection.

The CSV is always written fresh (not appended) so re-running export
never produces duplicates or stale rows.  The URL column is included
so every row can be traced back to its source.

Each row gets a status that says what to do with it:
  ok             author_emails / rep_emails can be bulk-sent
  form only      no email, but a contact form link was found
  check by hand  a person should look: unverified emails, failed or odd pages
  nothing found  the page was read and has no contact info
  repeat         its only address is already listed on an earlier row (see _drop_repeats)
  do not email   nothing left to send, and an address found here is on the do-not-email list
"""

from __future__ import annotations

import csv
import hashlib
import logging
import os
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from .config import AUTHORS_CONTACTS_CSV, BLOCKED_LINK_DOMAINS, OUTPUTS_DIR
from . import history
from .db import get_conn, get_run
from .mail import check_domains, store_problems
from .runstate import run_rows
from .suppress import exported_before, listed_in, load_do_not_email, record_exported, scrub
from .utils import is_blocked_url, site

logger = logging.getLogger(__name__)

_COLUMNS = ["url", "status", "author_emails", "rep_emails", "check_emails", "contact_links", "note",
            "source_award", "source_url"]
_STATUSES = ["ok", "form only", "check by hand", "nothing found", "repeat", "do not email"]
WEBSITE_URL_HEADER = ["author_website_url", "source_url", "source_award"]
_MAIL_COLUMNS = ["email", "type", "publisher_possible", "website", "award", "award_page", "exported_before"]


# ── CSV export ────────────────────────────────────────────────────────────────

def _batch_rows(all_batches: bool, batch_id: int | None) -> tuple[list, str]:
    """The rows of one ingestion (or all), and the words for it. The CLI's scope."""
    query = """SELECT url, crawl_status, crawl_error, analyze_status, analyze_error,
                      author_emails, rep_emails, check_emails, contact_links, page_status,
                      email_pages, source_award, source_url, batch_id
               FROM authors"""
    params: tuple = ()
    if batch_id is not None:
        query += " WHERE batch_id = ?"
        params = (batch_id,)
        scope = f"batch {batch_id}"
    elif all_batches:
        scope = "all batches"
    else:
        # Scope to the most recent ingestion only.
        query += " WHERE batch_id = (SELECT MAX(batch_id) FROM authors)"
        scope = "latest ingestion"
    with get_conn() as conn:
        return conn.execute(query + " ORDER BY rowid", params).fetchall(), scope


def _join(value: str | None) -> str:
    """Re-join a stored list with one "; " separator, dropping blanks."""
    return "; ".join(v.strip() for v in (value or "").split(";") if v.strip())


def _keep_link(link: str, own_site: str) -> bool:
    """Not on a blocked site, and not, on someone else's site, a newsletter or
    site-builder page. A bare homepage of the author's own site is no contact
    route either ("/#contact" is); other sites' homepages may well be."""
    try:
        if is_blocked_url(link):
            return False
        parts = urlsplit(link)
        same = bool(own_site) and site(link) == own_site
    except ValueError:  # e.g. "http://[x": drop it rather than lose the export
        return False
    if not same and is_blocked_url(link, BLOCKED_LINK_DOMAINS):
        return False
    return not same or bool(parts.path.strip("/") or parts.query or parts.fragment)


def _filter_links(links_str: str | None, url: str) -> str:
    if not links_str:
        return ""
    try:
        own_site = site(url)
    except ValueError:
        own_site = ""
    return "; ".join(l.strip() for l in links_str.split(";") if l.strip() and _keep_link(l.strip(), own_site))


def _domain(address: str) -> str:
    return address.rpartition("@")[2].strip().lower()


def _split(value: str | None) -> list[str]:
    return [a for a in _join(value).split("; ") if a]


def _move_dead(row, problems: dict[str, str]) -> tuple[dict, dict[str, str]]:
    """The row with addresses on dead domains moved to check_emails, and those
    domains with their reasons. Nothing is changed in the database."""
    row = dict(row)
    dead: dict[str, str] = {}
    check = _split(row["check_emails"])
    for column in ("author_emails", "rep_emails"):
        if not row[column]:
            continue  # keep NULL ("never analyzed") apart from ""
        good = []
        for address in _split(row[column]):
            reason = problems.get(_domain(address))
            if reason:
                dead[_domain(address)] = reason
                if address not in check:
                    check.append(address)
            else:
                good.append(address)
        row[column] = "; ".join(good)
    row["check_emails"] = "; ".join(check)
    return row, dead


def _remove_listed(row, entries: set[str]) -> tuple[dict, list[str]]:
    """The row without the emails and contact links that hold an address on the
    do-not-email list, and those addresses. Nothing is changed in the database."""
    row = dict(row)
    listed: list[str] = []
    for column in ("author_emails", "rep_emails", "check_emails", "contact_links"):
        if not row.get(column):
            continue  # keep NULL apart from ""
        kept = []
        for item in _split(row[column]):
            found = listed_in(item, entries)
            listed += found
            if not found:
                kept.append(item)
        row[column] = "; ".join(kept)
    return row, list(dict.fromkeys(listed))


def website_url_rows(plan, entries: set[str]) -> list[list[str]]:
    """A previewed list as an ingest CSV: the cells of WEBSITE_URL_HEADER, one row per
    site and page it came from, listed addresses taken out. plan: ingest.ListPlan."""
    cells = []
    for planned in plan.sites:
        pairs = [(src, award) for src, award in planned.sources if src] or [("", "")]
        for src, award in pairs:
            cells.append([scrub(c, entries) for c in (planned.url, src, award)])
    return cells


def removed_note(count: int) -> str:
    """Says that addresses were taken out, never which."""
    return f"{count} address{'' if count == 1 else 'es'} removed: on your do-not-email list"


def _drop_repeats(row: dict, seen: dict[str, str]) -> tuple[dict, list[str]]:
    """One address, one send: the address stays sendable only on the first row
    that lists it. `seen` maps each address (lowercase) to that row's URL and is
    added to here. Returns the row without the repeats, and the URLs they were
    first listed on. Run after _move_dead, so a dead address never claims one."""
    row = dict(row)
    first_urls: list[str] = []
    for column in ("author_emails", "rep_emails"):
        if not row[column]:
            continue
        kept = []
        for address in _split(row[column]):
            first = seen.setdefault(address.lower(), row["url"])
            if first == row["url"]:
                kept.append(address)
            else:
                if first not in first_urls:
                    first_urls.append(first)
                row["dropped"] = row.get("dropped", 0) + 1
        row[column] = "; ".join(kept)
    return row, first_urls


def _status(row, links: str, listed: list[str]) -> str:
    """First matching rule wins. See the module docstring for the meanings."""
    if row["author_emails"] or row["rep_emails"]:
        return "ok"
    if row["check_emails"]:
        return "check by hand"
    if listed:
        return "do not email"
    if row["crawl_status"] != "crawled" or row["analyze_status"] != "done":
        return "check by hand"
    if row["author_emails"] is None:
        return "check by hand"  # analyzed by the old model; its results are not trusted
    if links:
        return "form only"
    if row["crawl_error"] or row["page_status"] not in (None, "", "ok"):
        return "check by hand"
    return "nothing found"


def _inner_page(url: str) -> bool:
    """Not a homepage: a rep address found from there may be a publisher's or shop's."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return True  # unknown, so flag it
    return bool(parts.path.strip("/") or parts.query)


def _note(row, dead: dict[str, str], listed: list[str], before: list[str],
          repeats: list[str]) -> str:
    """Short reasons a person might want to know, joined with "; "."""
    notes = []
    if row["author_emails"] or row["rep_emails"] or row["check_emails"]:
        notes += [f"from {u}" for u in _join(row["email_pages"]).split("; ") if u]
    notes += [f"{domain}: {reason}" for domain, reason in dead.items()]
    if listed:
        notes.append(removed_note(len(listed)))
    notes += [f"email already listed for {url}" for url in repeats]
    if before:
        notes.append(f"exported before: {', '.join(before)}")
    if row["rep_emails"] and _inner_page(row["url"]):
        notes.append("rep_emails from an inner page: may be the publisher's")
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


def _replace_file(path: Path, header: list[str], lines: list[list[str]]) -> None:
    """Write beside the target and then move over it, so an interrupted write
    leaves the old file whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        with temp.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            writer.writerows(lines)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _add_recipients(recipients: dict[str, list[str]], row: dict) -> None:
    """One entry per address whatever its case. The first row wins, except that
    an author address beats an earlier rep one. A rep address is flagged as
    possibly a publisher's only if no homepage row has it."""
    inner = _inner_page(row["url"])
    for kind, column in (("author", "author_emails"), ("rep", "rep_emails")):
        flag = "yes" if kind == "rep" and inner else ""
        for address in _split(row[column]):
            key = address.lower()
            if key not in recipients or (kind == "author" and recipients[key][1] == "rep"):
                recipients[key] = [address, kind, flag, row["url"], row["source_award"] or "",
                                   row["source_url"] or ""]
            elif kind == "rep" and not inner:
                recipients[key][2] = ""


def export(all_batches: bool = False, batch_id: int | None = None, out_path: Path | None = None,
           record: Callable[[list[str], int], None] | None = None, run_id: int | None = None) -> int:
    """Write the CSV and the mailing list. Scope: the run's list (its sites as
    pinned, see runstate) if `run_id` is given, else `batch_id` if given, else
    every batch with all_batches, else the latest ingestion. out_path defaults to
    export.csv, with the mailing list in hypermail.csv beside it; with another
    out_path the list is "<name>-hypermail.csv" beside that file.

    The listed addresses are recorded as exported. With `record`, they are
    handed to it (with their batch) instead. The run's own export (`run_id`)
    never records unless given a `record`: the app records only an explicit
    save (history.py). It fills the mail-domain cache from its check.
    "Exported before" there comes from history.previously_exported."""
    if out_path:
        out_path = Path(out_path)
        mail_list = out_path.with_name(f"{out_path.stem}-hypermail.csv")
    else:
        out_path = AUTHORS_CONTACTS_CSV
        mail_list = out_path.with_name("hypermail.csv")

    # Emptied first, so that an export that finds nothing or fails part way
    # can't leave an old list to be sent.
    _replace_file(mail_list, _MAIL_COLUMNS, [])

    try:
        do_not_email = load_do_not_email()
    except ValueError as exc:
        # An older CSV at this path may still name people who are on the list now.
        out_path.unlink(missing_ok=True)
        print(f"Error: {exc}\nNothing was exported.")
        logger.error("Export refused: %s", exc)
        return 1
    if do_not_email is not None:
        print(f"Do-not-email list: {len(do_not_email)} "
              f"entr{'y' if len(do_not_email) == 1 else 'ies'} applied.")

    if run_id is not None:
        rows = run_rows(run_id)
        scope = f"run {run_id}"
    else:
        rows, scope = _batch_rows(all_batches, batch_id)

    if not rows:
        print(f"No authors to export ({scope}).")
        print(f"Mailing list: {mail_list} (0 addresses)")
        return 0

    filtered = [_remove_listed(r, do_not_email or set()) for r in rows]
    exported_batch = max(r["batch_id"] for r in rows)
    if run_id is not None:
        run = get_run(run_id)
        if run is not None and run["batch_id"] is not None:
            exported_batch = run["batch_id"]
    if run_id is None:
        earlier = exported_before(exported_batch, any_other_batch=False)
    else:
        mentioned = {a.lower() for r, _ in filtered for c in ("author_emails", "rep_emails") for a in _split(r[c])}
        earlier = {k: v["date"] for k, v in history.previously_exported(mentioned).items()}

    # Dead mail domains bounce and hurt the sender's reputation. Checked now, not
    # stored: a domain can come back or go, so every export looks again.
    domains = {_domain(a) for r, _ in filtered for c in ("author_emails", "rep_emails") for a in _split(r[c])}
    problems = check_domains(domains - {""})
    if run_id is not None:
        store_problems(domains - {""}, problems)

    counts = dict.fromkeys(_STATUSES, 0)
    moved = repeated = 0
    unchecked = False
    seen: dict[str, str] = {}  # address (lowercase) -> the first row's URL that lists it
    recipients: dict[str, list[str]] = {}
    lines: list[list[str]] = []
    for original, listed in filtered:
        row, dead = _move_dead(original, problems)
        moved += len(_split(original["author_emails"]) + _split(original["rep_emails"])) - len(
            _split(row["author_emails"]) + _split(row["rep_emails"]))
        unchecked |= "could not be checked" in dead.values()
        # Before repeats are dropped: the list has its own one-per-address rules,
        # which need every row that has the address.
        _add_recipients(recipients, row)
        row, first_urls = _drop_repeats(row, seen)
        repeated += row.get("dropped", 0)
        links = _filter_links(row["contact_links"], row["url"])
        status = _status(row, links, listed)
        # Only a row that has nothing else to go on is a "repeat".
        if row.get("dropped") and status == "nothing found":
            status = "repeat"
        before = [a for a in _split(row["author_emails"]) + _split(row["rep_emails"])
                  if a.lower() in earlier]
        counts[status] += 1
        lines.append([
            row["url"],
            status,
            _join(row["author_emails"]),
            _join(row["rep_emails"]),
            _join(row["check_emails"]),
            links,
            _note(row, dead, listed, before, first_urls),
            row["source_award"] or "",
            row["source_url"] or "",
        ])

    # Last, over every cell: a listed address can also sit in a web address or an
    # error message (the note, url, source_url).
    def clean(cells: list[str]) -> list[str]:
        return [scrub(cell, do_not_email or set()) for cell in cells]

    _replace_file(out_path, _COLUMNS, [clean(line) for line in lines])
    _replace_file(mail_list, _MAIL_COLUMNS,
                  [clean([*entry, earlier.get(key, "")]) for key, entry in recipients.items()])
    # Only now: an address counts as exported once both files hold it.
    if record:
        record(list(recipients), exported_batch)
    elif run_id is None:
        record_exported(list(recipients), exported_batch)

    print(f"Exported {len(rows)} row(s) to {out_path} ({scope})")
    for status in _STATUSES:
        print(f"  {status:<14} {counts[status]}")
    print(f"Mailing list: {mail_list} ({len(recipients)} address{'' if len(recipients) == 1 else 'es'})")
    if moved:
        print(f"{moved} address(es) moved to check_emails: their domain can't take mail.")
    if repeated:
        print(f"{repeated} address(es) were already listed on an earlier row and were dropped here, "
              "so nobody is mailed twice.")
    if unchecked:
        print("Some domains could not be checked (no answer from DNS), so their addresses "
              "were put in check_emails. Run export again to check them again.")
    logger.info("Exported %d rows to %s (%s): %s", len(rows), out_path, scope, counts)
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
