"""A person's searches and what they found. Reading only, but for the name and
the addresses left out of one search."""

from __future__ import annotations

import unicodedata
from concurrent.futures import ThreadPoolExecutor, wait
from uuid import UUID

from .. import eligibility, mail, planning, runstate
from ..db import get_conn
from ..ingest import ListPlan, PlannedSite
from ..utils import page_key
from . import blocks, exports, notes, reviews, workspace
from .jobs import Conflict, NotFound, iso, job_views, queue_pass, unknown_urls

MAX_RUN_NAME = 120
LOOKUP_SECONDS = 15.0        # of mail lookups in one request; the page asks again for the rest
_LOOKUPS_AT_ONCE = 1_000
_lookups = ThreadPoolExecutor(max_workers=20, thread_name_prefix="mx")


# ── Searches ──────────────────────────────────────────────────────────────────

def runs(store, user_id: UUID, *, limit: int = 20, run_id: UUID | None = None) -> list[dict]:
    """Newest first, each with its latest job."""
    with store.as_user(user_id) as conn:
        rows = conn.execute(
            "SELECT r.id, r.file_name, r.name, r.state, r.created_at, r.started_at, r.ended_at, r.cost, r.error, "
            "       (SELECT count(*) FROM app.run_sites s WHERE s.owner_id = r.owner_id AND s.run_id = r.id) AS sites, "
            "       (SELECT j.id FROM app.jobs j WHERE j.owner_id = r.owner_id AND j.run_id = r.id "
            "        ORDER BY j.created_at DESC LIMIT 1) AS job "
            "FROM app.runs r WHERE %s::uuid IS NULL OR r.id = %s ORDER BY r.created_at DESC, r.id LIMIT %s",
            (run_id, run_id, limit)).fetchall()
        ids = [r["job"] for r in rows if r["job"]]
        latest = {job["id"]: job for job in job_views(conn, "j.id = ANY(%s::uuid[])", [ids], len(ids))} if ids else {}
    return [{"id": str(r["id"]), "file_name": r["file_name"], "name": r["name"], "state": r["state"],
             "created_at": iso(r["created_at"]), "started_at": iso(r["started_at"]), "ended_at": iso(r["ended_at"]),
             "websites": r["sites"], "cost": float(r["cost"]), "error": r["error"],
             "job": latest.get(str(r["job"]))} for r in rows]


def run(store, user_id: UUID, run_id: UUID) -> dict:
    found = runs(store, user_id, run_id=run_id)
    if not found:
        raise NotFound("no such search")
    return found[0]


def rename(store, user_id: UUID, run_id: UUID, name: str | None) -> dict:
    name = "".join(c for c in name or "" if not unicodedata.category(c).startswith("C")).strip() or None
    if name and len(name) > MAX_RUN_NAME:
        raise ValueError(f"A name can be at most {MAX_RUN_NAME} characters.")
    with store.as_user(user_id) as conn:
        if not conn.execute("UPDATE app.runs SET name = %s WHERE id = %s", (name, run_id)).rowcount:
            raise NotFound("no such search")
    return run(store, user_id, run_id)


# ── Results ───────────────────────────────────────────────────────────────────

def _look_up(domains: set[str]) -> dict[str, str]:
    """domain -> mail.check_domains' answer ('' takes mail), for those answered
    in time. MX questions only: nothing connects to the domain."""
    asked = {_lookups.submit(mail.check_domains, {d}): d for d in sorted(domains)[:_LOOKUPS_AT_ONCE]}
    done, late = wait(asked, timeout=LOOKUP_SECONDS)
    for future in late:
        future.cancel()
    return {asked[f]: f.result().get(asked[f], "") for f in done if f.exception() is None}


def _open(conn, run_id: UUID) -> tuple[workspace.Workspace, frozenset[str]]:
    """The run without page text, and the do-not-email list."""
    try:
        ws = workspace.open_run(conn, run_id, markdown=False)
    except LookupError:
        raise NotFound("no such search") from None
    return ws, blocks.entries(conn)


def _running(header: dict) -> bool:
    return bool(header["job"]) and header["job"]["state"] not in ("done", "stopped", "failed")


def results(store, user_id: UUID, run_id: UUID, export_key: str | None = None) -> dict:
    header = run(store, user_id, run_id)
    with store.as_user(user_id) as conn:
        ws, listed = _open(conn, run_id)
    with ws:  # no connection, no transaction: looking domains up can take a while
        unknown = workspace.unknown_domains(ws, entries=listed)  # none only blocked addresses are on
        answers = _look_up(unknown) if unknown else {}
        with store.as_user(user_id) as conn:
            if answers:
                workspace.store_domain_checks(conn, set(answers), {d: p for d, p in answers.items() if p})
            listed = blocks.entries(conn)  # again: what was blocked during the lookups counts
            unpaid = unknown_urls(conn, run_id)
            before = exports.history(conn, workspace.addresses(ws, entries=listed), export_key)
        found = workspace.evaluate_open(ws, entries=listed, history=before, answers=answers)
        shown = _shown(found)  # before the bind below, which the screen doesn't show
        # What Retry and Refresh would do, found as prepare finds it. Nothing is saved.
        runstate.bind_results(ws.run_id, final=False)
        retry = set(runstate.retryable_urls(ws.run_id)) - unpaid
        statuses = runstate.site_status(ws.run_id)
        with get_conn() as local:
            pinned = {r[0] for r in local.execute(
                "SELECT url FROM run_sites WHERE run_id = ? AND result_id IS NOT NULL", (ws.run_id,))}
        refresh = (pinned - unpaid) | retry  # prepare("refresh") queues the failed ones too
    for site in shown["websites"]:
        site["retryable"] = site["url"] in retry
        site["failed"] = statuses.get(site["url"]) == "failed"
    running = _running(header)
    return {"run": header, "unchecked_domains": len(unknown) - len(answers), **shown,
            "actions": {"retry": 0 if running else len(retry), "refresh": 0 if running else len(refresh)}}


def _refused(url: str, note: str) -> bool:
    """Whether the homepage itself was refused. The note's "blocked: <url>" entries
    are read as crawl._blocked_links reads them (crawl.py needs crawl4ai)."""
    try:
        own = page_key(url)
        return any(page_key(part.removeprefix("blocked: ")) == own
                   for part in note.split("; ") if part.startswith("blocked: "))
    except ValueError:
        return False


def _shown(found: eligibility.Evaluation) -> dict:
    """The contract's shape. An address whose domain has had no answer is
    "unverified" here, though the desktop files it with the dead ones: it may be
    fine, and it can't be sent to either way."""
    websites, where = [], {}
    for site in found.websites:
        addresses = []
        for entry in site["addresses"]:
            if entry["state"] == "dead" and entry["reason"] == mail._UNCHECKED:
                entry["state"] = "unverified"
            where.setdefault(entry["address"].lower(), []).append((site["url"], entry))
            kind = entry["column"].removesuffix("_emails")
            addresses.append({"address": entry["address"], "type": kind, "state": entry["state"],
                              "page": entry["page"]})
        websites.append({
            "url": site["url"], "status": site["status"], "note": notes.plain(site["note"]),
            "checked_on": site["checked_on"], "refused": _refused(site["url"], site["note"]),
            "refreshing": site["refreshing"], "refresh_error": site["refresh_error"],
            "addresses": addresses, "contact_links": [l for l in (site["links"] or "").split("; ") if l],
            "sources": [{"source_url": s["source_url"], "source_award": s["source_award"]} for s in site["sources"]]})
    recipients = [{
        "address": p["address"], "type": p["type"], "publisher_possible": p["publisher_possible"],
        "sites": p["sites"], "excluded": bool(p["excluded"]), "selected_by_default": p["selected_by_default"],
        "free_mail": p["free_mail"], "previously_exported": p["previously_exported"]} for p in found.recipients]
    return {"websites": websites, "recipients": recipients,
            "counts": eligibility._counts(found.websites, found.recipients, where)}


def _evaluated(store, user_id: UUID, run_id: UUID) -> tuple[eligibility.Evaluation, frozenset[str]]:
    """As results evaluates it, but no domain is looked up: one never asked about
    counts as taking mail. So not for showing or sending addresses."""
    with store.as_user(user_id) as conn:
        ws, listed = _open(conn, run_id)
    with ws:
        answers = dict.fromkeys(workspace.unknown_domains(ws, entries=listed), "")
        return workspace.evaluate_open(ws, entries=listed, history={}, answers=answers), listed


# ── Acting on them ────────────────────────────────────────────────────────────

def set_excluded(store, user_id: UUID, run_id: UUID, addresses: list[str], excluded: bool) -> dict:
    """Leave addresses out of this search, or take them back. Only its recipients."""
    found, _ = _evaluated(store, user_id, run_id)
    known = {p["address"].lower() for p in found.recipients}
    chosen = sorted(known & {a.strip().lower() for a in addresses})
    with store.as_user(user_id) as conn:
        if excluded:
            changed = conn.execute(
                "INSERT INTO app.run_exclusions (owner_id, run_id, address) "
                "SELECT app.current_user_id(), %s, address FROM unnest(%s::text[]) AS address "
                "ON CONFLICT DO NOTHING", (run_id, chosen)).rowcount
        else:
            changed = conn.execute("DELETE FROM app.run_exclusions WHERE run_id = %s AND address = ANY(%s)",
                                   (run_id, chosen)).rowcount
    return {"changed": changed}


def pass_preview(store, user_id: UUID, run_id: UUID, action: str, urls: list[str] | None) -> dict:
    """What Retry or Refresh would queue, and what Claude would likely cost. Writes nothing."""
    if _running(run(store, user_id, run_id)):
        raise Conflict("This search is already going.")
    with store.as_user(user_id) as conn:
        queued = queue_pass(conn, run_id, action, urls, save=False)
        # "moved" takes a result already there: nothing is fetched or paid for.
        paid = queued["crawl"] + queued["analyze"] + queued["refresh"]
        counts = dict.fromkeys(planning.KINDS, 0) | {"new": paid}
        estimate = workspace.estimate(conn, planning.Review(counts=counts), "none")
    return {"websites": paid, "updated": queued["moved"],
            "estimate": {k: estimate[k] for k in ("per_site", "low", "high", "low_each", "high_each")}}


def refused_csv(store, user_id: UUID, run_id: UUID) -> tuple[str, str]:
    """(file name, text): the websites that refused our server, as a list the desktop reads."""
    header = run(store, user_id, run_id)
    found, listed = _evaluated(store, user_id, run_id)
    sites = [PlannedSite(w["url"], "", [(s["source_url"], s["source_award"]) for s in w["sources"]])
             for w in found.websites if _refused(w["url"], w["note"])]
    name = reviews.file_stem(header["name"] or header["file_name"])
    return f"refused-{name}.csv", reviews.ingest_csv(ListPlan(header["file_name"], sites), listed)
