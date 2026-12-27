"""Jobs: working through a run's phases in containers, at most two jobs at once.

A job is one search over one run, one collection of award editions
(web/collecting.py) or one step of adding an award (web/adding.py). All go

    queued   -> running   it is the oldest ready job and one of the two places is free
    running  -> running   an attempt ends, or dies, and the next one is made
    running  -> waiting   all that is left is held by the person's other job (place given back)
    waiting  -> queued    a site is released
    running  -> stopping  asked to stop while a worker is on it
    any      -> done, stopped or failed

An attempt is one container's work on one phase. It has a token, and a lease the
worker extends by heartbeat; an attempt whose lease runs out is dead, and every
write it then tries is refused in the transaction that would have made it.

Every transaction here takes one advisory lock first, so the rules hold however
many web instances there are, and no two of them can deadlock. Nothing is
launched inside a transaction: the attempt is saved, then the container started.
The watchdog finds what didn't start or stopped answering (sweep), and a
person's list of jobs sweeps too if it sees the watchdog has missed something.

A job that can't be prepared is tried again, further apart each time, and ends
as failed after MAX_FAILURES tries, so nothing keeps the database awake for ever.

Why two jobs can't wait for each other: a job waits only when it could claim
nothing, and it gives up every claim and its place as it does. So whoever holds
a claim holds a place or wants one, and never waits for another claim. A
collect job claims no sites and never waits, and neither does a discover job.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator, Protocol
from uuid import UUID, uuid4

import psycopg

from .. import db, runstate
from ..config import LLM_PRICE_INPUT, LLM_PRICE_OUTPUT
from ..diagnostics import redact
from . import adding, collecting, phases, workspace
from .common import Conflict, NotFound, iso
from .store import Store
from .workspace import Workspace

logger = logging.getLogger(__name__)

LEASE_SECONDS = 120          # a heartbeat extends it by this; the worker sends one every 20
LAUNCH_GRACE_SECONDS = 300   # for a container to start and claim
LAUNCH_RETRY_SECONDS = 60    # after a launch that failed, or whose reply was lost
LIMIT_SECONDS = 2 * 3600     # of work per job
MAX_FAILURES = 3             # attempts of one phase in a row that finished no site, or tries to prepare a job
OVERDUE_SECONDS = 60         # past a lease, before a person's list of jobs does the watchdog's work
# What a worker may say it ended with. The crawl container is untrusted and can say less.
_CRAWL_OUTCOMES = ("done", "stopped", "failed", "out_of_time", "cannot_start")
OUTCOMES = (*_CRAWL_OUTCOMES, "key_rejected", "no_credit", "no_model")
_LOCK = 781203               # the same as in migrations/0003
_LIVE = ("new", "claimed")
_ENDED = ("done", "stopped", "failed")
_ERROR_LENGTH = 300

# A site of the run that still needs a phase: the phases' own conditions.
_NEEDS = f"url IN ({db.WORK_SITES}) AND ({' OR '.join(f'({w})' for w in phases._WHERE.values())})"

# A site that needs one of the phases, in Postgres (phases._WHERE, for app.sites).
_STILL_NEEDS = ("s.crawl_status = 'pending' OR (s.crawl_status = 'crawled' AND s.analyze_status = 'pending') "
                "OR (s.crawl_status = 'crawled' AND s.analyze_status = 'done' AND NOT s.rescanned "
                "AND s.page_status = 'contact_page_missing' AND coalesce(s.contact_page_url, '') != '' "
                "AND coalesce(s.author_emails, '') = '' AND coalesce(s.rep_emails, '') = '' "
                "AND coalesce(s.check_emails, '') = '')")

# A run's sites whose last paid call ended unknown and that still show for it.
_UNKNOWN = ("FROM app.run_sites rs JOIN app.sites s ON s.owner_id = rs.owner_id AND s.id = rs.site_id "
            "WHERE rs.run_id = %s AND s.analyze_status = 'failed' "
            "AND (rs.result_id IS NULL OR rs.refresh_requested_at IS NOT NULL OR rs.refresh_error IS NOT NULL) "
            "AND (SELECT c.state FROM app.paid_calls c WHERE c.owner_id = s.owner_id AND c.site_id = s.id "
            "     ORDER BY c.id DESC LIMIT 1) = 'unknown'")

def unknown_urls(conn, run_id: UUID) -> set[str]:
    """The run's sites whose last paid call ended unknown: only "ask again" queues them."""
    return {r["url"] for r in conn.execute(f"SELECT s.url {_UNKNOWN}", (run_id,))}


def queue_pass(conn, run_id: UUID, action: str, urls: list[str] | None, *, save: bool) -> dict:
    """runstate.prepare for "retry" or "refresh" on the stored run, as a job's own
    lock must see it. Returns what it queued; save=False only looks."""
    unknown = unknown_urls(conn, run_id)
    with Jobs._bound(conn, run_id) as (ws, before):
        chosen = [u for u in (ws.site_ids if urls is None else urls) if u not in unknown]
        queued = runstate.prepare(ws.run_id, action, chosen)
        # A refresh asks again for sites still waiting for one; a retry leaves those as they were.
        Jobs._put_back(before, set(chosen) if action == "refresh" else set())
        if save and any(queued.values()):
            ws.save(conn)
    return queued


_TOO_LONG = "Stopped at the 2-hour limit. Resume to carry on."
_GAVE_UP = "Stopped after three tries in a row that finished no website. Resume to try again."
_NO_KEY = "Claude didn't accept a saved key. Save a working key, then resume."
_BROKEN = "Something went wrong preparing this search, so it was stopped. Resume to try again."
_FATAL = {  # outcomes that another attempt would only repeat
    "no_credit": "Anthropic refused the requests, most likely because of a spend limit or no credit on your "
                 "account. Fix that, then resume.",
    "no_model": "Anthropic doesn't offer the model this app uses to your account. Nothing more was sent.",
    "cannot_start": "The program that does this step couldn't start. Resume to try again.",
}


class Refused(Exception):
    """A worker's call from an attempt that is over, replaced or not the one it says."""


class Launcher(Protocol):
    def launch(self, kind: str, attempt_id: str, token: str, key_slot: int | None) -> str:
        """Start a container ("crawl" or "analyze") and return a reference to it."""

    def cancel(self, reference: str) -> None: ...


class Watchdog(Protocol):
    def schedule(self, key: str, delay: float) -> None:
        """Have the service sweep() again in about `delay` seconds."""


@dataclass
class _Effects:
    """What to do outside the database once a transaction has committed."""
    launches: list[tuple] = field(default_factory=list)  # (owner, job, attempt, kind, token, key_slot)
    cancels: list[str] = field(default_factory=list)

    def add(self, other: _Effects) -> None:
        self.launches += other.launches
        self.cancels += other.cancels


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _unavailable(exc: Exception) -> bool:
    """The database's trouble, not the job's. (A statement that ran too long is the job's.)"""
    return isinstance(exc, psycopg.OperationalError) and not isinstance(exc, psycopg.errors.QueryCanceled)


# The same, for a collect job: it isn't resumed, the editions left are collected again.
_AGAIN = "Collect the editions that are left to "
_FOR_COLLECT = {
    _TOO_LONG: f"Stopped at the 2-hour limit. {_AGAIN}carry on.",
    _GAVE_UP: f"Stopped after three tries in a row that finished no edition. {_AGAIN}try again.",
    _BROKEN: f"Something went wrong preparing this collection, so it was stopped. {_AGAIN}try again.",
    _FATAL["cannot_start"]: f"The program that does this step couldn't start. {_AGAIN}try again.",
}


# And for a discover job, which starts again from the pages it has saved.
_FOR_DISCOVER = {
    _TOO_LONG: "Reading the site took too long, so it was stopped. Try again: the pages already read are kept.",
    _GAVE_UP: "Stopped after three tries in a row that read no new page. Try again.",
    _BROKEN: "Something went wrong preparing this, so it was stopped. Try again.",
    _FATAL["cannot_start"]: "The program that does this step couldn't start. Try again.",
}


def _says(job: dict, text: str | None) -> str | None:
    """A job's message in the words that fit its kind."""
    return {"collect": _FOR_COLLECT, "discover": _FOR_DISCOVER}.get(job["kind"], {}).get(text, text)


def _clean(error: str | None) -> str | None:
    return redact(str(error))[:_ERROR_LENGTH] if error else None


# Unfinished, or ended so lately that the page may not have seen it end.
_ACTIVE = "j.state NOT IN ('done', 'stopped', 'failed') OR j.ended_at > now() - interval '10 minutes'"
_STEPS = {"crawl": 1, "analyze": 2, "rescan": 3}


def job_views(conn, where: str, params: list, limit: int, *, latest: bool = True) -> list[dict]:
    """Jobs as the page shows them, newest first. `where` is on app.jobs as j.
    latest: of the jobs adding one award, only the newest."""
    found = (_search_views(conn, where, params, limit) + collecting.views(conn, where, params, limit)
             + adding.job_views(conn, where, params, limit, latest=latest))
    return sorted(found, key=lambda job: job["created_at"], reverse=True)[:limit]


def _search_views(conn, where: str, params: list, limit: int) -> list[dict]:
    rows = conn.execute(
        """SELECT j.id, j.run_id, j.kind, j.state, j.phase, j.error, j.stop_requested,
                  j.created_at, j.started_at, j.ended_at, a.done, a.total, a.state AS attempt,
                  CASE WHEN j.state = 'queued' THEN app.queue_position(j.id) END AS position,
                  r.total AS sites, r.total - r.left_over AS finished, r.again, u.file_name, u.name,
                  p.input, p.output,
                  (SELECT count(*) """ + _UNKNOWN.replace("%s", "j.run_id") + """) AS unknown
           FROM app.jobs j
           JOIN app.runs u ON u.owner_id = j.owner_id AND u.id = j.run_id
           LEFT JOIN app.attempts a ON a.owner_id = j.owner_id AND a.job_id = j.id AND a.state IN ('new', 'claimed')
           CROSS JOIN LATERAL (
               SELECT count(*) AS total,
                      count(*) FILTER (WHERE (rs.result_id IS NULL OR rs.refresh_requested_at IS NOT NULL)
                          AND (s.crawl_status = 'pending'
                               OR (s.crawl_status = 'crawled' AND s.analyze_status = 'pending'))) AS left_over,
                      -- analysing pages the rescan added
                      coalesce(bool_or(s.rescanned AND rs.site_id = ANY(a.todo)), false) AS again
               FROM app.run_sites rs JOIN app.sites s ON s.owner_id = rs.owner_id AND s.id = rs.site_id
               WHERE rs.owner_id = j.owner_id AND rs.run_id = j.run_id) r
           CROSS JOIN LATERAL (
               SELECT coalesce(sum(c.input_tokens), 0) AS input, coalesce(sum(c.output_tokens), 0) AS output
               FROM app.paid_calls c WHERE c.owner_id = j.owner_id AND c.run_id = j.run_id AND c.job_id = j.id) p
           WHERE j.kind = 'search' AND (""" + where + ") ORDER BY j.created_at DESC LIMIT %s",
        (*params, limit)).fetchall()
    return [{"id": str(r["id"]), "run_id": str(r["run_id"]), "kind": r["kind"], "state": r["state"],
             "phase": r["phase"], "position": r["position"], "stopping": r["stop_requested"],
             "sites": {"done": r["finished"], "total": r["sites"]},
             "progress": {"done": r["done"] or 0, "total": r["total"] or 0},
             "charge_unknown": r["unknown"], "error": r["error"], "created_at": iso(r["created_at"]),
             "started_at": iso(r["started_at"]), "ended_at": iso(r["ended_at"]),
             # Its container hasn't asked for work yet: a minute or two on Google, each phase.
             "starting": r["state"] == "running" and r["attempt"] == "new",
             "step": 4 if r["phase"] == "analyze" and r["again"] else _STEPS.get(r["phase"]),
             "cost": round((int(r["input"]) * LLM_PRICE_INPUT + int(r["output"]) * LLM_PRICE_OUTPUT) / 1_000_000, 6),
             "file_name": r["file_name"], "name": r["name"]} for r in rows]


class Jobs:
    def __init__(self, store: Store, launcher: Launcher, watchdog: Watchdog, *, lease: float = LEASE_SECONDS,
                 launch_grace: float = LAUNCH_GRACE_SECONDS, launch_retry: float = LAUNCH_RETRY_SECONDS,
                 limit: int = LIMIT_SECONDS, secret: str | None = None) -> None:
        """secret: signs attempt tokens; the same on every web instance."""
        self.store, self.launcher, self.watchdog = store, launcher, watchdog
        self._key = hmac.new((secret or secrets.token_urlsafe(48)).encode(), b"attempt-token", hashlib.sha256).digest()
        self.lease, self.launch_grace, self.launch_retry, self.limit = lease, launch_grace, launch_retry, limit

    # ── Tokens ────────────────────────────────────────────────────────────────

    def _sign(self, attempt_id: UUID, nonce: str) -> str:
        return hmac.new(self._key, f"{attempt_id}.{nonce}".encode(), hashlib.sha256).hexdigest()

    def _token(self, attempt_id: UUID) -> str:
        nonce = secrets.token_urlsafe(32)
        return f"{nonce}.{self._sign(attempt_id, nonce)}"

    def genuine(self, attempt_id: UUID, token: str) -> bool:
        """Whether this service made the token for this attempt: asked before the
        database is, so strangers can't wake it. Whether the attempt is still
        live is for the database."""
        nonce, _, signature = token.partition(".")
        return hmac.compare_digest(signature.encode(), self._sign(attempt_id, nonce).encode())

    # ── Transactions ──────────────────────────────────────────────────────────

    @contextmanager
    def _locked(self, user_id: UUID) -> Iterator[psycopg.Connection]:
        with self.store.as_user(user_id) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
            yield conn

    def _after(self, effects: _Effects) -> Exception | None:
        """Give free places to queued jobs, set the watchdog, start what was saved.
        The work is saved by now, so a watchdog that can't be set is only returned."""
        effects.add(self._pump())
        failed = self._arm()  # first: this instance may not live through the launches
        if self._act(effects):
            failed = self._arm()
        return failed

    def _pump(self) -> _Effects:
        total, skip = _Effects(), []
        while True:
            with self.store.as_service() as conn:
                found = conn.execute("SELECT * FROM app.queue_next(%s::uuid[])", (skip,)).fetchone()
            if found is None:
                return total
            owner, job_id = found["owner_id"], found["job_id"]
            effects = _Effects()
            try:
                with self._locked(owner) as conn:
                    took = conn.execute("SELECT app.queue_take(%s, %s::uuid[]) AS took", (job_id, skip)).fetchone()["took"]
                    if took:
                        conn.execute("UPDATE app.jobs SET state = 'running', started_at = coalesce(started_at, now()) "
                                     "WHERE id = %s", (job_id,))
                        self._advance(conn, self._job(conn, job_id), effects)
                if not took:
                    skip.append(job_id)
            except Exception as exc:  # one job that can't be prepared mustn't hold up the rest
                skip.append(job_id)
                total.add(self._failed(owner, job_id, "start", exc))
                continue
            total.add(effects)

    def _failed(self, owner: UUID, job_id: UUID, doing: str, exc: Exception) -> _Effects:
        """A job couldn't be prepared, and that was rolled back. Count it where the
        rollback can't reach, and after MAX_FAILURES end the job, without opening
        a workspace: that may be what fails."""
        logger.error("could not %s a job: %s", doing, type(exc).__name__)
        effects = _Effects()
        if _unavailable(exc):
            return effects
        try:
            with self._locked(owner) as conn:
                counted = conn.execute("SELECT app.queue_error(%s, %s) AS errors",
                                       (job_id, self.launch_retry)).fetchone()["errors"]
            if counted is not None and counted >= MAX_FAILURES:
                with self._locked(owner) as conn:
                    job = self._job(conn, job_id)
                    if job["state"] not in _ENDED:
                        state = "stopped" if job["stop_requested"] else "failed"
                        self._end(conn, job, state, _BROKEN, effects, settle=False)
        except Exception as again:  # still counted, or tried again later
            logger.error("could not give up on a job: %s", type(again).__name__)
            return _Effects()
        return effects

    def _act(self, effects: _Effects) -> bool:
        """True if a lease became shorter, so the watchdog should be set again."""
        sooner = False
        for reference in effects.cancels:
            self._cancel(reference)
        for owner, job_id, attempt_id, kind, token, key_slot in effects.launches:
            try:
                reference = self.launcher.launch(kind, str(attempt_id), token, key_slot)
            except Exception as exc:  # it may have started all the same: the lease decides
                logger.error("launch failed: %s", type(exc).__name__)
                reference = None
            with self._locked(owner) as conn:
                attempt = conn.execute("SELECT state FROM app.attempts WHERE id = %s FOR UPDATE", (attempt_id,)).fetchone()
                live = attempt is not None and attempt["state"] in _LIVE
                if reference is not None:
                    conn.execute("UPDATE app.attempts SET launched_at = now(), launch_ref = %s WHERE id = %s",
                                 (reference, attempt_id))
                elif live and attempt["state"] == "new":
                    due = conn.execute("UPDATE app.attempts SET lease_until = clock_timestamp() + make_interval(secs => %s) "
                                       "WHERE id = %s RETURNING lease_until", (self.launch_retry, attempt_id)).fetchone()
                    conn.execute("SELECT app.queue_working(%s, %s, %s)", (job_id, attempt_id, due["lease_until"]))
                    sooner = True
            if reference is not None and not live:  # stopped while it was starting
                self._cancel(reference)
        return sooner

    def _cancel(self, reference: str) -> None:
        try:
            self.launcher.cancel(reference)
        except Exception as exc:  # it can write nothing any more; it only costs its time
            logger.error("cancel failed: %s", type(exc).__name__)

    def _arm(self) -> Exception | None:
        """The watchdog runs only while there is something to watch. Tried twice;
        a failure is returned, not raised."""
        for attempt in range(2):
            try:
                with self.store.as_service() as conn:
                    pending = conn.execute("SELECT * FROM app.queue_pending()").fetchone()
                if pending["jobs"]:
                    seconds = self.launch_retry if pending["seconds"] is None else pending["seconds"]
                    self.watchdog.schedule("sweep", max(seconds, 0) + 5)
                return None
            except Exception as exc:
                logger.error("could not set the watchdog: %s", type(exc).__name__)
                failed = exc
        return failed

    # ── What a person asks ────────────────────────────────────────────────────

    def start(self, user_id: UUID, run_id: UUID, idempotency_key: str) -> dict:
        """Queue the run, and start it if a place is free. The same key again gives
        the first job."""
        return self._start(user_id, run_id, idempotency_key, resume=False)

    def resume(self, user_id: UUID, run_id: UUID, idempotency_key: str | None = None) -> dict:
        """A new job for a run whose last one stopped or failed."""
        return self._start(user_id, run_id, idempotency_key or secrets.token_urlsafe(16), resume=True)

    def _start(self, user_id: UUID, run_id: UUID, key: str, *, resume: bool, before=None) -> dict:
        with self._locked(user_id) as conn:
            first = conn.execute("SELECT id FROM app.jobs WHERE idempotency_key = %s", (key,)).fetchone()
            if first is None:
                if conn.execute("SELECT 1 FROM app.runs WHERE id = %s", (run_id,)).fetchone() is None:
                    raise NotFound("no such run")
                saved = conn.execute("SELECT state FROM app.key_refs").fetchone()
                if saved is None:
                    raise Conflict("Save your Claude key first.")
                if saved["state"] != "active":
                    raise Conflict("Anthropic refused your saved Claude key. Save a working one first.")
                last = conn.execute("SELECT state FROM app.jobs WHERE run_id = %s ORDER BY created_at DESC LIMIT 1",
                                    (run_id,)).fetchone()
                if last is not None and last["state"] not in _ENDED:
                    raise Conflict("This search is already going.")
                if resume and (last is None or last["state"] == "done"):
                    raise Conflict("Only a stopped or failed search can be resumed.")
                if before is not None:
                    before(conn, run_id)
                first = conn.execute("INSERT INTO app.jobs (owner_id, run_id, idempotency_key) "
                                     "VALUES (app.current_user_id(), %s, %s) RETURNING id", (run_id, key)).fetchone()
                conn.execute("SELECT app.queue_add(%s)", (first["id"],))
                conn.execute("UPDATE app.runs SET state = 'running', started_at = coalesce(started_at, now()), "
                             "ended_at = NULL, error = NULL WHERE id = %s", (run_id,))
        self._after(_Effects())
        return self.status(user_id, first["id"])

    def retry_unknown(self, user_id: UUID, run_id: UUID, idempotency_key: str) -> dict:
        """The person agrees to pay again for the sites whose answer was lost, and
        only those are queued, in a new job of the run."""
        return self._start(user_id, run_id, idempotency_key, resume=False, before=self._queue_unknown)

    @staticmethod
    def _queue_unknown(conn, run_id: UUID) -> None:
        rows = conn.execute(f"""SELECT rs.site_id, rs.result_id IS NOT NULL AS pinned {_UNKNOWN}""",
                            (run_id,)).fetchall()
        if not rows:
            raise Conflict("There is nothing in this search to ask Claude about again.")
        ids = [r["site_id"] for r in rows if not r["pinned"]]
        conn.execute("UPDATE app.sites SET analyze_status = 'pending', analyze_error = NULL WHERE id = ANY(%s)", (ids,))
        # A site that was being refreshed keeps its old result, so it is refreshed again.
        again = [r["site_id"] for r in rows if r["pinned"]]
        conn.execute("UPDATE app.run_sites SET refresh_requested_at = now(), refresh_error = NULL "
                     "WHERE run_id = %s AND site_id = ANY(%s)", (run_id, again))
        conn.execute("UPDATE app.sites SET crawl_status = 'pending', analyze_status = 'pending', analyze_error = NULL "
                     "WHERE id = ANY(%s)", (again,))

    def retry(self, user_id: UUID, run_id: UUID, urls: list[str] | None, idempotency_key: str) -> dict:
        """A new job for the sites that failed (all of them, or those in urls)."""
        return self._pass(user_id, run_id, "retry", urls, idempotency_key)

    def refresh(self, user_id: UUID, run_id: UUID, urls: list[str] | None, idempotency_key: str) -> dict:
        """A new job that checks the sites again (all of them, or those in urls)."""
        return self._pass(user_id, run_id, "refresh", urls, idempotency_key)

    def _pass(self, user_id: UUID, run_id: UUID, action: str, urls, idempotency_key: str) -> dict:
        def before(conn, run_id):
            from . import reviews  # it imports this module
            reviews.check_starts(conn)
            if not any(queue_pass(conn, run_id, action, urls, save=True).values()):
                raise Conflict(f"There is nothing in this search to {action}.")
        # The prefix is how check_starts counts these.
        return self._start(user_id, run_id, f"{action}:{idempotency_key}", resume=False, before=before)

    def stop(self, user_id: UUID, job_id: UUID) -> dict:
        """At once, unless a worker is on it: then it is asked, and has its lease to finish."""
        effects = _Effects()
        with self._locked(user_id) as conn:
            job = self._job(conn, job_id)
            if job["state"] not in _ENDED:
                attempt = self._live(conn, job_id)
                if attempt is None or attempt["state"] == "new":
                    self._end(conn, job, "stopped", None, effects, forgive=True)
                else:
                    conn.execute("UPDATE app.jobs SET state = 'stopping', stop_requested = true WHERE id = %s", (job_id,))
        self._after(effects)
        return self.status(user_id, job_id)

    def status(self, user_id: UUID, job_id: UUID) -> dict:
        with self.store.as_user(user_id) as conn:
            found = job_views(conn, "j.id = %s", [job_id], 1, latest=False)
        if not found:
            raise NotFound("no such job")
        return found[0]

    def list(self, user_id: UUID, limit: int = 50, *, active: bool = False) -> list[dict]:
        """Newest first; active: only the unfinished and the just ended. Does the
        watchdog's work first if it has been missed."""
        try:
            if self._missed(user_id):
                self.sweep()
        except Exception as exc:  # the list is still worth showing
            logger.error("could not sweep while listing: %s", type(exc).__name__)
        with self.store.as_user(user_id) as conn:
            return job_views(conn, _ACTIVE if active else "true", [], limit)

    def _missed(self, user_id: UUID) -> bool:
        """An attempt of theirs long past its lease, or a job ready with a place free."""
        with self.store.as_service() as conn:
            overdue = conn.execute("SELECT owner_id FROM app.queue_due(%s)", (OVERDUE_SECONDS,)).fetchall()
            if any(row["owner_id"] == user_id for row in overdue):
                return True
            return conn.execute("SELECT 1 FROM app.queue_next('{}'::uuid[])").fetchone() is not None

    # ── What a worker asks (its routes come in 2.2) ───────────────────────────

    def _owner_of(self, attempt_id: UUID) -> tuple[UUID, UUID]:
        with self.store.as_service() as conn:
            found = conn.execute("SELECT * FROM app.queue_attempt(%s)", (attempt_id,)).fetchone()
        if found is None:
            raise Refused("no live attempt")
        return found["owner_id"], found["job_id"]

    def _checked(self, conn, attempt_id: UUID, token: str, generation: int | None, *, lock: bool = True) -> dict:
        """The attempt, locked, if the caller is its current worker."""
        attempt = conn.execute("SELECT a.*, a.lease_until <= clock_timestamp() AS expired FROM app.attempts a "
                               "WHERE id = %s" + (" FOR UPDATE" if lock else ""), (attempt_id,)).fetchone()
        if attempt is None or not hmac.compare_digest(attempt["token_hash"], _hash(token)):
            raise Refused("unknown attempt or token")
        if attempt["state"] not in _LIVE or attempt["expired"]:
            raise Refused("the attempt is over")
        if generation is not None and (attempt["state"] != "claimed" or attempt["generation"] != generation):
            raise Refused("another worker has this attempt")
        return attempt

    def claim(self, attempt_id: UUID, token: str) -> dict:
        """The worker says it has started. Each claim raises the generation, which
        locks out whoever claimed before."""
        owner, job_id = self._owner_of(attempt_id)
        with self._locked(owner) as conn:
            attempt = self._checked(conn, attempt_id, token, None)
            job = self._job(conn, job_id)
            if job["stop_requested"]:
                raise Refused("the job is stopping")
            generation = conn.execute("UPDATE app.jobs SET generation = generation + 1 WHERE id = %s "
                                      "RETURNING generation", (job_id,)).fetchone()["generation"]
            conn.execute("SELECT app.lose_calls(%s)", (attempt_id,))  # of whoever claimed before
            if attempt["phase"] == "collect":
                collecting.release_running(conn, job_id)
            key = conn.execute("SELECT version FROM app.key_refs").fetchone() if attempt["phase"] == "analyze" else None
            due = conn.execute(
                "UPDATE app.attempts SET state = 'claimed', generation = %s, claimed_at = clock_timestamp(), "
                "lease_until = clock_timestamp() + make_interval(secs => %s) WHERE id = %s RETURNING lease_until",
                (generation, self.lease, attempt_id)).fetchone()["lease_until"]
            conn.execute("SELECT app.queue_working(%s, %s, %s)", (job_id, attempt_id, due))
        return {"generation": generation, "phase": attempt["phase"], "sites": len(attempt["todo"]),
                "seconds_left": max(self.limit - job["seconds_worked"], 0),
                "key_version": key["version"] if key else None}

    @contextmanager
    def reading(self, attempt_id: UUID, token: str, generation: int) -> Iterator[psycopg.Connection]:
        """As as_attempt, for reading only: it takes no lock."""
        owner, _ = self._owner_of(attempt_id)
        with self.store.as_user(owner) as conn:
            self._checked(conn, attempt_id, token, generation, lock=False)
            yield conn

    @contextmanager
    def as_attempt(self, attempt_id: UUID, token: str, generation: int) -> Iterator[psycopg.Connection]:
        """A connection for the attempt's owner, for its writes: the check that it
        may still write and the writes are one transaction. Refused otherwise.
        Use workspace_for and save on it."""
        owner, _ = self._owner_of(attempt_id)
        with self._locked(owner) as conn:
            attempt = self._checked(conn, attempt_id, token, generation)
            if attempt["phase"] == "crawl":  # see migrations/0003: note_crawl_start
                conn.execute("SELECT set_config('app.crawl_started', %s, true)", (attempt["claimed_at"].isoformat(),))
            yield conn

    def workspace_for(self, conn, attempt_id: UUID, *, markdown: bool = True) -> Workspace:
        """The attempt's sites, and only those, as a workspace. conn from as_attempt."""
        attempt = conn.execute("SELECT j.run_id, a.todo FROM app.attempts a JOIN app.jobs j ON j.owner_id = a.owner_id "
                               "AND j.id = a.job_id WHERE a.id = %s", (attempt_id,)).fetchone()
        return workspace.open_run(conn, attempt["run_id"], markdown=markdown, only=attempt["todo"])

    def must_stop(self, conn, attempt_id: UUID) -> bool:
        """Whether the attempt's job is to stop: asked for, or out of time."""
        row = conn.execute(
            "SELECT j.stop_requested OR j.seconds_worked + extract(epoch FROM clock_timestamp() - "
            "coalesce(a.launched_at, a.claimed_at)) >= %s AS stop FROM app.attempts a JOIN app.jobs j "
            "ON j.owner_id = a.owner_id AND j.id = a.job_id WHERE a.id = %s", (self.limit, attempt_id)).fetchone()
        return row["stop"]

    def release(self, conn, job_id: UUID, sites: list[int]) -> bool:
        """Let go of those of `sites` that need nothing more. True if that made
        another job ready: call wake() after the transaction."""
        released = conn.execute(
            f"DELETE FROM app.site_claims c USING app.sites s WHERE c.job_id = %s AND c.site_id = ANY(%s::bigint[]) "
            f"AND s.owner_id = c.owner_id AND s.id = c.site_id AND NOT ({_STILL_NEEDS})", (job_id, sites)).rowcount
        if not released:
            return False
        conn.execute("SELECT app.queue_wake()")
        return conn.execute("UPDATE app.jobs SET state = 'queued' WHERE state = 'waiting'").rowcount > 0

    def wake(self) -> None:
        """Start what can start now."""
        self._after(_Effects())

    def count_tokens(self, conn, run_id: UUID) -> None:
        """A run's tokens and cost are what its paid calls say, dead attempts' too.
        Set from the sum, never added to, so nothing is counted twice."""
        conn.execute(
            "UPDATE app.runs r SET input_tokens = t.i, output_tokens = t.o, "
            "cost = round((t.i * %s::numeric + t.o * %s::numeric) / 1000000, 6) FROM "
            "(SELECT coalesce(sum(input_tokens), 0) AS i, coalesce(sum(output_tokens), 0) AS o "
            "FROM app.paid_calls WHERE run_id = %s) t WHERE r.id = %s",
            (str(LLM_PRICE_INPUT), str(LLM_PRICE_OUTPUT), run_id, run_id))

    def save(self, conn, ws: Workspace, attempt_id: UUID) -> None:
        """ws.save, then let go of the sites that need nothing more. conn from as_attempt."""
        ws.save(conn)
        attempt = conn.execute("SELECT job_id, phase, todo FROM app.attempts WHERE id = %s", (attempt_id,)).fetchone()
        with db.using(ws.path):
            needed = self._urls(ws, _NEEDS)
            in_phase = self._urls(ws, f"({phases._WHERE[attempt['phase']]})")
        ids = ws.site_ids
        finished = set(attempt["todo"]) - {ids[u] for u in in_phase}
        conn.execute("UPDATE app.attempts SET finished_sites = %s WHERE id = %s", (len(finished), attempt_id))
        released = conn.execute("DELETE FROM app.site_claims WHERE job_id = %s AND site_id = ANY(%s::bigint[])",
                                (attempt["job_id"], list(set(attempt["todo"]) - {ids[u] for u in needed}))).rowcount
        if released:
            conn.execute("SELECT app.queue_wake()")
            conn.execute("UPDATE app.jobs SET state = 'queued' WHERE state = 'waiting'")

    def heartbeat(self, attempt_id: UUID, token: str, generation: int, *,
                  done: int | None = None, total: int | None = None) -> dict:
        """Extends the lease, unless the job is to stop: then {"stop": True}, and
        the worker has what is left of the lease to save and finish."""
        with self.as_attempt(attempt_id, token, generation) as conn:
            job = conn.execute(
                "SELECT j.id, j.kind, j.stop_requested, j.seconds_worked + extract(epoch FROM clock_timestamp() - "
                "coalesce(a.launched_at, a.claimed_at)) AS worked FROM app.attempts a JOIN app.jobs j "
                "ON j.owner_id = a.owner_id AND j.id = a.job_id WHERE a.id = %s", (attempt_id,)).fetchone()
            conn.execute("UPDATE app.attempts SET done = coalesce(%s, done), total = coalesce(%s, total) WHERE id = %s",
                         (done, total, attempt_id))
            stop = job["stop_requested"]
            if not stop and job["worked"] >= self.limit:
                stop = True
                conn.execute("UPDATE app.jobs SET state = 'stopping', stop_requested = true, error = %s WHERE id = %s",
                             (_says(job, _TOO_LONG), job["id"]))
            if not stop:
                due = conn.execute("UPDATE app.attempts SET lease_until = clock_timestamp() + make_interval(secs => %s) "
                                   "WHERE id = %s RETURNING lease_until", (self.lease, attempt_id)).fetchone()
                conn.execute("SELECT app.queue_working(%s, %s, %s)", (job["id"], attempt_id, due["lease_until"]))
        return {"stop": stop}

    def finish(self, attempt_id: UUID, token: str, generation: int, outcome: str, error: str | None = None) -> None:
        """The worker is over; what it saved stays. Then the job goes on or ends."""
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}")
        owner, job_id = self._owner_of(attempt_id)
        effects = _Effects()
        with self._locked(owner) as conn:
            attempt = self._checked(conn, attempt_id, token, generation)
            if outcome not in (OUTCOMES if attempt["phase"] == "analyze" else _CRAWL_OUTCOMES):
                raise ValueError(f"a {attempt['phase']} attempt can't end with {outcome!r}")
            job = self._close(conn, attempt, "done", error)
            # A worker told to stop says "stopped" whatever the reason: it is found here.
            key = conn.execute("SELECT state FROM app.key_refs").fetchone()
            if job["stop_requested"]:  # the person, or a heartbeat that saw the limit
                self._end(conn, job, "stopped", job["error"], effects)
            elif outcome == "out_of_time" or (outcome == "stopped" and job["seconds_worked"] >= self.limit):
                self._end(conn, job, "stopped", _TOO_LONG, effects)
            elif outcome == "stopped" and attempt["phase"] == "analyze" and (key is None or key["state"] != "active"):
                self._end(conn, job, "failed", _NO_KEY, effects)
            elif outcome == "key_rejected":
                conn.execute("UPDATE app.key_refs SET state = 'rejected'")
                self._end(conn, job, "failed", _NO_KEY, effects)
            elif outcome in _FATAL:
                self._end(conn, job, "failed", _FATAL[outcome], effects)
            elif self._gave_up(conn, job):
                self._end(conn, job, "failed", _GAVE_UP, effects)
            else:
                self._advance(conn, job, effects)
        self._after(effects)

    # ── The watchdog ──────────────────────────────────────────────────────────

    def sweep(self) -> None:
        """Replace or end attempts whose lease ran out, and start what can start.
        Harmless twice, late or with nothing to do. Raises if the next one couldn't
        be set, after everything else is done, so that it is called again."""
        with self.store.as_service() as conn:
            due = conn.execute("SELECT * FROM app.queue_due(0)").fetchall()
        effects = _Effects()
        for row in due:
            one = _Effects()
            try:
                with self._locked(row["owner_id"]) as conn:
                    if not conn.execute("SELECT 1 FROM app.queue_due(0) WHERE job_id = %s",
                                        (row["job_id"],)).fetchone():
                        continue  # another sweep has seen to it
                    attempt = conn.execute(
                        "SELECT * FROM app.attempts WHERE job_id = %s AND state IN ('new', 'claimed') "
                        "AND lease_until <= clock_timestamp() FOR UPDATE", (row["job_id"],)).fetchone()
                    if attempt is None:
                        continue
                    if attempt["launch_ref"]:
                        one.cancels.append(attempt["launch_ref"])
                    job = self._close(conn, attempt, "dead", "stopped answering" if attempt["claimed_at"]
                                      else "did not start")
                    if job["stop_requested"]:
                        self._end(conn, job, "stopped", job["error"], one)
                    elif self._gave_up(conn, job):
                        self._end(conn, job, "failed", _GAVE_UP, one)
                    else:
                        self._advance(conn, job, one)
            except Exception as exc:
                effects.add(self._failed(row["owner_id"], row["job_id"], "sweep", exc))
                continue
            effects.add(one)
        failed = self._after(effects)
        if failed is not None:
            raise failed

    def advance(self, user_id: UUID, job_id: UUID) -> None:
        """Move on a job that holds a place and has no live attempt."""
        effects = _Effects()
        with self._locked(user_id) as conn:
            job = self._job(conn, job_id)
            if job["state"] in ("running", "stopping") and self._live(conn, job_id) is None:
                self._advance(conn, job, effects)
        self._after(effects)

    # ── Inside a locked transaction ───────────────────────────────────────────

    def _job(self, conn, job_id: UUID) -> dict:
        job = conn.execute("SELECT * FROM app.jobs WHERE id = %s FOR UPDATE", (job_id,)).fetchone()
        if job is None:
            raise NotFound("no such job")
        return job

    def _live(self, conn, job_id: UUID) -> dict | None:
        return conn.execute("SELECT * FROM app.attempts WHERE job_id = %s AND state IN ('new', 'claimed') FOR UPDATE",
                            (job_id,)).fetchone()

    def _close(self, conn, attempt: dict, state: str, error: str | None) -> dict:
        """End an attempt and count its time and whether it got anywhere. Returns the job."""
        conn.execute("SELECT app.lose_calls(%s)", (attempt["id"],))
        conn.execute("UPDATE app.attempts SET state = %s, finished_at = clock_timestamp(), error = %s WHERE id = %s",
                     (state, _clean(error), attempt["id"]))
        job = conn.execute(
            "UPDATE app.jobs j SET seconds_worked = seconds_worked + coalesce(ceil(extract(epoch FROM "
            "a.finished_at - coalesce(a.launched_at, a.claimed_at)))::integer, 0), "
            "failures = CASE WHEN a.finished_sites > 0 THEN 0 ELSE failures + 1 END "
            "FROM app.attempts a WHERE a.id = %s AND j.id = a.job_id RETURNING j.id", (attempt["id"],)).fetchone()
        return self._job(conn, job["id"])

    def _gave_up(self, conn, job: dict) -> bool:
        """Whether attempts have stopped getting anywhere. A collect job first
        drops an edition that keeps stopping them, and goes on with the others."""
        if job["kind"] == "collect" and collecting.drop_worn(conn, job["id"]):
            conn.execute("UPDATE app.jobs SET failures = 0 WHERE id = %s", (job["id"],))
            return False
        return job["failures"] >= MAX_FAILURES

    @staticmethod
    def _urls(ws: Workspace, condition: str) -> list[str]:
        """The workspace's sites that meet a condition on `authors`."""
        params = (ws.run_id,) * condition.count("?")
        with db.get_conn() as local:
            where, scoped = db.scope(ws.run_id)
            return [r["url"] for r in local.execute(
                f"SELECT url FROM authors WHERE {condition}{where} ORDER BY rowid", (*params, *scoped))]

    @staticmethod
    @contextmanager
    def _bound(conn, run_id: UUID) -> Iterator[tuple[Workspace, dict[str, str]]]:
        """The run, without page text, with what other jobs finished adopted
        (bind_results). Yields the workspace and {url: crawl_status} to put back
        on sites this job turns out not to hold.

        A refresh only takes a crawl that began after it was asked for: older
        results are hidden from bind_results, and a site not crawled since is
        waiting to be, whatever another job's older crawl left in its row."""
        stale = conn.execute(
            "SELECT s.url FROM app.run_sites rs JOIN app.sites s ON s.owner_id = rs.owner_id AND s.id = rs.site_id "
            "WHERE rs.run_id = %s AND rs.refresh_requested_at IS NOT NULL "
            "AND (s.crawl_started_at IS NULL OR s.crawl_started_at <= rs.refresh_requested_at)", (run_id,)).fetchall()
        old = conn.execute(
            "SELECT r.id FROM app.run_sites rs JOIN app.site_results r ON r.owner_id = rs.owner_id "
            "AND r.site_id = rs.site_id AND r.id > coalesce(rs.result_id, 0) "
            "WHERE rs.run_id = %s AND rs.refresh_requested_at IS NOT NULL "
            "AND (r.crawl_started_at IS NULL OR r.crawl_started_at <= rs.refresh_requested_at)", (run_id,)).fetchall()
        with workspace.open_run(conn, run_id, markdown=False) as ws:
            before = {}
            with db.get_conn() as local:
                local.executemany("DELETE FROM site_results WHERE id = ?", [(r["id"],) for r in old])
                for r in stale:
                    before[r["url"]] = local.execute("SELECT crawl_status FROM authors WHERE url = ?",
                                                     (r["url"],)).fetchone()[0]
                    local.execute("UPDATE authors SET crawl_status = 'pending' WHERE url = ?", (r["url"],))
            runstate.bind_results(ws.run_id, final=False)
            yield ws, before

    @staticmethod
    def _put_back(before: dict[str, str], held: set[str]) -> None:
        with db.get_conn() as local:
            local.executemany("UPDATE authors SET crawl_status = ? WHERE url = ?",
                              [(status, url) for url, status in before.items() if url not in held])

    def _advance(self, conn, job: dict, effects: _Effects) -> None:
        """For a job that holds a place and has no live attempt: make the next
        attempt, or wait, or finish."""
        if job["stop_requested"]:
            return self._end(conn, job, "stopped", job["error"], effects)
        if job["seconds_worked"] >= self.limit:
            return self._end(conn, job, "stopped", _TOO_LONG, effects)
        if job["kind"] == "collect":
            todo = collecting.next_todo(conn, job["id"])
            if not todo:
                return self._end(conn, job, "done", None, effects)
            return self._attempt(conn, job, "collect", todo, None, effects)
        if job["kind"] == "discover":
            if not adding.wants_attempt(conn, job):
                return self._end(conn, job, "done", None, effects)
            return self._attempt(conn, job, "discover", [], None, effects)
        self._search_step(conn, job, effects)

    def _search_step(self, conn, job: dict, effects: _Effects) -> None:
        """A search's next attempt: claim what it still needs, for one phase."""
        # Waiting for its analysis, but the clean-up has dropped its text: read it again.
        conn.execute("UPDATE app.sites s SET crawl_status = 'pending' FROM app.run_sites rs "
                     "WHERE rs.owner_id = s.owner_id AND rs.site_id = s.id AND rs.run_id = %s "
                     "AND s.crawl_status = 'crawled' AND s.analyze_status = 'pending' AND s.markdown IS NULL",
                     (job["run_id"],))
        with self._bound(conn, job["run_id"]) as (ws, before):
            ids = ws.site_ids
            needed = self._urls(ws, _NEEDS)
            had = {r["site_id"] for r in conn.execute(
                "DELETE FROM app.site_claims WHERE job_id = %s RETURNING site_id", (job["id"],))}
            held = {r["site_id"] for r in conn.execute(
                "INSERT INTO app.site_claims (owner_id, site_id, job_id) "
                "SELECT app.current_user_id(), site_id, %s FROM unnest(%s::bigint[]) AS site_id "
                "ON CONFLICT DO NOTHING RETURNING site_id", (job["id"], [ids[u] for u in needed]))}
            mine = {u for u in needed if ids[u] in held}
            phase, todo = None, []
            for name, condition in phases._WHERE.items():
                todo = [ids[u] for u in self._urls(ws, f"({condition})") if u in mine]
                if todo:
                    phase = name
                    break
            if not needed:
                runstate.bind_results(ws.run_id, final=True)
            self._put_back(before, mine)
            ws.save(conn)
        if had - held:
            conn.execute("SELECT app.queue_wake()")
            conn.execute("UPDATE app.jobs SET state = 'queued' WHERE state = 'waiting'")
        if not needed:
            return self._end(conn, job, "done", None, effects, settle=False)
        if phase is None:  # everything left is the other job's
            conn.execute("UPDATE app.jobs SET state = 'waiting', phase = NULL WHERE id = %s", (job["id"],))
            conn.execute("SELECT app.queue_wait(%s)", (job["id"],))
            return
        key_slot = None
        if phase == "analyze":
            saved = conn.execute("SELECT state FROM app.key_refs").fetchone()
            if saved is None or saved["state"] != "active":
                return self._end(conn, job, "failed", _NO_KEY, effects)
            key_slot = conn.execute("SELECT key_slot FROM app.users WHERE id = app.current_user_id()").fetchone()["key_slot"]
        self._attempt(conn, job, phase, todo, key_slot, effects)

    def _attempt(self, conn, job: dict, phase: str, todo: list[int], key_slot: int | None,
                 effects: _Effects) -> None:
        """One container's work, saved; it is started once the transaction is."""
        attempt_id = uuid4()
        token = self._token(attempt_id)
        generation = conn.execute(
            "UPDATE app.jobs SET state = 'running', generation = generation + 1, "
            "failures = CASE WHEN phase IS DISTINCT FROM %s THEN 0 ELSE failures END, phase = %s "
            "WHERE id = %s RETURNING generation", (phase, phase, job["id"])).fetchone()["generation"]
        attempt = conn.execute(
            "INSERT INTO app.attempts (owner_id, id, job_id, phase, generation, token_hash, lease_until, todo, total) "
            "VALUES (app.current_user_id(), %s, %s, %s, %s, %s, clock_timestamp() + make_interval(secs => %s), %s, %s) "
            "RETURNING id, owner_id, lease_until",
            (attempt_id, job["id"], phase, generation, _hash(token), self.launch_grace, todo, len(todo))).fetchone()
        conn.execute("SELECT app.queue_working(%s, %s, %s)", (job["id"], attempt["id"], attempt["lease_until"]))
        effects.launches.append((attempt["owner_id"], job["id"], attempt["id"],
                                 "analyze" if phase == "analyze" else "crawl", token, key_slot))

    def _end(self, conn, job: dict, state: str, error: str | None, effects: _Effects, *, settle: bool = True,
             forgive: bool = False) -> None:
        """Done, stopped or failed: the place, the claims and the run's state.
        forgive: a run that can't be settled ends without it, as with settle=False.
        Only for a person's Stop; elsewhere such a failure is counted (_failed)."""
        attempt = self._live(conn, job["id"])
        if attempt is not None:
            if attempt["launch_ref"]:
                effects.cancels.append(attempt["launch_ref"])
            self._close(conn, attempt, "dead", None)
        error = _says(job, error)
        if job["kind"] == "collect":
            collecting.end(conn, job["id"])
        elif job["kind"] == "discover":
            adding.end(conn, job, state, _clean(error))
        elif settle:  # keep what is finished, and leave unpinned what another pass should try
            try:
                with conn.transaction():  # a savepoint: a failed statement would spoil the rest
                    with self._bound(conn, job["run_id"]) as (ws, before):
                        self._put_back(before, set())
                        ws.save(conn)
            except Exception as exc:
                if not forgive or _unavailable(exc):
                    raise
                logger.error("could not settle a stopped job: %s", type(exc).__name__)
        conn.execute("DELETE FROM app.site_claims WHERE job_id = %s", (job["id"],))
        conn.execute("UPDATE app.jobs SET state = %s, phase = NULL, ended_at = now(), error = %s, "
                     "stop_requested = false WHERE id = %s", (state, _clean(error), job["id"]))
        conn.execute("UPDATE app.runs SET state = %s, ended_at = now(), error = %s WHERE id = %s",
                     ("finished" if state == "done" else state, _clean(error), job["run_id"]))
        conn.execute("SELECT app.queue_remove(%s)", (job["id"],))
        conn.execute("SELECT app.queue_wake()")
        conn.execute("UPDATE app.jobs SET state = 'queued' WHERE state = 'waiting'")
