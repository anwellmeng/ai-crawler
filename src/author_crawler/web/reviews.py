"""Lists that were read and not yet started, and starting one.

A list comes from an uploaded file or from collected award editions. Either way
a review is stored as the plan ingest made of it, and classified again
each time it is looked at. `stamp` covers what the person decides on, and is
compared inside the transaction that starts the search.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import asdict
from pathlib import Path
from uuid import UUID

from psycopg.types.json import Jsonb

from .. import planning
from ..export import WEBSITE_URL_HEADER, website_url_rows
from ..ingest import ListError, ListPlan, PlannedSite, plan_from_collections
from . import blocks, collecting, library, upload, workspace
from .jobs import Conflict, Jobs, NotFound, iso

KEEP_DAYS = 30
MAX_UNSTARTED = 20
STARTS_PER_HOUR, STARTS_PER_DAY = 10, 30


class Changed(Conflict):
    """What the person saw is no longer so; `review` is how it is now."""

    def __init__(self, review: dict) -> None:
        super().__init__("This list has changed since you looked at it. Check it again, then start.")
        self.review = review


class Incomplete(Exception):
    """A choice the start needs wasn't sent."""


def _dump(plan: ListPlan) -> dict:
    data = asdict(plan)
    data["unusable_count"] = len(plan.unusable)
    data["unusable"] = data["unusable"][:upload.UNUSABLE_SHOWN]
    return data


def _load(data: dict) -> ListPlan:
    return ListPlan(
        file_name=data["file_name"], blocked=data["blocked"], repeated=data["repeated"],
        unusable=[tuple(u) for u in data["unusable"]],
        sites=[PlannedSite(s["url"], s["key"], [tuple(p) for p in s["sources"]],
                           [tuple(a) for a in s.get("awards", [])]) for s in data["sites"]])


def _look(conn, row: dict) -> tuple[dict, planning.Review, ListPlan, set[str]]:
    """The review as the page shows it, and what starting it needs."""
    plan = _load(row["plan"])
    review = workspace.classify(conn, plan)
    retry = [s.key for s in review.sites if s.kind == "retry"]
    unknown = {r["page_key"] for r in conn.execute(
        "SELECT s.page_key FROM app.sites s WHERE s.page_key = ANY(%s) AND s.analyze_status = 'failed' "
        "AND (SELECT c.state FROM app.paid_calls c WHERE c.owner_id = s.owner_id AND c.site_id = s.id "
        "     ORDER BY c.id DESC LIMIT 1) = 'unknown'", (retry,))}
    saved = conn.execute("SELECT state FROM app.key_refs").fetchone()
    key = {"configured": saved is not None, "state": saved["state"] if saved else None}
    seen = [sorted((s.key, s.kind, s.kind == "outdated" and s.age_days is None) for s in review.sites),
            sorted(unknown), review.reuse_days, key]
    estimate = workspace.estimate(conn, review, "none")
    return {
        "id": str(row["id"]), "file_name": row["file_name"], "created_at": iso(row["created_at"]),
        "stamp": hashlib.sha256(json.dumps(seen).encode()).hexdigest(),
        "total": len(review.sites), "counts": review.counts,
        "outdated": [{"url": s.url, "age_days": s.age_days} for s in review.outdated()],
        "charge_unknown": [s.url for s in review.sites if s.key in unknown],
        "unusable": [{"line": line, "text": text} for line, text in review.unusable],
        "unusable_count": row["plan"]["unusable_count"],
        "blocked": review.blocked, "repeated": review.repeated, "reuse_days": review.reuse_days,
        "estimate": {name: estimate[name] for name in ("per_site", "low_each", "high_each")},
        "key": key,
        "source": row["source"],
    }, review, plan, unknown


def _tidy(conn) -> None:
    conn.execute("DELETE FROM app.reviews WHERE run_id IS NULL AND created_at < now() - make_interval(days => %s)",
                 (KEEP_DAYS,))


def _room(conn) -> None:
    held = conn.execute("SELECT count(*) AS n FROM app.reviews WHERE run_id IS NULL").fetchone()["n"]
    if held >= MAX_UNSTARTED:
        raise Conflict(f"You have {MAX_UNSTARTED} lists waiting to be started. Delete one first.")


def _keep(conn, user_id: UUID, plan: ListPlan, source: dict | None = None) -> dict:
    """Store a plan as a new review and return it as shown, if there is room."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"reviews:{user_id}",))
    _room(conn)
    row = conn.execute("INSERT INTO app.reviews (owner_id, file_name, plan, total, source) "
                       "VALUES (app.current_user_id(), %s, %s, %s, %s) RETURNING *",
                       (plan.file_name, Jsonb(_dump(plan)), len(plan.sites),
                        None if source is None else Jsonb(source))).fetchone()
    return _look(conn, row)[0]


def create(store, user_id: UUID, data: bytes, file_name: str) -> dict:
    with store.as_user(user_id) as conn:
        _tidy(conn)
        _room(conn)  # before the file is read
    plan = upload.read(data, file_name)
    with store.as_user(user_id) as conn:
        return _keep(conn, user_id, plan)


def from_collections(store, user_id: UUID, *, chosen: list[dict] | None = None, job_id: UUID | None = None,
                     award_id: str | None = None) -> dict:
    """A review of collected editions: those `chosen` ([{"id", "editions" or
    None}]), or what the job found, of one award if award_id is given."""
    with store.as_user(user_id) as conn:
        _tidy(conn)
        _room(conn)
        with library.opened(conn) as current:
            if job_id is None:
                ids = collecting.review_ids(conn, current, chosen)
            else:
                ids = collecting.job_ids(conn, job_id, award_id)
            with workspace.open_collections(conn, ids=ids, pairs=True):
                try:
                    plan = plan_from_collections(ids, collecting.names(conn, ids))
                except ListError as exc:
                    raise Conflict(exc.message) from None
        if len(plan.sites) > upload.MAX_SITES:
            raise Conflict(f"These editions have {len(plan.sites):,} websites. A search takes at most "
                           f"{upload.MAX_SITES:,}: choose fewer editions.")
        return _keep(conn, user_id, plan, collecting.source(conn, ids))


def websites_csv(store, user_id: UUID, review_id: UUID) -> tuple[str, str]:
    """(file name, text) of the review's list, as the desktop saves it, with
    what is on the do-not-email list taken out."""
    with store.as_user(user_id) as conn:
        plan = _load(_waiting(conn, review_id)["plan"])
        listed = blocks.entries(conn)
    return f"websites-{file_stem(plan.file_name)}.csv", ingest_csv(plan, listed)


def file_stem(name: str) -> str:
    """A list's or search's name, fit to be part of a file name."""
    stem = Path(name).stem if Path(name).suffix.lower() in (".csv", ".xlsx", ".xlsm") else name
    return re.sub(r"[^A-Za-z0-9 ._()+,-]+", "-", stem)[:80].strip(" .-") or "list"


def ingest_csv(plan: ListPlan, listed: frozenset[str]) -> str:
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(WEBSITE_URL_HEADER)
    writer.writerows(website_url_rows(plan, listed))
    return text.getvalue()


def listing(store, user_id: UUID) -> list[dict]:
    with store.as_user(user_id) as conn:
        _tidy(conn)
        rows = conn.execute("SELECT id, file_name, created_at, total FROM app.reviews WHERE run_id IS NULL "
                            "ORDER BY created_at DESC, id").fetchall()
    return [{"id": str(r["id"]), "file_name": r["file_name"], "created_at": iso(r["created_at"]),
             "total": r["total"]} for r in rows]


def _waiting(conn, review_id: UUID) -> dict:
    row = conn.execute("SELECT * FROM app.reviews WHERE id = %s AND run_id IS NULL "
                       "AND created_at >= now() - make_interval(days => %s)", (review_id, KEEP_DAYS)).fetchone()
    if row is None:
        raise NotFound("no such review")
    return row


def get(store, user_id: UUID, review_id: UUID) -> dict:
    with store.as_user(user_id) as conn:
        return _look(conn, _waiting(conn, review_id))[0]


def delete(store, user_id: UUID, review_id: UUID) -> None:
    with store.as_user(user_id) as conn:
        if not conn.execute("DELETE FROM app.reviews WHERE id = %s AND run_id IS NULL", (review_id,)).rowcount:
            raise NotFound("no such review")


def check_starts(conn) -> None:
    """Searches started, and retries and refreshes, count against the same limits."""
    recent = conn.execute(
        "SELECT count(*) FILTER (WHERE at > now() - interval '1 hour') AS hour, count(*) AS day FROM ("
        "  SELECT started_at AS at FROM app.reviews WHERE started_at > now() - interval '1 day' "
        "  UNION ALL SELECT created_at FROM app.jobs WHERE created_at > now() - interval '1 day' "
        "  AND (starts_with(idempotency_key, 'retry:') OR starts_with(idempotency_key, 'refresh:'))) t").fetchone()
    if recent["hour"] >= STARTS_PER_HOUR or recent["day"] >= STARTS_PER_DAY:
        raise Conflict(f"You have started many searches. At most {STARTS_PER_HOUR} an hour and "
                       f"{STARTS_PER_DAY} a day: try again later.")


def _make_run(conn, review_id: UUID, seen: str, refresh, ask_again: bool | None) -> UUID:
    """The review's run, made now if it has none. In one locked transaction."""
    row = conn.execute("SELECT * FROM app.reviews WHERE id = %s FOR UPDATE", (review_id,)).fetchone()
    if row is None:
        raise NotFound("no such review")
    if row["run_id"] is not None:
        return row["run_id"]
    shown, review, plan, unknown = _look(conn, _waiting(conn, review_id))
    if seen != shown["stamp"]:
        raise Changed(shown)
    if shown["outdated"] and refresh is None:
        raise Incomplete("Choose which of the older websites to check again.")
    if unknown and ask_again is None:
        raise Incomplete("Choose whether to ask Claude again about the websites you may have paid for.")
    saved = shown["key"]
    if not saved["configured"]:
        raise Conflict("Save your Claude key first.")
    if saved["state"] != "active":
        raise Conflict("Anthropic refused your saved Claude key. Save a working one first.")
    check_starts(conn)
    if refresh == "all":
        again = [s.url for s in review.outdated()]
    else:
        again = [] if refresh in (None, "none") else list(refresh)
    # Left out of the kinds, a lost answer's site stays failed and isn't queued.
    kinds = {s.key: s.kind for s in review.sites if ask_again or s.key not in unknown}
    run_id = workspace.create_run(conn, plan, kinds=kinds, refresh=again)
    conn.execute("UPDATE app.reviews SET run_id = %s, started_at = clock_timestamp(), plan = NULL WHERE id = %s",
                 (run_id, review_id))
    return run_id


def start(jobs: Jobs, user_id: UUID, review_id: UUID, seen: str, refresh, ask_again: bool | None) -> dict:
    """{"run_id", "job"}. Calling it again gives the same run and job, and
    finishes a start whose job couldn't be queued."""
    with jobs._locked(user_id) as conn:  # the jobs' own lock: they write the same sites
        run_id = _make_run(conn, review_id, seen, refresh, ask_again)
    with jobs.store.as_user(user_id) as conn:
        first = conn.execute("SELECT id FROM app.jobs WHERE run_id = %s ORDER BY created_at, id LIMIT 1",
                             (run_id,)).fetchone()
    job = jobs.status(user_id, first["id"]) if first else jobs.start(user_id, run_id, f"review:{review_id}")
    return {"run_id": str(run_id), "job": job}
