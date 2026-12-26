"""A person's collections, and what is special about a collect job.

A collect job reads the chosen editions of one or several awards, one row of
app.collections per edition. The rows hold the progress, so a container that
dies loses only the edition it was reading: that one waits for the next one,
at most TRIES times.

Which editions count as collected, what "new" chooses and what a review is made
of are awards' own rules, run on the person's rows (workspace.open_collections).
web/jobs.py imports this module, so it imports neither jobs nor reviews.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

from psycopg.types.json import Jsonb

from .. import awards, collect
from . import library, workspace
from .common import Conflict, NotFound, Unprocessable, iso

MAX_AWARDS = collect.MAX_AWARDS
MAX_EDITIONS = 500            # in one job
STARTS_PER_HOUR = 20
TRIES = 3                     # containers that may die on one edition
SAMPLE_PAIRS = collect.SAMPLE_SHOWN
JOBS_SHOWN = 20
TRIES_ERROR = "Reading this edition stopped three times without finishing."
_ORIGINS = {awards.ORIGIN_BUILT_IN: "built in", awards.ORIGIN_COPY: "copy", awards.ORIGIN_YOURS: "added"}


# ── Starting ──────────────────────────────────────────────────────────────────

def start(jobs, user_id: UUID, chosen: list[dict], sample: bool, key: str) -> dict:
    """A collect job for `chosen` ([{"id", "version", "mode", "editions"}]), and
    its view. The same key again gives the first job. Free: no Claude key."""
    with jobs._locked(user_id) as conn:
        first = conn.execute("SELECT id FROM app.jobs WHERE idempotency_key = %s", (key,)).fetchone()
        job_id = first["id"] if first else _insert(conn, chosen, sample, key)
    jobs.wake()
    return jobs.status(user_id, job_id)


def _insert(conn, chosen: list[dict], sample: bool, key: str) -> UUID:
    ids = [c["id"] for c in chosen]
    if not 1 <= len(ids) <= MAX_AWARDS:
        raise Unprocessable(f"Choose from 1 to {MAX_AWARDS} awards.")
    if len(set(ids)) != len(ids):
        raise Unprocessable("The same award is chosen twice.")
    if sample and len(ids) != 1:
        raise Unprocessable("A sample takes one award.")
    recent = conn.execute("SELECT count(*) AS n FROM app.jobs WHERE kind = 'collect' AND created_at > now() - %s",
                          (timedelta(hours=1),)).fetchone()["n"]
    if recent >= STARTS_PER_HOUR:
        raise Conflict(f"You have started many collections. At most {STARTS_PER_HOUR} an hour: try again later.")
    with library.opened(conn) as current:
        found = [current.award(i) for i in ids]
        for choice in chosen:
            if choice["version"] != current.version(choice["id"]):
                raise library.Changed(choice["id"])
        with workspace.open_collections(conn, awards=ids):
            done = awards.history(ids)
        picked, asked = [], []  # asked: the choices as they are kept, nothing unchecked in them
        for choice, award in zip(chosen, found):
            try:
                keys = awards.select_editions(award, choice["mode"], choice["editions"], done)
            except awards.AwardError as exc:
                raise Unprocessable(str(exc)) from None
            asked.append({"id": award.id, "version": choice["version"], "mode": choice["mode"],
                          "editions": keys if choice["mode"] == "custom" else []})
            if keys:
                picked.append((award, keys[:1] if sample else keys))
    if not picked:
        raise Conflict(awards.all_collected_message(found[0]) if len(found) == 1 else
                       "Every edition of these awards has been collected. Choose editions to collect one again.")
    if sum(len(keys) for _, keys in picked) > MAX_EDITIONS:
        raise Unprocessable(f"At most {MAX_EDITIONS} editions can be collected at once. Choose fewer.")
    if not sample:
        busy = {(r["award_id"], r["edition_key"]): r for r in conn.execute(
            "SELECT award_id, edition_key, award_name, label FROM app.collections "
            "WHERE state IN ('waiting', 'running') AND NOT sample AND award_id = ANY(%s)", (ids,))}
        for award, keys in picked:
            for edition in keys:
                if (award.id, edition) in busy:
                    row = busy[award.id, edition]
                    raise Conflict(f"{row['award_name']} {row['label']} is already being collected.")
    request = {"sample": sample, "chosen": asked, "awards": [
        {"id": award.id, "name": award.name, "version": current.version(award.id),
         "definition": awards.award_to_dict(award), "editions": keys} for award, keys in picked]}
    job_id = conn.execute("INSERT INTO app.jobs (owner_id, kind, request, idempotency_key) "
                          "VALUES (app.current_user_id(), 'collect', %s, %s) RETURNING id",
                          (Jsonb(request), key)).fetchone()["id"]
    conn.execute("SELECT app.queue_add(%s)", (job_id,))
    position = 0
    for award, keys in picked:
        labels = {e.key: e.label for e in award.editions}
        for edition in keys:
            conn.execute(
                "INSERT INTO app.collections (owner_id, award_id, edition_key, job, state, sample, award_name, "
                "label, position) VALUES (app.current_user_id(), %s, %s, %s, 'waiting', %s, %s, %s, %s)",
                (award.id, edition, job_id, sample, award.name, labels[edition], position))
            position += 1
    return job_id


# ── A job's steps (web/jobs.py, in its locked transaction) ────────────────────

def release_running(conn, job_id: UUID) -> None:
    """Whoever was reading is gone: the edition waits again."""
    conn.execute("UPDATE app.collections SET state = 'waiting' WHERE job = %s AND state = 'running'", (job_id,))


def drop_worn(conn, job_id: UUID) -> int:
    """Give up on editions that TRIES containers didn't get through; how many."""
    return conn.execute(
        "UPDATE app.collections SET state = 'failed', finished_at = now(), sites = 0, error = %s "
        "WHERE job = %s AND state IN ('waiting', 'running') AND tries >= %s",
        (TRIES_ERROR, job_id, TRIES)).rowcount


def next_todo(conn, job_id: UUID) -> list[int]:
    """The editions the next attempt reads, in order; [] when the job is done."""
    release_running(conn, job_id)
    drop_worn(conn, job_id)
    return [r["id"] for r in conn.execute(
        "SELECT id FROM app.collections WHERE job = %s AND state = 'waiting' ORDER BY position", (job_id,))]


def end(conn, job_id: UUID) -> None:
    """The job is over: what is finished stays, the rest was stopped."""
    conn.execute("UPDATE app.collections SET state = 'stopped', finished_at = now() "
                 "WHERE job = %s AND state IN ('waiting', 'running')", (job_id,))


# ── Jobs as the page shows them ───────────────────────────────────────────────

def views(conn, where: str, params: list, limit: int) -> list[dict]:
    """The collect jobs among those `where` (on app.jobs as j) names, newest first."""
    rows = conn.execute(
        """SELECT j.id, j.state, j.phase, j.error, j.stop_requested, j.created_at, j.started_at, j.ended_at,
                  j.request ->> 'sample' AS sample, a.done AS pages, a.state AS attempt,
                  CASE WHEN j.state = 'queued' THEN app.queue_position(j.id) END AS position,
                  n.total, n.complete, n.partial, n.failed, n.stopped, n.ids, n.names,
                  (SELECT count(DISTINCT s.page_key) FROM app.collections c
                   JOIN app.collection_sites s ON s.owner_id = c.owner_id AND s.collection_id = c.id
                   WHERE c.owner_id = j.owner_id AND c.job = j.id AND c.state IN ('complete', 'partial')) AS websites,
                  cur.award_name, cur.label
           FROM app.jobs j
           LEFT JOIN app.attempts a ON a.owner_id = j.owner_id AND a.job_id = j.id AND a.state IN ('new', 'claimed')
           CROSS JOIN LATERAL (
               SELECT count(*) AS total,
                      count(*) FILTER (WHERE c.state = 'complete') AS complete,
                      count(*) FILTER (WHERE c.state = 'partial') AS partial,
                      count(*) FILTER (WHERE c.state = 'failed') AS failed,
                      count(*) FILTER (WHERE c.state = 'stopped') AS stopped,
                      array_agg(c.award_id ORDER BY c.position) AS ids,
                      array_agg(c.award_name ORDER BY c.position) AS names
               FROM app.collections c WHERE c.owner_id = j.owner_id AND c.job = j.id) n
           LEFT JOIN LATERAL (
               SELECT c.award_name, c.label FROM app.collections c
               WHERE c.owner_id = j.owner_id AND c.job = j.id AND c.state = 'running'
               ORDER BY c.position LIMIT 1) cur ON true
           WHERE j.kind = 'collect' AND (""" + where + ") ORDER BY j.created_at DESC LIMIT %s",
        (*params, limit)).fetchall()
    out = []
    for r in rows:
        named = list(dict(zip(r["ids"] or [], r["names"] or [])).values())
        title = named[0] if named else "Collection"
        if len(named) > 1:
            title += f" and {len(named) - 1} more"
        out.append({
            "id": str(r["id"]), "kind": "collect", "run_id": None, "state": r["state"], "phase": r["phase"],
            "position": r["position"], "stopping": r["stop_requested"],
            "starting": r["state"] == "running" and r["attempt"] == "new", "step": None, "error": r["error"],
            "created_at": iso(r["created_at"]), "started_at": iso(r["started_at"]), "ended_at": iso(r["ended_at"]),
            "cost": 0, "charge_unknown": 0, "title": title, "sample": r["sample"] == "true",
            "editions": {"done": r["complete"] + r["partial"] + r["failed"], "total": r["total"],
                         **{s: r[s] for s in ("complete", "partial", "failed", "stopped")}},
            "current": None if r["label"] is None else
                       {"award": r["award_name"], "label": r["label"], "pages": r["pages"] or 0},
            "websites": r["websites"]})
    return out


# ── What a person reads ───────────────────────────────────────────────────────

def _utc(stamp: str | None) -> str | None:
    """A time of the workspace's, as ISO 8601 in UTC."""
    return stamp + "+00:00" if stamp else None


# Each award's newest job with something to show, and what that job found of it.
_SAVED = """
WITH good AS (
    SELECT c.award_id, c.job, c.id, c.owner_id, c.finished_at, j.created_at
    FROM app.collections c JOIN app.jobs j ON j.owner_id = c.owner_id AND j.id = c.job
    WHERE NOT c.sample AND c.state IN ('complete', 'partial')),
newest AS (
    SELECT DISTINCT ON (award_id) award_id, job FROM good ORDER BY award_id, created_at DESC, job)
SELECT g.award_id, g.job, max(g.finished_at) AS date, count(DISTINCT g.id) AS editions,
       count(DISTINCT s.page_key) AS sites
FROM newest n JOIN good g ON g.award_id = n.award_id AND g.job = n.job
LEFT JOIN app.collection_sites s ON s.owner_id = g.owner_id AND s.collection_id = g.id
GROUP BY g.award_id, g.job"""


def _award_views(conn, current: library.Opened, listed) -> list[dict]:
    ids = [a.id for a in listed]
    with workspace.open_collections(conn, awards=ids):
        done, tried = awards.history(ids), awards.attempts(ids)
    saved = {r["award_id"]: r for r in conn.execute(_SAVED)}
    out = []
    for award in listed:
        editions = []
        for edition in award.editions:
            complete = done.get(award.id, {}).get(edition.key)
            attempt = tried.get(award.id, {}).get(edition.key)
            editions.append({
                "key": edition.key, "label": edition.label,
                "complete": complete and {"date": _utc(complete["collected_at"]), "sites": complete["sites"]},
                "attempt": attempt and {"state": attempt["state"], "date": _utc(attempt["date"]),
                                        "sites": attempt["sites"], "failed_pages": attempt["failed_pages"],
                                        "error": attempt["error"]}})
        best = saved.get(award.id)
        out.append({
            "id": award.id, "name": award.name, "site": award.site, "origin": _ORIGINS[award.origin],
            "version": current.version(award.id), "built_in_changed": award.built_in_changed,
            "verified": award.verified, "input": award.recipe.seeds.input,
            "needs_start_pages": award.needs_start_pages, "editions": editions,
            "saved": best and {"job": str(best["job"]), "date": iso(best["date"]), "sites": best["sites"],
                               "editions": best["editions"]}})
    return out


def listing(store, user_id: UUID) -> dict:
    with store.as_user(user_id) as conn, library.opened(conn) as current:
        return {"awards": _award_views(conn, current, current.library.awards),
                "removed": library.removed(conn, current.removed),
                "problems": [{"id": p["file"].removesuffix(awards.LOCAL_SUFFIX), "message": p["message"]}
                             for p in current.library.problems]}


def award(store, user_id: UUID, award_id: str) -> dict:
    """One award as listing() shows it."""
    with store.as_user(user_id) as conn:
        return view(conn, award_id)


def view(conn, award_id: str) -> dict:
    """award(), in a transaction that is already open."""
    with library.opened(conn) as current:
        return _award_views(conn, current, [current.award(award_id)])[0]


def _edition(row: dict) -> dict:
    return {"key": row["edition_key"], "label": row["label"], "state": row["state"], "sites": row["sites"],
            "failed_pages": row["failed_pages"], "refused_pages": row["refused_pages"], "limited": row["limited"],
            "error": row["error"], "started": row["started_at"] is not None}


def history(store, user_id: UUID, award_id: str) -> list[dict]:
    """The person's newest collect jobs that had this award, also one that has
    since been removed from the library."""
    with store.as_user(user_id) as conn:
        with library.opened(conn) as current:
            known = any(a.id == award_id for a in current.library.awards)
        rows = conn.execute(
            "SELECT c.*, j.created_at AS job_created, j.request ->> 'sample' AS job_sample "
            "FROM app.collections c JOIN app.jobs j ON j.owner_id = c.owner_id AND j.id = c.job "
            "WHERE c.award_id = %s AND c.job IN ("
            "  SELECT x.id FROM app.jobs x WHERE x.kind = 'collect' AND EXISTS ("
            "    SELECT 1 FROM app.collections y WHERE y.owner_id = x.owner_id AND y.job = x.id AND y.award_id = %s)"
            "  ORDER BY x.created_at DESC LIMIT %s) "
            "ORDER BY j.created_at DESC, c.job, c.position", (award_id, award_id, JOBS_SHOWN)).fetchall()
        websites = {r["job"]: r["n"] for r in conn.execute(
            "SELECT c.job, count(DISTINCT s.page_key) AS n FROM app.collections c "
            "JOIN app.collection_sites s ON s.owner_id = c.owner_id AND s.collection_id = c.id "
            "WHERE c.award_id = %s AND c.state IN ('complete', 'partial') AND c.job = ANY(%s) GROUP BY c.job",
            (award_id, list({r["job"] for r in rows})))}
    if not known and not rows:
        raise NotFound("no such award")
    jobs: dict[UUID, dict] = {}
    for row in rows:
        entry = jobs.setdefault(row["job"], {
            "job": str(row["job"]), "date": iso(row["job_created"]), "sample": row["job_sample"] == "true",
            "websites": websites.get(row["job"], 0), "editions": []})
        entry["editions"].append(_edition(row))
    return list(jobs.values())


def outcome(jobs, user_id: UUID, job_id: UUID) -> dict:
    """What one collect job found."""
    job = jobs.status(user_id, job_id)
    if job["kind"] != "collect":
        raise NotFound("no such collection")
    with jobs.store.as_user(user_id) as conn:
        request = conn.execute("SELECT request FROM app.jobs WHERE id = %s", (job_id,)).fetchone()["request"]
        rows = conn.execute("SELECT * FROM app.collections WHERE job = %s ORDER BY position", (job_id,)).fetchall()
        counted = conn.execute(
            "SELECT c.award_id, s.page_key FROM app.collections c "
            "JOIN app.collection_sites s ON s.owner_id = c.owner_id AND s.collection_id = c.id "
            "WHERE c.job = %s AND c.state IN ('complete', 'partial') GROUP BY c.award_id, s.page_key",
            (job_id,)).fetchall()
        pairs = conn.execute(
            "SELECT s.url, s.source_url AS source FROM app.collections c "
            "JOIN app.collection_sites s ON s.owner_id = c.owner_id AND s.collection_id = c.id "
            "WHERE c.job = %s AND c.sample ORDER BY c.position, s.position LIMIT %s",
            (job_id, SAMPLE_PAIRS)).fetchall()
    found: dict[str, dict] = {}
    for row in rows:
        entry = found.setdefault(row["award_id"], {"id": row["award_id"], "name": row["award_name"],
                                                   "websites": 0, "editions": []})
        entry["editions"].append(_edition(row))
    for row in counted:
        found[row["award_id"]]["websites"] += 1
    states = ("complete", "partial", "failed", "stopped", "waiting", "running")
    return {"job": job, "sample": job["sample"], "websites": job["websites"],
            "counts": {s: sum(r["state"] == s for r in rows) for s in states},
            "awards": list(found.values()), "pairs": pairs, "chosen": request["chosen"]}


# ── What a review is made of (web/reviews.py) ─────────────────────────────────

def review_ids(conn, current: library.Opened, chosen: list[dict]) -> list[int]:
    """The collections behind the chosen editions ([{"id", "editions" or None}]),
    by awards.review_ids."""
    ids = [c["id"] for c in chosen]
    if not 1 <= len(ids) <= MAX_AWARDS or len(set(ids)) != len(ids):
        raise Unprocessable(f"Choose from 1 to {MAX_AWARDS} awards, each once.")
    found = [current.award(i) for i in ids]
    taken: list[int] = []
    with workspace.open_collections(conn, awards=ids):
        for choice, award in zip(chosen, found):
            labels = {e.key: e.label for e in award.editions}
            if choice["editions"] is None:
                mine = [i for key in labels for i in awards.review_ids(award.id, key)]
                if not mine:
                    raise Conflict(f"Nothing of {award.name} has been collected yet.")
                taken += mine
                continue
            if not choice["editions"]:
                raise Unprocessable("Choose at least one edition.")
            for key in dict.fromkeys(choice["editions"]):
                mine = [] if "\x00" in key else awards.review_ids(award.id, key)
                if not mine:
                    if key not in labels:
                        raise NotFound("no such edition")
                    raise Conflict(f"{award.name} {labels[key]} hasn't been collected yet.")
                taken += mine
    return list(dict.fromkeys(taken))


def job_ids(conn, job_id: UUID, award_id: str | None) -> list[int]:
    """The collections of one job that have something to review."""
    job = conn.execute("SELECT request ->> 'sample' AS sample FROM app.jobs WHERE id = %s AND kind = 'collect'",
                       (job_id,)).fetchone()
    if job is None:
        raise NotFound("no such collection")
    rows = conn.execute("SELECT id, award_id, state FROM app.collections WHERE job = %s ORDER BY position",
                        (job_id,)).fetchall()
    if award_id is not None:
        rows = [r for r in rows if r["award_id"] == award_id]
        if not rows:
            raise NotFound("no such award in this collection")
    if job["sample"] == "true":
        raise Conflict("A sample is only for looking at; collect the editions to review them.")
    ids = [r["id"] for r in rows if r["state"] in ("complete", "partial")]
    if not ids:
        raise Conflict("No edition here has websites to review.")
    return ids


def names(conn, ids: list[int]) -> dict:
    """{(award id, edition key): (award name, label)} as these collections have them."""
    return {(r["award_id"], r["edition_key"]): (r["award_name"], r["label"]) for r in conn.execute(
        "SELECT award_id, edition_key, award_name, label FROM app.collections WHERE id = ANY(%s) ORDER BY id",
        (ids,))}


def source(conn, ids: list[int]) -> dict:
    """What a review of these collections is made of, with the counts as they are
    now. No id of a collection is in it: they are counted across people."""
    rows = {r["id"]: r for r in conn.execute(
        "SELECT id, award_id, edition_key, award_name, label, state, failed_pages FROM app.collections "
        "WHERE id = ANY(%s)", (ids,))}
    keys: dict[int, set] = {}
    for row in conn.execute("SELECT collection_id, page_key FROM app.collection_sites "
                            "WHERE collection_id = ANY(%s)", (ids,)):
        keys.setdefault(row["collection_id"], set()).add(row["page_key"])
    grouped: dict[str, dict[str, list[int]]] = {}
    for i in ids:
        grouped.setdefault(rows[i]["award_id"], {}).setdefault(rows[i]["edition_key"], []).append(i)
    out = []
    for award_id, editions in grouped.items():
        listed = []
        for edition, members in editions.items():
            newest = rows[max(members)]
            listed.append({"key": edition, "label": newest["label"], "state": newest["state"],
                           "failed_pages": newest["failed_pages"],
                           "sites": len(set().union(*(keys.get(i, set()) for i in members)))})
        out.append({"id": award_id, "name": rows[max(i for m in editions.values() for i in m)]["award_name"],
                    "editions": listed})
    return {"awards": out}
