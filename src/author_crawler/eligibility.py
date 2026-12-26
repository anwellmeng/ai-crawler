"""One set of rules for a run: each website's status, which addresses can be
emailed, which are picked by default, the counts and the mailing list.

The screen, the counts and the saved files all come from one Evaluation, so
they can't disagree. The rules are export's: its helpers are imported, not
copied, and applied in export's order:

  1. _remove_listed   the do-not-email list
  2. _move_dead       addresses on domains that can't take mail go to check_emails
  3. _add_recipients  one entry per address, keeping every site it is on
  4. _drop_repeats    one address, one send: only the first site keeps it
  5. _filter_links
  6. _status          with the "repeat" rule

A run's exclusions and an address's history never change a site's status; they
only decide which recipients are picked by default. A selection can pick among
the eligible recipients and nothing else: the do-not-email list, dead domains,
unverified addresses and repeats are never overridden.

`evaluate` is pure with respect to the list, the domain problems, the history
and the exclusions (the caller loads them; `load` does). It reads the run's
pinned results. Listed addresses appear in an Evaluation (the screen marks
them); every file written from it must go through suppress.scrub.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field

from .config import FREE_MAIL_DOMAINS
from .db import get_conn
from .export import (_add_recipients, _domain, _drop_repeats, _filter_links, _move_dead,
                     _note, _remove_listed, _split, _status)
from .history import previously_exported
from .mail import cached_problems
from .runstate import refresh_info, run_rows, snapshot_dates
from .suppress import listed_in, load_do_not_email

_EMAIL_COLUMNS = ("author_emails", "rep_emails", "check_emails")
_BLOCKED_ORDER = ("listed", "dead", "unverified", "repeat")


@dataclass
class Evaluation:
    run_id: int
    websites: list[dict] = field(default_factory=list)
    recipients: list[dict] = field(default_factory=list)
    counts: dict = field(default_factory=dict)

    def recipient(self, address: str) -> dict | None:
        key = address.strip().lower()
        return next((r for r in self.recipients if r["address"].lower() == key), None)

    def states(self, address: str) -> set[str]:
        """Every state the address has across the sites, for explaining a refusal."""
        key = address.strip().lower()
        return {a["state"] for w in self.websites for a in w["addresses"] if a["address"].lower() == key}


# ── Loading ───────────────────────────────────────────────────────────────────

def _run_facts(run_id: int) -> tuple[dict, dict]:
    """(url -> every source of the site, url -> {address (lower): page}) from the run's own records."""
    sources: dict[str, list[dict]] = {}
    pages: dict[str, dict[str, str]] = {}
    with get_conn() as conn:
        for r in conn.execute(
                """SELECT url, source_url, source_award, award_id, edition FROM run_sources
                   WHERE run_id = ? ORDER BY url, position""", (run_id,)):
            sources.setdefault(r["url"], []).append(
                {"source_url": r["source_url"], "source_award": r["source_award"],
                 "award_id": r["award_id"], "edition": r["edition"]})
        for r in conn.execute(
                """SELECT rs.url, s.email_sources FROM run_sites rs
                   JOIN site_results s ON s.id = rs.result_id WHERE rs.run_id = ?""", (run_id,)):
            try:
                found = json.loads(r["email_sources"]) if r["email_sources"] else None
            except ValueError:
                found = None
            if isinstance(found, dict):  # a legacy snapshot has none: never guess a page
                pages[r["url"]] = {str(a).lower(): p for a, p in found.items() if p}
    return sources, pages


def exclusions(run_id: int) -> dict[str, str]:
    """address (lowercase) -> when it was excluded from this run."""
    with get_conn() as conn:
        return {r["address"]: r["excluded_at"] for r in conn.execute(
            "SELECT address, excluded_at FROM run_exclusions WHERE run_id = ?", (run_id,))}


def _sendable(rows: list[dict], entries: set[str]) -> list[str]:
    """Every address in the author and rep columns that is not on the list, in order."""
    found: dict[str, str] = {}
    for row in rows:
        row, _ = _remove_listed(row, entries)
        for column in ("author_emails", "rep_emails"):
            for address in _split(row[column]):
                found.setdefault(address.lower(), address)
    return list(found.values())


def load(run_id: int, *, recheck_domains=None, entries: set[str] | None = None) -> Evaluation:
    """Everything `evaluate` needs, loaded: the do-not-email list (raises
    ValueError if it can't be honoured, unless `entries` is given), the cached
    domain problems (looking up only domains never checked, and
    `recheck_domains` afresh), the history and the run's exclusions."""
    if entries is None:
        entries = load_do_not_email() or set()
    rows = run_rows(run_id)
    addresses = _sendable(rows, entries)
    domains = {_domain(a) for a in addresses}
    problems = cached_problems(domains)
    if recheck_domains:
        again = {d for d in recheck_domains if d}
        problems = {d: p for d, p in problems.items() if d not in again}
        problems.update(cached_problems(again, recheck=True))
    return evaluate(run_id, entries=entries, problems=problems,
                    history=previously_exported({a.lower() for a in addresses}),
                    exclusions=exclusions(run_id), rows=rows)


# ── Evaluating ────────────────────────────────────────────────────────────────

def _address_list(original: dict, kept: set[str], repeated: set[str], problems, entries,
                  pages: dict, url: str) -> list[dict]:
    """The addresses a site shows: where each is, what became of it, and the page it came from."""
    found: dict[str, dict] = {}
    for column in _EMAIL_COLUMNS:
        for address in _split(original[column]):
            key = address.lower()
            if key in found:
                continue
            if listed_in(address, entries):
                state = "listed"
            elif column == "check_emails":
                state = "dead" if _domain(address) in problems else "unverified"
            elif key in kept:
                state = "eligible"
            elif key in repeated:
                state = "repeat"
            else:
                state = "dead"
            found[key] = {"address": address, "column": column, "state": state,
                          "reason": problems.get(_domain(address)) if state == "dead" else None,
                          "page": pages.get(url, {}).get(key), "also_on": []}
    return list(found.values())


def evaluate(run_id: int, *, entries, problems, history, exclusions, rows=None) -> Evaluation:
    """The run's websites, recipients and counts. `entries` is the do-not-email
    list (empty for none), `problems` the domains that can't take mail
    (domain -> reason), `history` previously_exported's answer and `exclusions`
    address (lowercase) -> time. `rows` is run_rows(run_id), if the caller has it."""
    if entries is None:  # a list that wasn't read is not an empty one
        raise TypeError("entries is needed")
    rows = run_rows(run_id) if rows is None else rows
    sources, pages = _run_facts(run_id)
    dates, info = snapshot_dates(run_id), refresh_info(run_id)
    seen: dict[str, str] = {}
    recipients: dict[str, list] = {}
    sites_of: dict[str, list[str]] = {}
    websites: list[dict] = []

    for original in rows:
        row, listed = _remove_listed(original, entries)
        row, dead = _move_dead(row, problems)
        _add_recipients(recipients, row)
        for column in ("author_emails", "rep_emails"):
            for address in _split(row[column]):
                urls = sites_of.setdefault(address.lower(), [])
                if row["url"] not in urls:
                    urls.append(row["url"])
        before_repeats = {a.lower() for c in ("author_emails", "rep_emails") for a in _split(row[c])}
        row, first_urls = _drop_repeats(row, seen)
        after = {a.lower() for c in ("author_emails", "rep_emails") for a in _split(row[c])}
        links = _filter_links(row["contact_links"], row["url"])
        status = _status(row, links, listed)
        if row.get("dropped") and status == "nothing found":  # a row with nothing else to go on
            status = "repeat"
        before = [a for a in _split(row["author_emails"]) + _split(row["rep_emails"])
                  if a.lower() in history]
        url = row["url"]
        websites.append({
            "url": url, "status": status, "note": _note(row, dead, listed, before, first_urls),
            "links": links, "sources": sources.get(url, []), "checked_on": dates.get(url),
            "refresh_error": info.get(url, {}).get("refresh_error"),
            "refreshing": bool(info.get(url, {}).get("refreshing")),
            "addresses": _address_list(original, after, before_repeats - after, problems, entries, pages, url),
            "author_emails": row["author_emails"] or "", "rep_emails": row["rep_emails"] or "",
            "check_emails": row["check_emails"] or "",
            "source_award": original["source_award"] or "", "source_url": original["source_url"] or "",
        })

    where: dict[str, list[tuple[str, dict]]] = {}
    for site in websites:
        for entry in site["addresses"]:
            where.setdefault(entry["address"].lower(), []).append((site["url"], entry))
    for key, found in where.items():
        for url, entry in found:
            entry["also_on"] = [u for u, _ in found if u != url]

    people = []
    for key, (address, kind, flag, first_url, award, award_page) in recipients.items():
        previous = history.get(key)
        excluded = exclusions.get(key)
        people.append({
            "address": address, "type": kind, "publisher_possible": bool(flag),
            "sites": sites_of.get(key, [first_url]),
            "pages": {u: pages[u][key] for u in sites_of.get(key, []) if key in pages.get(u, {})},
            "previously_exported": previous, "excluded": excluded,
            "selected_by_default": not excluded and not previous,
            "website": first_url, "award": award, "award_page": award_page,
            "free_mail": _domain(address) in FREE_MAIL_DOMAINS,
        })
    return Evaluation(run_id, websites, people, _counts(websites, people, where))


def _counts(websites: list[dict], people: list[dict], where: dict) -> dict:
    selected = [p for p in people if p["selected_by_default"]]
    blocked: Counter = Counter()
    eligible = {p["address"].lower() for p in people}
    for key, found in where.items():
        if key in eligible:
            continue
        states = {e["state"] for _, e in found}
        reason = next((s for s in _BLOCKED_ORDER if s in states), None)
        if reason:
            blocked[reason] += 1
    return {
        "websites": dict(Counter(w["status"] for w in websites)),
        "recipients": {
            "eligible": len(people), "selected": len(selected),
            "authors": sum(p["type"] == "author" for p in selected),
            "reps": sum(p["type"] == "rep" for p in selected),
            "previously_exported": sum(bool(p["previously_exported"]) and not p["excluded"] for p in people),
            "excluded": sum(bool(p["excluded"]) for p in people),
            "publisher_possible": sum(p["publisher_possible"] for p in people),
        },
        "blocked": {reason: blocked.get(reason, 0) for reason in _BLOCKED_ORDER},
    }


# ── The mailing list ──────────────────────────────────────────────────────────

def chosen(evaluation: Evaluation, selection=None) -> list[dict]:
    """The recipients a selection picks, in list order. None is the default
    selection. Names that aren't eligible recipients are ignored."""
    if selection is None:
        return [p for p in evaluation.recipients if p["selected_by_default"]]
    wanted = {str(a).strip().lower() for a in selection}
    return [p for p in evaluation.recipients if p["address"].lower() in wanted]


def mailing_rows(evaluation: Evaluation, selection=None) -> list[list[str]]:
    """The HyperMail rows, export's columns in export's order (_MAIL_COLUMNS)."""
    return [[p["address"], p["type"], "yes" if p["publisher_possible"] else "", p["website"], p["award"],
             p["award_page"], (p["previously_exported"] or {}).get("date") or ""]
            for p in chosen(evaluation, selection)]


def report_rows(evaluation: Evaluation) -> list[list[str]]:
    """The website report, export's columns in export's order (_COLUMNS), every site."""
    return [[w["url"], w["status"], _join_list(w["author_emails"]), _join_list(w["rep_emails"]),
             _join_list(w["check_emails"]), w["links"], w["note"], w["source_award"], w["source_url"]]
            for w in evaluation.websites]


def _join_list(value: str) -> str:
    return "; ".join(_split(value))
