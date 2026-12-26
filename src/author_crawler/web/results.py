"""A person's searches and what they found. Reading only, but for the name."""

from __future__ import annotations

import unicodedata
from concurrent.futures import ThreadPoolExecutor, wait
from uuid import UUID

from .. import eligibility, mail
from . import blocks, workspace
from .jobs import NotFound, iso, job_views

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


def results(store, user_id: UUID, run_id: UUID) -> dict:
    header = run(store, user_id, run_id)
    try:
        with store.as_user(user_id) as conn:
            ws = workspace.open_run(conn, run_id, markdown=False)
            listed = blocks.entries(conn)
    except LookupError:
        raise NotFound("no such search") from None
    with ws:  # no connection, no transaction: looking domains up can take a while
        unknown = workspace.unknown_domains(ws, entries=listed)  # none only blocked addresses are on
        answers = _look_up(unknown) if unknown else {}
        with store.as_user(user_id) as conn:
            if answers:
                workspace.store_domain_checks(conn, set(answers), {d: p for d, p in answers.items() if p})
            listed = blocks.entries(conn)  # again: what was blocked during the lookups counts
        found = workspace.evaluate_open(ws, entries=listed, history={}, answers=answers)
    return {"run": header, "unchecked_domains": len(unknown) - len(answers), **_shown(found)}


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
            "url": site["url"], "status": site["status"], "note": site["note"], "checked_on": site["checked_on"],
            "addresses": addresses, "contact_links": [l for l in (site["links"] or "").split("; ") if l],
            "sources": [{"source_url": s["source_url"], "source_award": s["source_award"]} for s in site["sources"]]})
    return {"websites": websites, "counts": eligibility._counts(found.websites, found.recipients, where)}
