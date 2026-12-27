"""Adding an award: a person's discoveries, their questions and corrections, and
saving what was found to the shared library.

A discover job is one container's run of the desktop's discovery
(web/discover_worker.py). It ends with a question for the person or with a
result; an answer or a correction starts a new job, which reads the pages
already saved again instead of the site. The rules for answers, labels and
changes are discovering's own. Nothing here is shared until the person saves.

web/jobs.py imports this module, so it doesn't import jobs: what needs the job
system is given it. No crawler dependency is imported, and Claude is not used.
"""

from __future__ import annotations

import json
from datetime import timedelta
from uuid import UUID

from psycopg.types.json import Jsonb

from .. import awards, discovering
from ..utils import page_key, site
from . import asking, library
from .common import Conflict, NotFound, Unprocessable, iso

MAX_UNFINISHED = 5
STARTS_PER_HOUR = 20          # discover jobs, whatever started them
KEPT_DAYS = 14                # a discovery nobody touches is deleted after this
MAX_ANSWERS = 8               # discovery asks 4 at most; more would be a loop
_UNFINISHED = ("working", "question", "result")
_ENDED = ("done", "stopped", "failed")
REFUSED = ("The award's site refused our server. It doesn't let our server in: add this award with the "
           "desktop app.")
UNCLEAR = "Couldn't work out this site: it kept asking the same question."


class Stale(Conflict):
    """What was answered, corrected or saved is no longer what the discovery holds."""

    def __init__(self, discovery_id: UUID, message: str = "This has changed since you looked at it.") -> None:
        super().__init__(message)
        self.discovery_id = discovery_id


def _json(value):
    return None if value is None else Jsonb(value)


def _update(conn, discovery_id: UUID, **fields) -> None:
    """Set fields of a discovery and note that it was touched."""
    names = "".join(f"{name} = %s, " for name in fields)
    values = [_json(v) if isinstance(v, (dict, list)) else v for v in fields.values()]
    conn.execute(f"UPDATE app.discoveries SET {names}updated_at = clock_timestamp() WHERE id = %s",
                 (*values, discovery_id))


def _row(conn, discovery_id: UUID) -> dict:
    row = conn.execute("SELECT * FROM app.discoveries WHERE id = %s FOR UPDATE", (discovery_id,)).fetchone()
    if row is None:
        raise NotFound("no such discovery")
    return row


# ── Jobs ──────────────────────────────────────────────────────────────────────

def _finish_job(conn, jobs, discovery_id: UUID, state: str, effects) -> None:
    """End the discovery's unfinished job, if it has one. "done": its container
    has reported and is only on its way out."""
    found = conn.execute("SELECT id FROM app.jobs WHERE discovery_id = %s AND state NOT IN "
                         "('done', 'stopped', 'failed')", (discovery_id,)).fetchone()
    if found is None:
        return
    job = jobs._job(conn, found["id"])
    if state == "done":
        attempt = jobs._live(conn, job["id"])
        if attempt is not None:
            jobs._close(conn, attempt, "done", None)
    jobs._end(conn, job, state, None, effects)


def _start_job(conn, jobs, discovery_id: UUID, key: str, effects) -> None:
    conn.execute("DELETE FROM app.discovery_starts WHERE started_at < now() - %s", (timedelta(hours=1),))
    if conn.execute("SELECT count(*) AS n FROM app.discovery_starts").fetchone()["n"] >= STARTS_PER_HOUR:
        raise Conflict(f"You have read many award sites. At most {STARTS_PER_HOUR} steps an hour: try again later.")
    conn.execute("INSERT INTO app.discovery_starts (owner_id) VALUES (app.current_user_id())")
    _finish_job(conn, jobs, discovery_id, "done", effects)
    job_id = conn.execute("INSERT INTO app.jobs (owner_id, kind, discovery_id, idempotency_key) "
                          "VALUES (app.current_user_id(), 'discover', %s, %s) RETURNING id",
                          (discovery_id, key)).fetchone()["id"]
    conn.execute("SELECT app.queue_add(%s)", (job_id,))


def _again_with_same_key(conn, key: str, discovery_id: UUID | None) -> UUID | None:
    """The discovery a job with this key was started for: a reply that was lost."""
    first = conn.execute("SELECT discovery_id FROM app.jobs WHERE idempotency_key = %s", (key,)).fetchone()
    if first is None:
        return None
    if first["discovery_id"] is None or (discovery_id is not None and first["discovery_id"] != discovery_id):
        raise Conflict("That Idempotency-Key was used for something else.")
    return first["discovery_id"]


def _starting(jobs, user_id: UUID, key: str, discovery_id: UUID | None, change) -> dict:
    """In one locked transaction: `change(conn)` returns the discovery, ready for a new job."""
    from .jobs import _Effects  # jobs imports this module

    effects = _Effects()
    with jobs._locked(user_id) as conn:
        first = _again_with_same_key(conn, key, discovery_id)
        if first is None:
            first = change(conn)
            _start_job(conn, jobs, first, key, effects)
    jobs._after(effects)
    return view(jobs, user_id, first)


def wants_attempt(conn, job: dict) -> bool:
    """Whether a discover job still has something to do."""
    row = conn.execute("SELECT state FROM app.discoveries WHERE id = %s", (job["discovery_id"],)).fetchone()
    return row is not None and row["state"] == "working"


def end(conn, job: dict, state: str, error: str | None) -> None:
    """The job is over. If it reported nothing, an earlier result stands."""
    conn.execute(
        "UPDATE app.discoveries SET state = CASE WHEN result IS NOT NULL THEN 'result' "
        "WHEN %s = 'failed' THEN 'failed' ELSE 'stopped' END, checking = NULL, error = %s, "
        "updated_at = clock_timestamp() WHERE id = %s AND state = 'working'", (state, error, job["discovery_id"]))


def job_views(conn, where: str, params: list, limit: int, *, latest: bool = True) -> list[dict]:
    """The discover jobs among those `where` (on app.jobs as j) names, newest first."""
    if latest:
        where = (f"({where}) AND NOT EXISTS (SELECT 1 FROM app.jobs x WHERE x.owner_id = j.owner_id "
                 "AND x.discovery_id = j.discovery_id AND x.created_at > j.created_at)")
    rows = conn.execute(
        """SELECT j.id, j.discovery_id, j.state, j.phase, j.error, j.stop_requested, j.created_at, j.started_at,
                  j.ended_at, a.state AS attempt, d.name, d.state AS discovery, d.recipe IS NOT NULL AS usable,
                  CASE WHEN j.state = 'queued' THEN app.queue_position(j.id) END AS position,
                  (SELECT count(*) FROM app.discovery_pages p
                   WHERE p.owner_id = j.owner_id AND p.discovery_id = j.discovery_id) AS pages
           FROM app.jobs j
           JOIN app.discoveries d ON d.owner_id = j.owner_id AND d.id = j.discovery_id
           LEFT JOIN app.attempts a ON a.owner_id = j.owner_id AND a.job_id = j.id AND a.state IN ('new', 'claimed')
           WHERE j.kind = 'discover' AND (""" + where + ") ORDER BY j.created_at DESC LIMIT %s",
        (*params, limit)).fetchall()
    out = []
    for r in rows:
        outcome = None  # also for a stopped or failed job, unless its question stands
        if r["state"] == "done" or (r["state"] in _ENDED and r["discovery"] == "question"):
            if r["discovery"] == "question":
                outcome = "question"
            elif r["discovery"] == "result":
                outcome = "result" if r["usable"] else "nothing"
            elif r["discovery"] == "failed":
                outcome = "nothing"
        out.append({
            "id": str(r["id"]), "kind": "discover", "discovery_id": str(r["discovery_id"]), "run_id": None,
            "state": r["state"], "phase": r["phase"], "position": r["position"], "stopping": r["stop_requested"],
            "starting": r["state"] == "running" and r["attempt"] == "new", "step": None, "error": r["error"],
            "created_at": iso(r["created_at"]), "started_at": iso(r["started_at"]), "ended_at": iso(r["ended_at"]),
            "cost": 0, "charge_unknown": 0, "title": r["name"], "pages": r["pages"], "outcome": outcome})
    return out


# ── What a container reports (web/work.py, in the attempt's transaction) ──────

def ask(conn, row: dict, question: dict, attempt_id: UUID) -> None:
    answered = {a["id"] for a in row["answers"]}
    if question["id"] in answered or len(answered) >= MAX_ANSWERS:  # never round again
        _update(conn, row["id"], state="failed" if row["result"] is None else "result", error=UNCLEAR,
                question=None, reported=attempt_id)
        return
    _update(conn, row["id"], state="question", question=question, checked=None, error=None,
            revision=row["revision"] + 1, reported=attempt_id)


def _accept(row: dict, recipe: dict | None, starts: list[str]) -> tuple[dict | None, str]:
    """(the recipe as an award carries it, "") or (None, why it can't be one)."""
    if recipe is None:
        return None, ""
    try:
        if len(json.dumps(recipe)) > asking.MAX_RECIPE:
            return None, "the definition is too large"
        # Discovery never sets the pace, so a container doesn't either.
        recipe = {k: v for k, v in recipe.items() if k not in ("concurrency", "delay")}
        recipe["name"] = row["award_id"]
        if '"first_external"' in json.dumps(recipe.get("layers")) + json.dumps(recipe.get("extract")):
            return None, "a rule that guesses isn't accepted"
        award = awards.load_award({"format": awards.FORMAT, "version": awards.VERSION, "id": row["award_id"],
                                   "name": row["name"], "site": recipe.get("site"), "recipe": recipe})
        theirs = site(award.site)
        if not any(theirs and (theirs == s or theirs.endswith("." + s) or s.endswith("." + theirs))
                   for s in map(site, starts) if s):
            return None, "it is for another site than the page you gave"
        accepted = awards.award_to_dict(award)["recipe"]
        json.dumps(accepted, ensure_ascii=False).encode("utf-8")
        if "\\u0000" in json.dumps(accepted):
            return None, "it holds a character that can't be kept"
        return accepted, ""
    except (awards.AwardError, ValueError, TypeError, RecursionError) as exc:
        return None, str(exc)[:300]


def _same_but_rule(a: dict, b: dict) -> bool:
    """A correction may change the author rule and nothing else."""
    def rest(recipe):
        return {**recipe, "extract": {k: v for k, v in recipe["extract"].items() if k != "rule"}}
    return rest(a) == rest(b)


def take(conn, row: dict, report: dict, attempt_id: UUID) -> None:
    """Store what a discovery or a check found. The service decides what is ready."""
    checking = row["checking"]
    labels = row["labels"] if checking is None else checking
    start = conn.execute("SELECT final_url, error, error_status FROM app.discovery_pages "
                         "WHERE discovery_id = %s AND url = %s", (row["id"], row["url"])).fetchall()
    recipe, refused = _accept(row, report["recipe"], [row["url"], *(p["final_url"] for p in start if p["final_url"])])
    if checking is not None and recipe is not None and not _same_but_rule(row["recipe"], recipe):
        recipe, refused = None, "more than the rule changed"
    if checking is not None and recipe is None:  # the earlier result and recipe stand
        check = {"reason": report["reason"] or f"The corrected rule was not valid: {refused}",
                 "conflicts": report["conflicts"], "unchecked": report["unchecked"], "warnings": [],
                 "labels_used": len(labels)}
        _update(conn, row["id"], state="result", labels=labels, checking=None, checked=check, error=None,
                reported=attempt_id)
        return

    pairs = [tuple(p) for p in report["pairs"]]
    rows, seen = [], set()
    for author, found_on in pairs:
        if page_key(author) not in seen:
            seen.add(page_key(author))
            rows.append({"page": found_on, "website": author})
    unsettled = report["unsettled"]
    if refused:
        unsettled = [*unsettled, {"step": "recipe", "message": discovering.UNSETTLED_WORDS["recipe"],
                                  "detail": refused}]
    result = {
        "ready": recipe is not None and bool(rows) and not report["conflicts"],
        "per_page": recipe["extract"].get("per_page", "one") if recipe else None,
        "rule": report["rule"], "confidence": report["confidence"],
        "sample": {**report["sample"], "rows": rows[:discovering.SAMPLE_ROWS]},
        "pages": report["pages"], "findings": report["findings"], "unsettled": unsettled,
        "changes": [], "conflicts": report["conflicts"], "unchecked": report["unchecked"],
        "warnings": report["warnings"], "reason": report["reason"],
        "labels_used": len(labels)}
    if checking is not None:
        before = [tuple(p) for p in row["kept"]["pairs"]]
        result["changes"] = discovering.compute_changes(before, pairs, result["per_page"] == "many")
        result["findings"] = row["result"]["findings"] + result["findings"]

    # A start page that would not let us in is said plainly.
    if recipe is None and any(u["step"] == "fetch" for u in unsettled) and start and all(
            p["error"] is not None for p in start) and any(
            p["error"] == asking.REFUSED_PAGE or p["error_status"] in asking.REFUSALS for p in start):
        _update(conn, row["id"], state="failed", error=REFUSED, question=None, result=None, recipe=None,
                reported=attempt_id)
        return
    _update(conn, row["id"], state="result", question=None, recipe=recipe, result=result,
            kept={"pairs": pairs}, labels=labels, checking=None, checked=None, error=None,
            revision=row["revision"] + 1, reported=attempt_id)


# ── What a person reads ───────────────────────────────────────────────────────

def view(jobs, user_id: UUID, discovery_id: UUID) -> dict:
    with jobs.store.as_user(user_id) as conn:
        row = conn.execute("SELECT * FROM app.discoveries WHERE id = %s", (discovery_id,)).fetchone()
        if row is None:
            raise NotFound("no such discovery")
        found = job_views(conn, "j.discovery_id = %s", [discovery_id], 1)
    return {"id": str(row["id"]), "name": row["name"], "url": row["url"], "state": row["state"],
            "revision": row["revision"], "error": row["error"], "job": found[0] if found else None,
            "created_at": iso(row["created_at"]), "updated_at": iso(row["updated_at"]),
            "question": row["question"] if row["state"] == "question" else None,
            "result": row["result"], "check": row["checked"]}


def _drop_untouched(conn) -> int:
    return conn.execute("DELETE FROM app.discoveries d WHERE d.updated_at < now() - %s AND NOT EXISTS ("
                        "SELECT 1 FROM app.jobs j WHERE j.owner_id = d.owner_id AND j.discovery_id = d.id "
                        "AND j.state NOT IN ('done', 'stopped', 'failed'))", (timedelta(days=KEPT_DAYS),)).rowcount


def listing(jobs, user_id: UUID) -> dict:
    """Theirs, newest first. Those long untouched are deleted."""
    with jobs._locked(user_id) as conn:
        _drop_untouched(conn)
        rows = conn.execute("SELECT id, name, url, state, updated_at FROM app.discoveries "
                            "ORDER BY created_at DESC, id").fetchall()
        newest = {j["discovery_id"]: j for j in job_views(conn, "true", [], max(len(rows), 1))}
    return {"discoveries": [{"id": str(r["id"]), "name": r["name"], "url": r["url"], "state": r["state"],
                             "updated_at": iso(r["updated_at"]), "job": newest.get(str(r["id"]))} for r in rows]}


# ── What a person asks ────────────────────────────────────────────────────────

def _room(conn) -> None:
    count = conn.execute("SELECT count(*) AS n FROM app.discoveries WHERE state = ANY(%s)",
                         (list(_UNFINISHED),)).fetchone()["n"]
    if count >= MAX_UNFINISHED:
        raise Conflict(f"You are adding {count} awards already. Finish or discard one first.")


def _taken(current: library.Opened) -> set[str]:
    """Ids in use, also by awards since removed."""
    return {a.id for a in current.library.awards} | set(current.versions)


def start(jobs, user_id: UUID, url: str, name: str, key: str) -> dict:
    try:
        title = discovering.check_request(url, name)
    except discovering.DiscoverError as exc:
        raise Unprocessable(str(exc)) from None
    if not asking.address(url) or any(ord(c) < 32 for c in url + title):
        raise Unprocessable("That is not a usable web address or name.")

    def change(conn) -> UUID:
        _room(conn)
        with library.opened(conn) as current:
            proposed = discovering.new_award_id(url, ())[:70]
            proposed = discovering.free_id(proposed, _taken(current))
        return conn.execute("INSERT INTO app.discoveries (owner_id, url, name, award_id) "
                            "VALUES (app.current_user_id(), %s, %s, %s) RETURNING id",
                            (url, title, proposed)).fetchone()["id"]
    return _starting(jobs, user_id, key, None, change)


def answer(jobs, user_id: UUID, discovery_id: UUID, question_id: str, picks, index, key: str) -> dict:
    def change(conn) -> UUID:
        row = _row(conn, discovery_id)
        question = row["question"]
        if row["state"] != "question" or question is None or question["id"] != question_id:
            raise Stale(discovery_id, "That question is no longer open.")
        labels = row["labels"]
        try:
            if question["kind"] == "extract":
                missing = sum(p["page"] not in (picks or {}) for p in question["pages"])
                if missing:
                    raise Unprocessable(f"{missing} question{' still needs' if missing == 1 else 's still need'}"
                                        " an answer.")
                value = discovering.Discoverer._check(question, {"picks": picks})
                for entry in question["pages"]:  # what the person says is a label
                    chosen = value[entry["page"]]
                    labels[page_key(entry["page"])] = {
                        "page": entry["page"], "value": entry["links"][chosen]["url"] if chosen >= 0 else None}
            else:
                value = discovering.Discoverer._check(question, {"index": index})
        except discovering.DiscoverError as exc:
            raise Unprocessable(str(exc)) from None
        _update(conn, discovery_id, state="working", question=None, labels=labels, error=None,
                answers=row["answers"] + [{"id": question["id"], "kind": question["kind"], "value": value}])
        return discovery_id
    return _starting(jobs, user_id, key, discovery_id, change)


def check(jobs, user_id: UUID, discovery_id: UUID, revision: int, labels: dict, key: str) -> dict:
    def change(conn) -> UUID:
        row = _row(conn, discovery_id)
        if row["state"] != "result" or row["recipe"] is None or row["revision"] != revision:
            raise Stale(discovery_id, "That result is no longer current. Start the correction from the latest result.")
        pending = {"pages": row["result"]["pages"], "per_page": row["result"]["per_page"]}
        try:
            merged = discovering.Discoverer._validated(pending, labels, row["labels"])
        except discovering.DiscoverError as exc:
            raise Unprocessable(str(exc)) from None
        _update(conn, discovery_id, state="working", checking=merged, checked=None, error=None)
        return discovery_id
    return _starting(jobs, user_id, key, discovery_id, change)


def again(jobs, user_id: UUID, discovery_id: UUID, key: str) -> dict:
    """Once more, from the saved pages; pages that failed are read again."""
    def change(conn) -> UUID:
        row = _row(conn, discovery_id)
        nothing = row["state"] == "result" and row["recipe"] is None
        if row["state"] not in ("failed", "stopped") and not nothing:
            raise Stale(discovery_id, "Only one that couldn't finish can be tried again.")
        if not nothing:
            _room(conn)
        conn.execute("DELETE FROM app.discovery_pages WHERE discovery_id = %s AND error IS NOT NULL",
                     (discovery_id,))
        fields = {"state": "working", "question": None, "checking": None, "checked": None, "error": None}
        if nothing:  # the answers led nowhere: let them be given again
            fields.update(answers=[], labels={})
        _update(conn, discovery_id, **fields)
        return discovery_id
    return _starting(jobs, user_id, key, discovery_id, change)


def save(jobs, user_id: UUID, discovery_id: UUID, revision: int) -> str:
    """Put a ready result in the shared library and forget the discovery; returns
    the award's id."""
    from .jobs import _Effects

    effects = _Effects()
    with jobs._locked(user_id) as conn:
        row = _row(conn, discovery_id)
        if row["state"] != "result" or row["revision"] != revision:
            raise Stale(discovery_id)
        if row["recipe"] is None or not row["result"]["ready"]:
            raise Stale(discovery_id, "This result isn't ready to be saved.")
        for _ in range(5):
            with library.opened(conn) as current:
                award_id = discovering.free_id(row["award_id"], _taken(current))
                try:
                    award = awards.load_award({
                        "format": awards.FORMAT, "version": awards.VERSION, "id": award_id, "name": row["name"],
                        "site": row["recipe"]["site"], "recipe": {**row["recipe"], "name": award_id}})
                    library.save(conn, current, award, "added")
                except library.Changed:
                    continue  # somebody took the id just now
                except awards.AwardError as exc:
                    raise Unprocessable(f"The award could not be saved: {exc}") from None
                break
        else:
            raise Conflict("The award couldn't be saved just now. Try again.")
        _finish_job(conn, jobs, discovery_id, "done", effects)
        conn.execute("DELETE FROM app.discoveries WHERE id = %s", (discovery_id,))
    jobs._after(effects)
    return award_id


def discard(jobs, user_id: UUID, discovery_id: UUID) -> None:
    """Also while it is working: its job is stopped first."""
    from .jobs import _Effects

    effects = _Effects()
    with jobs._locked(user_id) as conn:
        _row(conn, discovery_id)
        _finish_job(conn, jobs, discovery_id, "stopped", effects)
        conn.execute("DELETE FROM app.discoveries WHERE id = %s", (discovery_id,))
    jobs._after(effects)
