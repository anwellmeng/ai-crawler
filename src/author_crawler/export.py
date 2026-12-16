"""
Export stage.

Two responsibilities:
1. export()     — write a fresh CSV with one row per site in scope, whatever
                  happened to it, so nothing silently disappears.
                  Defaults to the most recent ingestion (latest batch_id);
                  pass all_batches=True to export every site.
                  Also writes hypermail.csv next to it: the mailing list, one
                  row per sendable address.
                  Addresses on the do-not-email list are left out of both, and
                  ones an earlier batch exported are marked (see suppress.py).
2. dump_markdown() — write markdown from the DB back to disk for inspection.

The CSV is always written fresh (not appended) so re-running export
never produces duplicates or stale rows.  The URL column is included
so every row can be traced back to its source.

Each row gets a status that says what to do with it:
  ok             author_emails / rep_emails can be bulk-sent
  form only      no email, but a contact form link was found
  check by hand  a person should look: unverified emails, failed or odd pages
  nothing found  the page was read and has no contact info
  do not email   every address found is on the do-not-email list
"""

from __future__ import annotations

import csv
import hashlib
import logging
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from .config import AUTHORS_CONTACTS_CSV, BLOCKED_LINK_DOMAINS, OUTPUTS_DIR
from .db import get_conn
from .mail import check_domains
from .suppress import exported_before, is_listed, load_do_not_email, record_exported
from .utils import is_blocked_url, site

logger = logging.getLogger(__name__)

_COLUMNS = ["url", "status", "author_emails", "rep_emails", "check_emails", "contact_links", "note",
            "source_award", "source_url"]
_STATUSES = ["ok", "form only", "check by hand", "nothing found", "do not email"]
_MAIL_COLUMNS = ["email", "type", "publisher_possible", "website", "award", "award_page", "exported_before"]


# ── CSV export ────────────────────────────────────────────────────────────────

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
    """The row without the addresses on the do-not-email list, and those
    addresses. Nothing is changed in the database."""
    row = dict(row)
    listed: list[str] = []
    for column in ("author_emails", "rep_emails", "check_emails"):
        if not row[column]:
            continue  # keep NULL apart from ""
        kept = []
        for address in _split(row[column]):
            if is_listed(address, entries):
                listed.append(address)
            else:
                kept.append(address)
        row[column] = "; ".join(kept)
    return row, list(dict.fromkeys(listed))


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


def _note(row, dead: dict[str, str], listed: list[str], before: list[str]) -> str:
    """Short reasons a person might want to know, joined with "; "."""
    notes = []
    if row["author_emails"] or row["rep_emails"] or row["check_emails"]:
        notes += [f"from {u}" for u in _join(row["email_pages"]).split("; ") if u]
    notes += [f"{domain}: {reason}" for domain, reason in dead.items()]
    if listed:
        notes.append(f"on your do-not-email list: {', '.join(listed)}")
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


def _write_mail_list(path: Path, entries: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(_MAIL_COLUMNS)
        writer.writerows(entries)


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


def export(all_batches: bool = False) -> int:
    query = """SELECT url, crawl_status, crawl_error, analyze_status, analyze_error,
                      author_emails, rep_emails, check_emails, contact_links, page_status,
                      email_pages, source_award, source_url, batch_id
               FROM authors"""
    if not all_batches:
        # Scope to the most recent ingestion only.
        query += " WHERE batch_id = (SELECT MAX(batch_id) FROM authors)"
    with get_conn() as conn:
        rows = conn.execute(query + " ORDER BY rowid").fetchall()

    # Emptied first, so that an export that finds nothing or fails part way
    # can't leave an old list to be sent.
    mail_list = AUTHORS_CONTACTS_CSV.with_name("hypermail.csv")
    mail_list.parent.mkdir(parents=True, exist_ok=True)
    _write_mail_list(mail_list, [])

    try:
        do_not_email = load_do_not_email()
    except ValueError as exc:
        # An older export.csv may still name people who are on the list now.
        AUTHORS_CONTACTS_CSV.unlink(missing_ok=True)
        print(f"Error: {exc}\nNothing was exported.")
        logger.error("Export refused: %s", exc)
        return 1
    if do_not_email is not None:
        print(f"Do-not-email list: {len(do_not_email)} "
              f"entr{'y' if len(do_not_email) == 1 else 'ies'} applied.")

    scope = "all batches" if all_batches else "latest ingestion"
    if not rows:
        print(f"No authors to export ({scope}).")
        print(f"Mailing list: {mail_list} (0 addresses)")
        return 0

    filtered = [_remove_listed(r, do_not_email or set()) for r in rows]
    batch_id = max(r["batch_id"] for r in rows)
    earlier = exported_before(batch_id)

    # Dead mail domains bounce and hurt the sender's reputation. Checked now, not
    # stored: a domain can come back or go, so every export looks again.
    domains = {_domain(a) for r, _ in filtered for c in ("author_emails", "rep_emails") for a in _split(r[c])}
    problems = check_domains(domains - {""})

    recipients: dict[str, list[str]] = {}
    counts = dict.fromkeys(_STATUSES, 0)
    moved = 0
    unchecked = False
    with AUTHORS_CONTACTS_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(_COLUMNS)
        for original, listed in filtered:
            row, dead = _move_dead(original, problems)
            moved += len(_split(original["author_emails"]) + _split(original["rep_emails"])) - len(
                _split(row["author_emails"]) + _split(row["rep_emails"]))
            unchecked |= "could not be checked" in dead.values()
            links = _filter_links(row["contact_links"], row["url"])
            status = _status(row, links, listed)
            before = [a for a in _split(row["author_emails"]) + _split(row["rep_emails"])
                      if a.lower() in earlier]
            counts[status] += 1
            _add_recipients(recipients, row)
            writer.writerow([
                row["url"],
                status,
                _join(row["author_emails"]),
                _join(row["rep_emails"]),
                _join(row["check_emails"]),
                links,
                _note(row, dead, listed, before),
                row["source_award"] or "",
                row["source_url"] or "",
            ])

    _write_mail_list(mail_list, [[*entry, earlier.get(key, "")] for key, entry in recipients.items()])
    record_exported(list(recipients), batch_id)

    print(f"Exported {len(rows)} row(s) to {AUTHORS_CONTACTS_CSV} ({scope})")
    for status in _STATUSES:
        print(f"  {status:<14} {counts[status]}")
    print(f"Mailing list: {mail_list} ({len(recipients)} address{'' if len(recipients) == 1 else 'es'})")
    if moved:
        print(f"{moved} address(es) moved to check_emails: their domain can't take mail.")
    if unchecked:
        print("Some domains could not be checked (no answer from DNS), so their addresses "
              "were put in check_emails. Run export again to check them again.")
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
