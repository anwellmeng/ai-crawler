"""Collecting author websites from an award, one edition at a time.

`Collector` is to a collection what `runner.Run` is to a run: one background thread with its own
event loop, `start`, `stop`, `snapshot`, `join`. Each chosen edition is collected on its own, with the
award's recipe and the edition's pages as its seeds, and recorded in `collections` as complete,
partial, failed or stopped, with every (author site, page it was found on) pair in `collection_sites`.
Nothing here calls Claude. The engine is imported inside functions: it pulls in the browser, which
must not be imported before the app has set up its environment.

Database writes happen only in the collector's main coroutine, never in a worker.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import uuid
from dataclasses import replace
from datetime import datetime, timezone

from . import awards, db
from .scrapers.recipe import Seeds
from .utils import page_key, site

logger = logging.getLogger(__name__)

SAMPLE_SIZE = 5            # pages carried into each step of a sample
SAMPLE_SHOWN = 200         # pairs a sample keeps for the window
MAX_AWARDS = 20           # awards in one Collect
MAX_START_PAGES = 200      # lines accepted in one request for an input award
NO_SITES = "No author websites were found on these pages."
BROKEN = "Something went wrong while reading this edition. The details are in the log file."


class CollectError(ValueError):
    """A request that can't be done; the text is fit to show."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


# ── Input awards: the user's start pages ──────────────────────────────────────

def edition_key_for(url: str) -> str:
    """A key that stays the same for the same page: "p" and 10 hex digits of the sha1 of its page_key."""
    return "p" + hashlib.sha1(page_key(url).encode("utf-8")).hexdigest()[:10]


def add_start_pages(award: awards.Award, text: str) -> awards.Award:
    """Save the start pages typed for an input award as a local copy of it and return that copy.

    One URL per line, each on the award's site; repeats (by page_key) are dropped. One bad line
    refuses the whole request, naming the line, and saves nothing. Pages already saved stay."""
    if not award.recipe.seeds.input:
        raise CollectError("This award has its own pages; there are no start pages to add.")
    pairs = []
    for number, raw in enumerate(str(text or "").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if not re.match(r"https?://[^/\s?#]+", line, re.IGNORECASE) or any(c.isspace() for c in line):
            raise CollectError(f"Line {number}: not a web address that starts with http:// or https://.")
        try:
            on_site = awards._on_site(line, award.site)
        except ValueError:
            on_site = False
        if not on_site:
            raise CollectError(f"Line {number}: this page is not on the award's site ({site(award.site)}).")
        pairs.append(line)
    if not pairs:
        raise CollectError("Type at least one start page, one web address per line.")
    if len(pairs) > MAX_START_PAGES:
        raise CollectError(f"At most {MAX_START_PAGES} start pages at a time.")
    editions = list(award.declared)
    known = {page_key(u) for e in editions for u in e.urls}
    for url in pairs:
        if page_key(url) in known:
            continue
        known.add(page_key(url))
        editions.append(awards.Edition(edition_key_for(url), re.sub(r"^https?://", "", url, flags=re.I), (url,)))
    based_on = award.based_on if award.origin != awards.ORIGIN_BUILT_IN else awards.fingerprint(award)
    data = awards.award_to_dict(replace(award, declared=tuple(editions), based_on=based_on))
    saved = awards.load_award(data)     # the same checks as any award file
    awards.save_award(saved, awards.local_dir() / f"{saved.id}.award.json")
    origin = awards.ORIGIN_YOURS if award.origin == awards.ORIGIN_YOURS else awards.ORIGIN_COPY
    return replace(saved, origin=origin, verified=None)


# ── The collector ─────────────────────────────────────────────────────────────

class Collector:
    """One collection at a time, in a background thread. Safe to call from the window's threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._state = self._blank()

    @staticmethod
    def _blank() -> dict:
        return {"state": "idle", "award_id": None, "award_name": None, "sample": False, "current": None,
                "editions": [], "awards": [], "progress": "", "problem": None, "pairs": [], "job": None}

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state, editions=[dict(e) for e in self._state["editions"]],
                        awards=[dict(a, editions=[dict(e) for e in a["editions"]]) for a in self._state["awards"]],
                        pairs=[dict(p) for p in self._state["pairs"]])

    def _set(self, **fields) -> None:
        with self._lock:
            self._state.update(fields)

    def _edition(self, key: str, **fields) -> None:
        with self._lock:
            for e in self._state["editions"]:
                if e["key"] == key:
                    e.update(fields)

    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self, award: awards.Award, keys, *, sample: bool = False) -> str:
        """Begin collecting the editions `keys` of `award`, in the order given. A sample collects
        only the first, a few pages deep. Returns the job id."""
        plan = self._plan([(award, keys)])
        if sample:
            plan = [(award, editions[:1]) for award, editions in plan]
        return self._launch(plan, bool(sample))

    def start_many(self, requests) -> str:
        """Begin collecting several awards one after the other, each award's editions in order. `requests` is
        a list of (award, [edition keys]), already chosen (see awards.select_editions). All of it is checked
        before anything starts; one Collect shares one job id. A sample is always one award, so not here."""
        return self._launch(self._plan(requests), False)

    @staticmethod
    def _plan(requests) -> list[tuple[awards.Award, list]]:
        requests = list(requests or ())
        if not requests:
            raise CollectError("Choose at least one award.")
        if len(requests) > MAX_AWARDS:
            raise CollectError(f"At most {MAX_AWARDS} awards can be collected at once.")
        if len({a.id for a, _ in requests}) != len(requests):
            raise CollectError("The same award is chosen twice.")
        plan = []
        for award, keys in requests:
            wanted = list(dict.fromkeys(keys or ()))
            if award.needs_start_pages:
                raise CollectError(f"{award.name} needs its start pages first. Add them, then collect.")
            if not wanted:
                raise CollectError("Choose at least one edition." if len(requests) == 1
                                   else f"Choose at least one edition of {award.name}.")
            by_key = {e.key: e for e in award.editions}
            unknown = [k for k in wanted if k not in by_key]
            if unknown:
                raise CollectError(f"{award.name} has no edition {', '.join(repr(k) for k in unknown)}.")
            plan.append((award, [by_key[k] for k in wanted]))
        return plan

    def _launch(self, plan, sample: bool) -> str:
        job = uuid.uuid4().hex
        entries = [{"award_id": a.id, "name": a.name, "state": "waiting",
                    "editions": [{"key": e.key, "label": e.label, "state": "waiting", "sites": None, "failed_pages": 0}
                                 for e in editions]} for a, editions in plan]
        first = entries[0]
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise CollectError("A collection is already in progress.")
            self._state = dict(self._blank(), state="running", award_id=first["award_id"], award_name=first["name"],
                               sample=sample, job=job, awards=entries, editions=first["editions"])
            loop = asyncio.new_event_loop()
            task = loop.create_task(self._execute(plan, sample, job))
            self._loop, self._task = loop, task
            self._thread = threading.Thread(target=self._work, args=(loop, task), name=f"collect-{first['award_id']}",
                                            daemon=True)
            self._thread.start()
        return job

    def stop(self) -> None:
        """Ask the collection to stop. Returns at once; watch snapshot()['state']."""
        with self._lock:
            loop, task = self._loop, self._task
            if not (self._thread and self._thread.is_alive() and loop and task):
                return
            if self._state["state"] != "running":
                return
            self._state["state"] = "stopping"
        loop.call_soon_threadsafe(task.cancel)

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread:
            thread.join(timeout)

    def _work(self, loop, task) -> None:
        try:
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        except BaseException:
            logger.exception("Collection thread failed")
        finally:
            loop.close()

    def _award_state(self, award_id: str, state: str) -> None:
        with self._lock:
            for a in self._state["awards"]:
                if a["award_id"] == award_id:
                    a["state"] = state

    async def _execute(self, plan, sample: bool, job: str) -> None:
        from .scrapers import engine
        final = "finished"
        try:
            for award, editions in plan:
                with self._lock:
                    entry = next(a for a in self._state["awards"] if a["award_id"] == award.id)
                    entry["state"] = "running"
                    self._state.update(award_id=award.id, award_name=award.name, editions=entry["editions"], current=None)
                for edition in editions:
                    await asyncio.sleep(0)   # a Stop that arrived between editions lands here: nothing is started
                    collection_id = self._begin(award.id, edition.key, sample, job)
                    self._set(current=edition.key)
                    self._edition(edition.key, state="running")
                    try:
                        recipe = replace(award.recipe, seeds=Seeds(urls=edition.urls))
                        result = await engine.scrape(recipe, sample=SAMPLE_SIZE if sample else None,
                                                     progress=lambda line: self._set(progress=line))
                    except asyncio.CancelledError:
                        self._end(collection_id, "stopped", 0, None, [])
                        self._edition(edition.key, state="stopped")
                        raise
                    except Exception:
                        logger.exception("Collecting %s %s failed", award.id, edition.key)
                        self._end(collection_id, "failed", 0, BROKEN, [])
                        self._edition(edition.key, state="failed", sites=0)
                        continue
                    state, sites, error = self._judge(result)
                    self._end(collection_id, state, sites, error, result.pairs)
                    self._edition(edition.key, state=state, sites=sites, failed_pages=len(result.failed))
                    if sample:
                        self._set(pairs=[{"url": u, "source": s} for u, s in result.pairs[:SAMPLE_SHOWN]])
                self._award_state(award.id, "done")
        except asyncio.CancelledError:
            final = "stopped"
            with self._lock:   # the award being collected and those after it did not finish
                for a in self._state["awards"]:
                    if a["state"] in ("waiting", "running"):
                        a["state"] = "stopped"
        except Exception:
            logger.exception("Collection of %s failed", plan[0][0].id)
            final = "failed"
            self._set(problem=BROKEN)   # not "error": a top-level error means the call failed
        self._set(state=final, current=None)

    @staticmethod
    def _judge(result) -> tuple[str, int, str | None]:
        """(state, unique sites, sentence) for a finished edition. No site is never `complete`."""
        sites = len({page_key(url) for url, _ in result.pairs})
        failed = len(result.failed)
        if sites == 0:
            more = f" {failed} page{'s' if failed != 1 else ''} could not be read." if failed else ""
            return "failed", 0, NO_SITES + more
        if failed:
            return "partial", sites, f"{failed} page{'s' if failed != 1 else ''} could not be read."
        return "complete", sites, None

    @staticmethod
    def _begin(award_id: str, edition_key: str, sample: bool, job: str) -> int:
        with db.get_conn() as conn:
            return conn.execute(
                "INSERT INTO collections (award_id, edition_key, started_at, state, sample, job) "
                "VALUES (?, ?, ?, 'running', ?, ?)", (award_id, edition_key, _now(), int(sample), job)).lastrowid

    @staticmethod
    def _end(collection_id: int, state: str, sites: int, error: str | None, pairs) -> None:
        with db.get_conn() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO collection_sites (collection_id, url, source_url, position) VALUES (?, ?, ?, ?)",
                [(collection_id, url, source, i) for i, (url, source) in enumerate(pairs)])
            conn.execute("UPDATE collections SET state = ?, finished_at = ?, sites = ?, error = ? WHERE id = ?",
                         (state, _now(), sites, error, collection_id))


# ── Past collections ──────────────────────────────────────────────────────────

def _failed_pages(error: str | None) -> int:
    found = re.search(r"(\d+) pages? could not be read", error or "")
    return int(found.group(1)) if found else 0


def past_collections(award_id: str | None = None, limit: int = 20) -> list[dict]:
    """The newest `limit` collections (one click of Collect each), newest first, with their editions.
    `reviewable` lists the edition rows that can be reviewed again (complete or partial, not a sample)."""
    labels: dict[str, dict[str, str]] = {}
    try:
        for award in awards.library().awards:
            labels[award.id] = {e.key: e.label for e in award.editions}
    except awards.AwardError:
        logger.exception("Could not read the award library for labels")
    where, params = ("WHERE award_id = ?", [award_id]) if award_id else ("", [])
    with db.get_conn() as conn:
        rows = conn.execute(f"SELECT * FROM collections {where} ORDER BY id DESC", params).fetchall()
        groups: dict[str, list] = {}
        for row in rows:    # newest first; one job's editions follow each other
            job = row["job"] or f"c{row['id']}"
            if job not in groups and len(groups) == limit:
                break
            groups.setdefault(job, []).append(row)
        out = []
        for job, members in groups.items():
            members.sort(key=lambda r: r["id"])
            reviewable = [r["id"] for r in members if r["state"] in ("complete", "partial") and not r["sample"]]
            keys = set()
            per_award: dict[str, dict] = {}
            for r in members:
                if r["id"] in reviewable:
                    mine = {page_key(x["url"]) for x in conn.execute(
                        "SELECT url FROM collection_sites WHERE collection_id = ?", (r["id"],))}
                    keys |= mine
                    entry = per_award.setdefault(r["award_id"], {"ids": [], "keys": set()})
                    entry["ids"].append(r["id"])
                    entry["keys"] |= mine
            first = members[0]
            out.append({
                "job": job, "award_id": first["award_id"], "award_ids": list(dict.fromkeys(r["award_id"] for r in members)), "date": first["started_at"],
                "sample": bool(first["sample"]), "sites": len(keys), "reviewable": reviewable,
                "by_award": {a: {"ids": v["ids"], "sites": len(v["keys"])} for a, v in per_award.items()},
                "editions": [{"id": r["id"], "award_id": r["award_id"], "key": r["edition_key"],
                              "label": labels.get(r["award_id"], {}).get(r["edition_key"], r["edition_key"]),
                              "state": r["state"], "sites": r["sites"], "failed_pages": _failed_pages(r["error"]),
                              "error": r["error"]} for r in members],
            })
    return out
