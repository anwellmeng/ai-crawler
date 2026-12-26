"""The pipeline's own code, run for one person on a throwaway SQLite file.

Postgres is the truth. A Workspace is filled from the person's rows, is the
database (db.using) while entered, and save() writes back only what changed, so
the rules stay the ones in planning, ingest, runstate and eligibility:

    with store.as_user(user) as conn:
        ws = workspace.open_run(conn, run_id)    # only loading needs conn
    with ws:                                     # no connection held while working
        ...
        with store.as_user(user) as conn:
            ws.save(conn)

Every connection passed in comes from Store.as_user, so row security decides
whose rows these are. No crawler dependency is imported: the web service uses it.

Times are UTC in whole seconds in SQLite, as its datetime('now') writes them.
Page text is loaded only for sites that may still be worked on (unpinned, or
with a refresh request); no stage reads a pinned site's.
"""

from __future__ import annotations

import json
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from uuid import UUID

from .. import db, eligibility, mail, planning, runstate
from ..export import _domain, _split
from ..ingest import ListPlan, _key, store_list

_STAMP = "%Y-%m-%d %H:%M:%S"
_CHUNK_BYTES = 8_000_000  # of JSON in one statement

# name -> Postgres type, in both databases unless said otherwise.
_SITE = {"crawl_status": "text", "markdown": "text", "crawl_error": "text", "crawled_at": "timestamptz",
         "analyze_status": "text", "analyze_error": "text", "author_emails": "text", "rep_emails": "text",
         "check_emails": "text", "contact_links": "text", "page_status": "text", "contact_page_url": "text",
         "email_pages": "text", "rescanned": "boolean", "source_award": "text", "source_url": "text",
         "created_at": "timestamptz", "updated_at": "timestamptz"}
_RESULT = {"created_at": "timestamptz", "crawled_at": "timestamptz", "analyzed_at": "timestamptz",
           "author_emails": "text", "rep_emails": "text", "check_emails": "text", "contact_links": "text",
           "page_status": "text", "contact_page_url": "text", "email_pages": "text",
           "email_sources": "jsonb", "crawl_note": "text", "input_tokens": "integer",
           "output_tokens": "integer"}
_RUN = {"file_name": "text", "name": "text", "state": "text", "started_at": "timestamptz",
        "ended_at": "timestamptz", "input_tokens": "bigint", "output_tokens": "bigint",
        "cost": "numeric", "error": "text"}
_RUN_SITE = {"position": "integer", "result_id": "bigint", "refresh_requested_at": "timestamptz",
             "refresh_error": "text"}
_SOURCE = ("source_url", "source_award", "award_id", "edition", "position")


def _stamp(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(timezone.utc).strftime(_STAMP)


def _from_postgres(row: dict, columns: dict) -> list:
    values = []
    for name, kind in columns.items():
        value = row[name]
        if kind == "timestamptz":
            value = _stamp(value)
        elif kind == "jsonb":
            value = json.dumps(value)
        elif kind == "boolean":
            value = int(value)
        elif kind == "numeric":
            value = float(value)
        values.append(value)
    return values


def _to_postgres(value, kind: str):
    if value is None:
        return None
    if kind == "timestamptz":
        return value + "+00"
    if kind == "boolean":
        return bool(value)
    if kind == "jsonb":
        return json.loads(value)
    if isinstance(value, str):
        return value.replace("\x00", "")  # Postgres text can't hold it
    return value


def _insert(table: str, columns, row) -> str:
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(row))})"


def _chunks(rows: list[dict]) -> Iterator[str]:
    """The rows as JSON arrays, none much larger than _CHUNK_BYTES."""
    part, size = [], 0
    for row in rows:
        text = json.dumps(row)
        if part and size + len(text) > _CHUNK_BYTES:
            yield f"[{','.join(part)}]"
            part, size = [], 0
        part.append(text)
        size += len(text)
    if part:
        yield f"[{','.join(part)}]"


def _send(conn, sql: str, types: dict, rows: list[dict], *, returning: bool = False) -> list[dict]:
    """One statement for many rows: `sql` reads them as {rows}, typed by `types`."""
    shape = ", ".join(f"{name} {kind}" for name, kind in types.items())
    source = f"jsonb_to_recordset(%s::jsonb) AS t({shape})"
    found = []
    for chunk in _chunks(rows):
        cursor = conn.execute(sql.format(rows=source), (chunk,))
        if returning:
            found += cursor.fetchall()
    return found


class Workspace:
    """One person's sites, and perhaps one of their runs, as a SQLite database.

    run_id is the run's number inside it (None without one); run_uuid its id in
    Postgres. A context manager, entered once: inside, it is the database and
    dates are the person's; leaving deletes it.
    """

    def __init__(self, time_zone: str, reuse_days: int, markdown: bool) -> None:
        self._folder = tempfile.TemporaryDirectory(prefix="workspace-")
        self.path = Path(self._folder.name) / "workspace.db"
        self.time_zone, self.reuse_days, self.markdown = time_zone, reuse_days, markdown
        self.run_id: int | None = None
        self.run_uuid: UUID | None = None
        self._contexts: list = []
        self._site_ids: dict[str, int] = {}     # url -> app.sites.id
        self._result_ids: dict[int, int] = {}   # id here -> app.site_results.id
        self._seen = self._empty()              # what Postgres holds, in SQLite's terms
        with db.using(self.path):
            db.init_db()
            db.set_setting("reuse_days", reuse_days)

    @property
    def site_ids(self) -> dict[str, int]:
        """url -> app.sites.id of the sites stored in Postgres."""
        return dict(self._site_ids)

    def __enter__(self) -> Workspace:
        self._contexts = [db.using(self.path), runstate.in_time_zone(self.time_zone)]
        for context in self._contexts:
            context.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        for context in reversed(self._contexts):
            context.__exit__(None, None, None)
        self._folder.cleanup()

    @staticmethod
    def _empty() -> dict:
        return {"sites": {}, "results": set(), "run": None, "run_sites": {}, "sources": set(),
                "exclusions": {}, "domains": {}}

    def _read(self) -> dict:
        """What the database holds now, in the shape of _seen."""
        now = self._empty()
        with db.using(self.path), db.get_conn() as conn:
            for row in conn.execute(f"SELECT url, {', '.join(_SITE)} FROM authors ORDER BY rowid"):
                values = dict(row)
                url = values.pop("url")
                if values["markdown"] is not None:  # compared, not kept twice
                    values["markdown"] = hash(values["markdown"])
                now["sites"][url] = values
            now["results"] = {r[0] for r in conn.execute("SELECT id FROM site_results")}
            now["domains"] = {r["domain"]: (r["problem"], r["checked_at"]) for r in conn.execute(
                "SELECT domain, problem, checked_at FROM domain_checks")}
            if self.run_id is None:
                return now
            run = conn.execute(f"SELECT {', '.join(_RUN)} FROM runs WHERE id = ?", (self.run_id,)).fetchone()
            now["run"] = dict(run)
            now["run_sites"] = {r["url"]: {c: r[c] for c in _RUN_SITE} for r in conn.execute(
                "SELECT * FROM run_sites WHERE run_id = ?", (self.run_id,))}
            now["sources"] = {(r["url"], *(r[c] for c in _SOURCE)) for r in conn.execute(
                "SELECT * FROM run_sources WHERE run_id = ?", (self.run_id,))}
            now["exclusions"] = dict(conn.execute(
                "SELECT address, excluded_at FROM run_exclusions WHERE run_id = ?", (self.run_id,)).fetchall())
        return now

    # ── Loading ───────────────────────────────────────────────────────────────

    def _fill(self, conn, sites: list[dict]) -> None:
        """The sites, every result of theirs and the person's domain checks."""
        ids = [s["id"] for s in sites]
        results = conn.execute("SELECT * FROM app.site_results WHERE site_id = ANY(%s) ORDER BY id",
                               (ids,)).fetchall() if ids else []
        domains = conn.execute("SELECT domain, problem, checked_at FROM app.domain_checks").fetchall()
        urls = {s["id"]: s["url"] for s in sites}
        self._site_ids = {s["url"]: s["id"] for s in sites}
        self._result_ids = {r["id"]: r["id"] for r in results}
        with db.using(self.path), db.get_conn() as local:
            columns = ("url", "batch_id", *_SITE)
            local.executemany(_insert("authors", columns, columns),
                              [[s["url"], 0, *_from_postgres(s, _SITE)]
                               for s in sorted(sites, key=lambda s: s["id"])])  # oldest first, as ingest matches
            columns = ("id", "url", "legacy", *_RESULT)
            local.executemany(_insert("site_results", columns, columns),
                              [[r["id"], urls[r["site_id"]], 0, *_from_postgres(r, _RESULT)] for r in results])
            local.executemany("INSERT INTO domain_checks (domain, problem, checked_at) VALUES (?, ?, ?)",
                              [(d["domain"], d["problem"], _stamp(d["checked_at"])) for d in domains])

    # ── Saving ────────────────────────────────────────────────────────────────

    def save(self, conn) -> UUID | None:
        """Write what changed since loading or the last save, and return the run's
        id. Only changed columns are written, results are only added and no site
        is deleted, so what others saved meanwhile stays. conn's transaction must
        then commit: if it doesn't, throw this workspace away."""
        now, before = self._read(), self._seen
        if self.run_id is not None:
            self._save_run(conn, now["run"], before["run"])
        self._save_sites(conn, now["sites"], before["sites"])
        self._save_results(conn, now["results"] - before["results"])
        if self.run_id is not None:
            self._save_run_sites(conn, now, before)
        changed = [{"domain": d, "problem": v[0], "checked_at": _to_postgres(v[1], "timestamptz")}
                   for d, v in now["domains"].items() if before["domains"].get(d) != v]
        _send(conn, "INSERT INTO app.domain_checks (owner_id, domain, problem, checked_at) "
                    "SELECT app.current_user_id(), domain, problem, checked_at FROM {rows} "
                    "ON CONFLICT (owner_id, domain) DO UPDATE SET problem = excluded.problem, "
                    "checked_at = excluded.checked_at",
              {"domain": "text", "problem": "text", "checked_at": "timestamptz"}, changed)
        self._seen = now
        return self.run_uuid

    def _save_run(self, conn, run: dict, before: dict | None) -> None:
        if before is None:
            columns = [c for c in _RUN if not (c == "started_at" and run["state"] == "new")]
            self.run_uuid = conn.execute(
                f"INSERT INTO app.runs (owner_id, {', '.join(columns)}) "
                f"VALUES (app.current_user_id(), {', '.join(['%s'] * len(columns))}) RETURNING id",
                [_to_postgres(run[c], _RUN[c]) for c in columns]).fetchone()["id"]
            return
        changed = [c for c in _RUN if run[c] != before[c]]
        if changed:
            conn.execute(f"UPDATE app.runs SET {', '.join(c + ' = %s' for c in changed)} WHERE id = %s",
                         [*(_to_postgres(run[c], _RUN[c]) for c in changed), self.run_uuid])

    def _markdown(self, urls: list[str]) -> dict[str, str]:
        with db.using(self.path), db.get_conn() as conn:
            return {url: conn.execute("SELECT markdown FROM authors WHERE url = ?", (url,)).fetchone()[0]
                    for url in urls}

    def _save_sites(self, conn, sites: dict, before: dict) -> None:
        new, changed = [], {}
        for url, values in sites.items():
            if url not in self._site_ids:
                new.append(url)
                continue
            old = before[url]
            columns = tuple(c for c in _SITE if values[c] != old[c] and (self.markdown or c != "markdown"))
            if columns:
                changed.setdefault(columns, []).append(url)
        text = self._markdown([u for u, v in sites.items() if self.markdown and v["markdown"] is not None
                               and (u not in before or v["markdown"] != before[u]["markdown"])])

        def value(url, column):
            raw = text.get(url) if column == "markdown" else sites[url][column]
            return _to_postgres(raw, _SITE[column])

        for columns, urls in changed.items():
            sets = ", ".join(f"{c} = t.{c}" for c in columns)
            _send(conn, f"UPDATE app.sites AS s SET {sets} FROM {{rows}} "
                        "WHERE s.owner_id = app.current_user_id() AND s.id = t.id",
                  {"id": "bigint", **{c: _SITE[c] for c in columns}},
                  [{"id": self._site_ids[u], **{c: value(u, c) for c in columns}} for u in urls])
        if not new:
            return
        keys = {_key(url): url for url in new}
        names = ", ".join(_SITE)
        # Another job may have added the site meanwhile: theirs stays, and only
        # where the list got it from is updated, as ingest does.
        made = _send(
            conn,
            f"INSERT INTO app.sites AS s (owner_id, page_key, url, {names}) "
            f"SELECT app.current_user_id(), page_key, url, {names} FROM {{rows}} "
            "ON CONFLICT (owner_id, page_key) DO UPDATE SET source_url = coalesce(excluded.source_url, s.source_url), "
            "source_award = CASE WHEN excluded.source_url IS NULL AND s.source_url IS NOT NULL "
            "THEN s.source_award ELSE excluded.source_award END, updated_at = excluded.updated_at "
            "RETURNING id, page_key",
            {"page_key": "text", "url": "text", **_SITE},
            [{"page_key": key, "url": url, **{c: value(url, c) for c in _SITE}} for key, url in keys.items()],
            returning=True)
        for row in made:
            self._site_ids[keys[row["page_key"]]] = row["id"]

    def _save_results(self, conn, new: set[int]) -> None:
        if not new:
            return
        with db.using(self.path), db.get_conn() as local:
            rows = [local.execute("SELECT * FROM site_results WHERE id = ?", (i,)).fetchone() for i in sorted(new)]
        names = ", ".join(_RESULT)
        made = _send(
            conn,
            f"INSERT INTO app.site_results (owner_id, site_id, {names}) "
            f"SELECT app.current_user_id(), site_id, {names} FROM {{rows}} ORDER BY local_id "
            "RETURNING id, site_id",
            {"local_id": "bigint", "site_id": "bigint", **_RESULT},
            [{"local_id": r["id"], "site_id": self._site_ids[r["url"]],
              **{c: _to_postgres(r[c], kind) for c, kind in _RESULT.items()},
              "email_sources": json.loads(r["email_sources"] or "{}")} for r in rows],
            returning=True)
        ids: dict[int, list[int]] = {}
        for row in sorted(made, key=lambda row: row["id"]):
            ids.setdefault(row["site_id"], []).append(row["id"])
        for r in rows:  # ids were given in the order sent
            self._result_ids[r["id"]] = ids[self._site_ids[r["url"]]].pop(0)

    def _save_run_sites(self, conn, now: dict, before: dict) -> None:
        run = str(self.run_uuid)

        def pin(url, column):
            value = now["run_sites"][url][column]
            if column == "result_id" and value is not None:
                return self._result_ids[value]
            return _to_postgres(value, _RUN_SITE[column])

        new, changed = [], {}
        for url, values in now["run_sites"].items():
            old = before["run_sites"].get(url)
            if old is None:
                new.append(url)
            elif old != values:
                changed.setdefault(tuple(c for c in _RUN_SITE if values[c] != old[c]), []).append(url)
        names = ", ".join(_RUN_SITE)
        _send(conn, f"INSERT INTO app.run_sites (owner_id, run_id, site_id, {names}) "
                    f"SELECT app.current_user_id(), run_id, site_id, {names} FROM {{rows}} "
                    "ON CONFLICT DO NOTHING",
              {"run_id": "uuid", "site_id": "bigint", **_RUN_SITE},
              [{"run_id": run, "site_id": self._site_ids[u], **{c: pin(u, c) for c in _RUN_SITE}} for u in new])
        for columns, urls in changed.items():
            sets = ", ".join(f"{c} = t.{c}" for c in columns)
            _send(conn, f"UPDATE app.run_sites AS s SET {sets} FROM {{rows}} "
                        "WHERE s.owner_id = app.current_user_id() AND s.run_id = t.run_id AND s.site_id = t.site_id",
                  {"run_id": "uuid", "site_id": "bigint", **{c: _RUN_SITE[c] for c in columns}},
                  [{"run_id": run, "site_id": self._site_ids[u], **{c: pin(u, c) for c in columns}}
                   for u in urls])
        names = ", ".join(_SOURCE)
        _send(conn, f"INSERT INTO app.run_sources (owner_id, run_id, site_id, {names}) "
                    f"SELECT app.current_user_id(), run_id, site_id, {names} FROM {{rows}} ON CONFLICT DO NOTHING",
              {"run_id": "uuid", "site_id": "bigint", **{c: "text" for c in _SOURCE}, "position": "integer"},
              [{"run_id": run, "site_id": self._site_ids[s[0]], **dict(zip(_SOURCE, s[1:]))}
               for s in sorted(now["sources"] - before["sources"])])
        added = [{"run_id": run, "address": a, "excluded_at": _to_postgres(when, "timestamptz")}
                 for a, when in now["exclusions"].items() if before["exclusions"].get(a) != when]
        _send(conn, "INSERT INTO app.run_exclusions (owner_id, run_id, address, excluded_at) "
                    "SELECT app.current_user_id(), run_id, address, excluded_at FROM {rows} "
                    "ON CONFLICT (owner_id, run_id, address) DO UPDATE SET excluded_at = excluded.excluded_at",
              {"run_id": "uuid", "address": "text", "excluded_at": "timestamptz"}, added)
        removed = sorted(set(before["exclusions"]) - set(now["exclusions"]))
        if removed:
            conn.execute("DELETE FROM app.run_exclusions WHERE run_id = %s AND address = ANY(%s)",
                         (self.run_uuid, removed))


# ── Opening ───────────────────────────────────────────────────────────────────

def _settings(row: dict | None) -> tuple[str, int]:
    """(time zone, reuse days), with the defaults the API shows."""
    row = row or {}
    return row.get("time_zone") or "UTC", row.get("reuse_days") or planning.DEFAULT_REUSE_DAYS


def open_run(conn, run_id: UUID, *, markdown: bool = True, only: list[int] | None = None) -> Workspace:
    """A run of the person's, with its sites. conn is only used here. LookupError
    if they have no such run. markdown=False leaves page text out, for screens;
    such a workspace never writes any. only: app.sites ids to take, for a job that
    works on part of a run; the run's other sites are then not in it at all."""
    run = conn.execute(
        f"SELECT {', '.join('r.' + c for c in _RUN)}, r.created_at, s.time_zone, s.reuse_days "
        "FROM app.runs r LEFT JOIN app.user_settings s ON s.owner_id = r.owner_id WHERE r.id = %s",
        (run_id,)).fetchone()
    if run is None:
        raise LookupError("no such run")
    columns = ", ".join(f"s.{c}" for c in _SITE if c != "markdown")
    sites = conn.execute(
        f"""SELECT s.id, s.url, {columns},
                   CASE WHEN %s AND (rs.result_id IS NULL OR rs.refresh_requested_at IS NOT NULL)
                        THEN s.markdown END AS markdown,
                   {', '.join('rs.' + c for c in _RUN_SITE)}
            FROM app.run_sites rs JOIN app.sites s ON s.owner_id = rs.owner_id AND s.id = rs.site_id
            WHERE rs.run_id = %s AND (%s::bigint[] IS NULL OR rs.site_id = ANY(%s::bigint[]))
            ORDER BY rs.position""", (markdown, run_id, only, only)).fetchall()
    sources = conn.execute(f"SELECT site_id, {', '.join(_SOURCE)} FROM app.run_sources WHERE run_id = %s",
                           (run_id,)).fetchall()
    exclusions = conn.execute("SELECT address, excluded_at FROM app.run_exclusions WHERE run_id = %s",
                              (run_id,)).fetchall()
    ws = Workspace(*_settings(run), markdown)
    ws._fill(conn, sites)
    ws.run_id, ws.run_uuid = 1, run_id
    urls = {s["id"]: s["url"] for s in sites}
    values = _from_postgres({**run, "started_at": run["started_at"] or run["created_at"]}, _RUN)
    with db.using(ws.path), db.get_conn() as local:
        columns = ("id", *_RUN)
        local.execute(_insert("runs", columns, columns), [ws.run_id, *values])
        columns = ("run_id", "url", *_RUN_SITE)
        local.executemany(_insert("run_sites", columns, columns),
                          [[ws.run_id, s["url"], *_from_postgres(s, _RUN_SITE)] for s in sites])
        columns = ("run_id", "url", *_SOURCE)
        local.executemany(_insert("run_sources", columns, columns),
                          [[ws.run_id, urls[s["site_id"]], *(s[c] for c in _SOURCE)] for s in sources
                           if s["site_id"] in urls])
        local.executemany("INSERT INTO run_exclusions (run_id, address, excluded_at) VALUES (?, ?, ?)",
                          [(ws.run_id, e["address"], _stamp(e["excluded_at"])) for e in exclusions])
    ws._seen = ws._read()
    return ws


def open_plan(conn, plan: ListPlan) -> Workspace:
    """The person's stored sites that a list names, without page text. conn is only
    used here."""
    settings = conn.execute("SELECT time_zone, reuse_days FROM app.user_settings").fetchone()
    columns = ", ".join(c for c in _SITE if c != "markdown")
    sites = conn.execute(f"SELECT id, url, {columns}, NULL AS markdown FROM app.sites WHERE page_key = ANY(%s)",
                         ([p.key for p in plan.sites],)).fetchall()
    ws = Workspace(*_settings(settings), markdown=False)
    ws._fill(conn, sites)
    ws._seen = ws._read()
    return ws


# ── What the service asks ─────────────────────────────────────────────────────

def classify(conn, plan: ListPlan) -> planning.Review:
    """planning.classify for this person, with their reuse age and calendar."""
    with open_plan(conn, plan):
        return planning.classify(plan, planning.reuse_days())


@contextmanager
def _scratch() -> Iterator[None]:
    with tempfile.TemporaryDirectory(prefix="workspace-") as folder, db.using(Path(folder) / "scratch.db"):
        db.init_db()
        yield


@contextmanager
def open_collections(conn, *, awards: list[str] | None = None, ids: list[int] | None = None,
                     pairs: bool = False) -> Iterator[None]:
    """The person's collections as the desktop's database holds them, for
    awards.history, attempts and review_ids and ingest.plan_from_collections.
    awards, ids: only these. pairs: with the sites found, needed for a plan.

    Waiting editions aren't in it, nor stopped ones that never started: the
    desktop has no row for those, so they aren't an attempt at the edition."""
    rows = conn.execute(
        "SELECT id, award_id, edition_key, job, started_at, finished_at, state, sample, sites, error "
        "FROM app.collections WHERE state != 'waiting' AND NOT (state = 'stopped' AND started_at IS NULL) "
        "AND (%s::text[] IS NULL OR award_id = ANY(%s::text[])) "
        "AND (%s::bigint[] IS NULL OR id = ANY(%s::bigint[])) ORDER BY id",
        (awards, awards, ids, ids)).fetchall()
    found = conn.execute(
        "SELECT collection_id, url, source_url, position FROM app.collection_sites "
        "WHERE collection_id = ANY(%s::bigint[]) ORDER BY collection_id, position",
        ([r["id"] for r in rows],)).fetchall() if pairs else []

    def when(moment: datetime | None) -> str | None:  # as collect._now writes it
        return None if moment is None else moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    with _scratch():
        with db.get_conn() as local:
            local.executemany(
                "INSERT INTO collections (id, award_id, edition_key, job, started_at, finished_at, state, sample, "
                "sites, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(r["id"], r["award_id"], r["edition_key"], str(r["job"]), when(r["started_at"]),
                  when(r["finished_at"]), r["state"], int(r["sample"]), r["sites"], r["error"]) for r in rows])
            local.executemany(
                "INSERT OR IGNORE INTO collection_sites (collection_id, url, source_url, position) "
                "VALUES (?, ?, ?, ?)",
                [(s["collection_id"], s["url"], s["source_url"], s["position"]) for s in found])
        yield


def estimate(conn, review: planning.Review, refresh) -> dict:
    """planning.estimate from the person's own latest analyses."""
    rows = conn.execute(
        "SELECT input_tokens, output_tokens FROM app.site_results "
        "WHERE input_tokens IS NOT NULL AND output_tokens IS NOT NULL ORDER BY id DESC LIMIT %s",
        (planning.ESTIMATE_SNAPSHOTS,)).fetchall()
    with _scratch():
        with db.get_conn() as local:
            local.executemany("INSERT INTO site_results (url, input_tokens, output_tokens) VALUES ('', ?, ?)",
                              [(r["input_tokens"], r["output_tokens"]) for r in reversed(rows)])
        return planning.estimate(review, refresh)


def create_run(conn, plan: ListPlan, *, name: str | None = None, kinds: dict[str, str] | None = None,
               refresh=()) -> UUID:
    """A new run of a list, stored and reviewed as the app does it: `kinds`
    (page_key -> kind, from classify) and `refresh`, the urls of the outdated
    sites to fetch again (see runstate.apply_review)."""
    with open_plan(conn, plan) as ws:
        ws.run_id = db.create_run(plan.file_name)
        db.update_run(ws.run_id, state="new", name=name)
        store_list(plan, run_id=ws.run_id)
        if kinds is not None:
            runstate.apply_review(ws.run_id, kinds, refresh)
        return ws.save(conn)


# A mailing list gives the address as it is, and a spreadsheet would take one of
# these as the start of a formula.
_NOT_FOR_A_SHEET = ("+", "-", "'")


def _rows(run_id: int) -> list[dict]:
    """runstate.run_rows, with such addresses among those to check by hand."""
    rows = runstate.run_rows(run_id)
    for row in rows:
        check = _split(row["check_emails"])
        for column in ("author_emails", "rep_emails"):
            found = _split(row[column])
            odd = [a for a in found if a.startswith(_NOT_FOR_A_SHEET)]
            if odd:  # else NULL ("never analysed") stays apart from ""
                row[column] = "; ".join(a for a in found if a not in odd)
                check += [a for a in odd if a not in check]
                row["check_emails"] = "; ".join(check)
    return rows


def _sendable(run_id: int, entries) -> list[str]:
    if entries is None:  # the do-not-email list wasn't read: that is not an empty one
        raise TypeError("entries is needed")
    return eligibility._sendable(_rows(run_id), entries)


def _domains(run_id: int, entries) -> set[str]:
    return {_domain(a) for a in _sendable(run_id, entries)} - {""}


def addresses(ws: Workspace, *, entries) -> set[str]:
    """Those the entered workspace's run could send to, lower case."""
    return {a.lower() for a in _sendable(ws.run_id, entries)}


def evaluate_open(ws: Workspace, *, entries, history, answers=None) -> eligibility.Evaluation:
    """eligibility.evaluate on a workspace that is entered; no connection needed.
    No DNS here: a domain never checked counts as one that could not be, so
    nothing on it can be sent until it has been. answers: domain -> problem ('' takes
    mail) looked up since the workspace was filled."""
    with db.get_conn() as local:
        known = dict(local.execute("SELECT domain, problem FROM domain_checks").fetchall())
    known.update(answers or {})
    problems = {d: p for d, p in known.items() if p}
    problems.update({d: mail._UNCHECKED for d in _domains(ws.run_id, entries) - set(known)})
    result = eligibility.evaluate(ws.run_id, entries=entries, problems=problems, history=history,
                                  exclusions=eligibility.exclusions(ws.run_id), rows=_rows(ws.run_id))
    result.run_id = ws.run_uuid
    return result


def unknown_domains(ws: Workspace, *, entries) -> set[str]:
    """The domains there is no answer for: never checked, or not answered a
    while ago. Look them up (mail.check_domains), then store_domain_checks."""
    with db.get_conn() as local:
        known = {r[0] for r in local.execute(
            "SELECT domain FROM domain_checks WHERE NOT (problem = ? AND checked_at <= datetime('now', ?))",
            (mail._UNCHECKED, f"-{mail.RETRY_UNANSWERED_MINUTES} minutes"))}
    return _domains(ws.run_id, entries) - known


def evaluate(conn, run_id: UUID, *, entries, history) -> eligibility.Evaluation:
    """evaluate_open on the person's stored results."""
    with open_run(conn, run_id, markdown=False) as ws:
        return evaluate_open(ws, entries=entries, history=history)


def domains_to_check(conn, run_id: UUID, *, entries) -> set[str]:
    """unknown_domains of the person's run."""
    with open_run(conn, run_id, markdown=False) as ws:
        return unknown_domains(ws, entries=entries)


def store_domain_checks(conn, checked: set[str], problems: dict[str, str]) -> None:
    """Remember the answers for `checked`, as mail.store_problems does."""
    _send(conn, "INSERT INTO app.domain_checks (owner_id, domain, problem) "
                "SELECT app.current_user_id(), domain, problem FROM {rows} "
                "ON CONFLICT (owner_id, domain) DO UPDATE SET problem = excluded.problem, checked_at = now()",
          {"domain": "text", "problem": "text"},
          [{"domain": d, "problem": problems.get(d, "")} for d in sorted(checked)])
