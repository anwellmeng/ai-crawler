"""What an attempt's container is given and what it may report (web/internal.py).

The service decides what is stored. A crawl container opens strangers' pages and
is not trusted: it may say, for the sites of its own attempt and only once each,
what a crawl produces (status, page text, error). An analyze container reports
only analyses, of sites whose paid request was recorded first. A collect
container (the crawl image too) reports, for an edition it began, the author
websites it found; the service decides which are kept and what state the edition
is in. Sites and editions are named by their place in the attempt's list, so
nothing else can be named at all. A discover container (the crawl image again)
saves the pages it reads and reports a question or what it found, all of it
bounded here; the service names the question, checks the recipe as any award
file is checked and decides whether it is ready.

Writes go through jobs.as_attempt, a few statements each, so the lock every job
shares is not held for long. No crawler dependency is imported.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from .. import awards, collect
from ..config import HOSTED_MARKDOWN_LIMIT
from ..diagnostics import redact
from ..emails import page_marker, split_pages
from ..utils import clean_url, is_blocked_url, page_key, site
from . import adding, asking
from .jobs import Jobs, Refused
from .workspace import _send

PAGE_SITES = 100               # sites in one reply of pages()
PAGE_BYTES = 4_000_000         # of page text in one reply, unless one site is larger
MARKDOWN_LIMIT = HOSTED_MARKDOWN_LIMIT
RESULTS_LIMIT = 100            # items in one report
_ERROR = 2_000
_PHASES = ("crawl", "analyze", "rescan")

MAX_PAIRS = 20_000             # (author site, page it was found on) kept of one edition
MAX_ADDRESS = 2_000            # bytes: longer doesn't fit a run's database index
LIMITED = "Stopped at the limit for one edition."


class Invalid(ValueError):
    """A report that isn't one this attempt may make."""


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    n: int = Field(ge=0)


class Crawled(_Item):
    status: Literal["crawled", "failed"]
    markdown: str | None = None
    error: str | None = None


class Rescanned(_Item):
    url: str | None = Field(None, max_length=2_000)  # the new page, where it ended up
    markdown: str | None = None
    problem: str | None = None


class Analyzed(_Item):
    status: Literal["done", "failed", "skipped"]
    error: str | None = None
    page_status: Literal["ok", "blocked", "error_page", "parked", "contact_page_missing"] = "ok"
    contact_page_url: str = Field("", max_length=2_000)
    author: list[str] = Field([], max_length=200)
    rep: list[str] = Field([], max_length=200)
    check: list[str] = Field([], max_length=200)
    contact_links: list[str] = Field([], max_length=200)
    email_pages: list[str] = Field([], max_length=200)
    email_sources: dict[str, str] = Field({}, max_length=600)
    input_tokens: int = Field(0, ge=0, le=10_000_000)
    output_tokens: int = Field(0, ge=0, le=10_000_000)
    billed_unknown: bool = False  # no reply, and a try may have been billed


class Probe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int
    input_tokens: int = Field(0, ge=0, le=10_000_000)
    output_tokens: int = Field(0, ge=0, le=10_000_000)
    billed_unknown: bool = False


_MODELS = {"crawl": Crawled, "analyze": Analyzed, "rescan": Rescanned}


def _attempt(conn, attempt_id: UUID) -> dict:
    return conn.execute("SELECT a.phase, a.todo, a.job_id, j.run_id, k.state AS key_state FROM app.attempts a "
                        "JOIN app.jobs j ON j.owner_id = a.owner_id AND j.id = a.job_id "
                        "LEFT JOIN app.key_refs k ON k.owner_id = a.owner_id WHERE a.id = %s", (attempt_id,)).fetchone()


def _text(text: str | None, limit: int = _ERROR) -> str | None:
    """Text Postgres and JSON both accept, no longer than limit."""
    if text is None:
        return None
    return text[:limit].replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _site_of(attempt: dict, n: int) -> int:
    if not 0 <= n < len(attempt["todo"]):
        raise Invalid("not a site of this attempt")
    return attempt["todo"][n]


# ── What the worker is given ──────────────────────────────────────────────────

def pages(jobs: Jobs, attempt_id: UUID, token: str, generation: int, after: int) -> dict:
    """The attempt's sites from place `after` that still need its phase, and where
    to ask from next (None at the end)."""
    with jobs.reading(attempt_id, token, generation) as conn:
        attempt = _attempt(conn, attempt_id)
        phase, todo = attempt["phase"], attempt["todo"]
        if phase not in _PHASES:
            raise Invalid("this attempt has no websites")
        ids = todo[after:after + PAGE_SITES]
        wanted = {"crawl": "crawl_status = 'pending'",
                  "analyze": "crawl_status = 'crawled' AND analyze_status = 'pending'",
                  "rescan": "crawl_status = 'crawled' AND analyze_status = 'done' AND NOT rescanned "
                            "AND page_status = 'contact_page_missing'"}[phase]
        text = "0" if phase == "crawl" else "octet_length(coalesce(markdown, ''))"
        sizes = {r["id"]: r["size"] for r in conn.execute(
            f"SELECT id, {text} AS size FROM app.sites WHERE id = ANY(%s::bigint[]) AND {wanted}", (ids,))}
        taken, size, end = [], 0, after + len(ids)
        for n, site_id in enumerate(ids, after):
            if site_id not in sizes:
                continue
            if taken and size + sizes[site_id] > PAGE_BYTES:
                end = n
                break
            taken.append((n, site_id))
            size += sizes[site_id]
        columns = {"crawl": "url", "analyze": "url, markdown",
                   "rescan": "url, markdown, crawl_error, contact_page_url"}[phase]
        rows = {r["id"]: r for r in conn.execute(
            f"SELECT id, {columns} FROM app.sites WHERE id = ANY(%s::bigint[])", ([i for _, i in taken],))}
    sites = [{"n": n, **{k: v for k, v in rows[site_id].items() if k != "id"}} for n, site_id in taken]
    return {"sites": sites, "next": end if end < len(todo) else None}


# ── Before a paid request ─────────────────────────────────────────────────────

def sending(jobs: Jobs, attempt_id: UUID, token: str, generation: int,
            sites: list[dict], probes: int = 0) -> dict:
    """Record that requests are about to leave: sites is [{"n", "tries"}], probes
    the number of test requests. Only what is in "allowed" (and as many probes as
    there are ids) may be sent; committed before this returns."""
    with jobs.as_attempt(attempt_id, token, generation) as conn:
        attempt = _attempt(conn, attempt_id)
        if attempt["phase"] != "analyze":
            raise Invalid("this attempt sends nothing")
        if jobs.must_stop(conn, attempt_id) or attempt["key_state"] != "active":
            return {"stop": True, "allowed": [], "probes": []}
        asked = {_site_of(attempt, s["n"]): (s["n"], s["tries"]) for s in sites}
        ids = (attempt["run_id"], attempt["job_id"], attempt_id)
        made = conn.execute(
            "INSERT INTO app.paid_calls AS c (owner_id, run_id, job_id, attempt_id, site_id, tries) "
            "SELECT app.current_user_id(), %s, %s, %s, s.id, t.tries "
            "FROM unnest(%s::bigint[], %s::integer[]) AS t(id, tries) JOIN app.sites s ON s.id = t.id "
            "AND s.crawl_status = 'crawled' AND s.analyze_status = 'pending' "
            "ON CONFLICT (owner_id, attempt_id, site_id) DO UPDATE SET tries = greatest(c.tries, excluded.tries) "
            "WHERE c.state = 'sending' RETURNING site_id",
            (*ids, list(asked), [tries for _, tries in asked.values()])).fetchall() if asked else []
        numbers = [conn.execute(
            "INSERT INTO app.paid_calls (owner_id, run_id, job_id, attempt_id) "
            "VALUES (app.current_user_id(), %s, %s, %s) RETURNING id", ids).fetchone()["id"]
            for _ in range(probes)]
    return {"stop": False, "allowed": sorted(asked[r["site_id"]][0] for r in made), "probes": numbers}


# ── What the worker reports ───────────────────────────────────────────────────

def results(jobs: Jobs, attempt_id: UUID, token: str, generation: int, items: list[dict],
            released: list[int] = (), probes: list[Probe] = ()) -> dict:
    """Store what the attempt may report. A site already stored is left as it is,
    so sending a report again changes nothing. released: sites whose every try
    Anthropic refused, which go back to waiting."""
    with jobs.as_attempt(attempt_id, token, generation) as conn:
        attempt = _attempt(conn, attempt_id)
        phase = attempt["phase"]
        if phase not in _PHASES:
            raise Invalid("this attempt has no websites")
        if phase != "analyze" and (released or probes):
            raise Invalid("only an analysis has paid requests")
        try:
            parsed = [_MODELS[phase].model_validate(item, strict=True) for item in items]
        except ValueError:
            raise Invalid("not a result of this attempt's phase") from None
        by_site = {_site_of(attempt, item.n): item for item in parsed}
        saved = {"crawl": _crawled, "analyze": _analyzed, "rescan": _rescanned}[phase](conn, attempt_id, by_site)
        if phase == "analyze":
            _close_calls(conn, attempt_id, by_site, [_site_of(attempt, n) for n in released], probes)
            jobs.count_tokens(conn, attempt["run_id"])
        if saved:
            conn.execute("UPDATE app.attempts SET finished_sites = finished_sites + %s WHERE id = %s",
                         (len(saved), attempt_id))
        woke = jobs.release(conn, attempt["job_id"], saved)
        stop = jobs.must_stop(conn, attempt_id)
    if woke:
        jobs.wake()
    return {"stop": stop}


def _crawled(conn, attempt_id: UUID, by_site: dict[int, Crawled]) -> list[int]:
    good, bad = [], []
    for site_id, item in by_site.items():
        text = _text(item.markdown, MARKDOWN_LIMIT)
        if item.status == "crawled" and text:
            good.append({"id": site_id, "markdown": text, "error": _text(item.error)})
        else:
            bad.append({"id": site_id, "error": _text(item.error) or "No successful pages returned"})
    # As crawl._mark_crawled and _mark_crawl_failed; only a site still waiting.
    made = _send(conn, "UPDATE app.sites s SET crawl_status = 'crawled', markdown = t.markdown, "
                       "crawl_error = t.error, analyze_status = 'pending', analyze_error = NULL, rescanned = false, "
                       "crawled_at = date_trunc('second', now()), updated_at = date_trunc('second', now()) "
                       "FROM {rows} WHERE s.id = t.id AND s.crawl_status = 'pending' RETURNING s.id",
                 {"id": "bigint", "markdown": "text", "error": "text"}, good, returning=True)
    made += _send(conn, "UPDATE app.sites s SET crawl_status = 'failed', crawl_error = t.error, "
                        "updated_at = date_trunc('second', now()) FROM {rows} "
                        "WHERE s.id = t.id AND s.crawl_status = 'pending' RETURNING s.id",
                  {"id": "bigint", "error": "text"}, bad, returning=True)
    return [r["id"] for r in made]


def _without_problems_for(crawl_error: str, link: str) -> str | None:
    """As crawl._without_problems_for, which needs the browser's imports."""
    keep = []
    for entry in crawl_error.split("; "):
        try:
            if entry and page_key(entry.rsplit(": ", 1)[-1]) != page_key(link):
                keep.append(entry)
        except ValueError:
            keep.append(entry)
    return "; ".join(keep) or None


def _rescanned(conn, attempt_id: UUID, by_site: dict[int, Rescanned]) -> list[int]:
    """As crawl._mark_rescanned. The link is the one stored, never the worker's."""
    rows = conn.execute(
        "SELECT id, url, markdown, crawl_error, contact_page_url FROM app.sites "
        "WHERE id = ANY(%s::bigint[]) AND crawl_status = 'crawled' AND analyze_status = 'done' AND NOT rescanned "
        "AND page_status = 'contact_page_missing' FOR UPDATE", (list(by_site),)).fetchall()
    changed, gained = [], []
    for row in rows:
        item, markdown = by_site[row["id"]], row["markdown"] or ""
        error = row["crawl_error"] or ""
        link = (row["contact_page_url"] or "").strip()
        text = _text(item.markdown, max(MARKDOWN_LIMIT - len(markdown), 0))
        try:
            stored = [row["url"], *(u for u, _ in split_pages(markdown))]
            new = (text and item.url and not any(c in item.url for c in "\r\n>")
                   and site(item.url) in {site(u) for u in stored}
                   and page_key(item.url) not in {page_key(u) for u in stored})
        except ValueError:
            new = False
        if new:
            gained.append({"id": row["id"], "markdown": markdown + "\n\n" + page_marker(item.url) + text,
                           "error": _without_problems_for(error, link)})
            continue
        problem = _text(item.problem)
        if problem and problem not in error:
            error = f"{error}; {problem}" if error else problem
        changed.append({"id": row["id"], "error": error or None})
    _send(conn, "UPDATE app.sites s SET markdown = t.markdown, crawl_error = t.error, analyze_status = 'pending', "
                "analyze_error = NULL, rescanned = true, updated_at = date_trunc('second', now()) "
                "FROM {rows} WHERE s.id = t.id", {"id": "bigint", "markdown": "text", "error": "text"}, gained)
    _send(conn, "UPDATE app.sites s SET crawl_error = t.error, rescanned = true, "
                "updated_at = date_trunc('second', now()) FROM {rows} WHERE s.id = t.id",
          {"id": "bigint", "error": "text"}, changed)
    return [r["id"] for r in rows]


_LISTS = ("author", "rep", "check", "contact_links", "email_pages")
_COLUMNS = {"author": "author_emails", "rep": "rep_emails", "check": "check_emails"}


def _analyzed(conn, attempt_id: UUID, by_site: dict[int, Analyzed]) -> list[int]:
    """As analyze._mark_done, _mark_failed and _mark_skipped; only a site still
    waiting, and a result only where its request was recorded."""
    done, other = [], []
    for site_id, item in by_site.items():
        if item.status == "done":
            lists = {name: "; ".join(_text(v, 2_000) for v in getattr(item, name)) for name in _LISTS}
            done.append({"id": site_id, **{_COLUMNS.get(k, k): v for k, v in lists.items()},
                         "page_status": item.page_status, "contact_page_url": _text(item.contact_page_url),
                         "email_sources": {_text(k, 320): _text(v) for k, v in item.email_sources.items()},
                         "input_tokens": item.input_tokens, "output_tokens": item.output_tokens})
        else:
            other.append({"id": site_id, "status": item.status, "unknown": item.billed_unknown,
                          "error": redact(_text(item.error))[:500] or None})
    names = ("author_emails", "rep_emails", "check_emails", "contact_links", "page_status",
             "contact_page_url", "email_pages")
    types = {"id": "bigint", **{c: "text" for c in names}, "email_sources": "jsonb",
             "input_tokens": "integer", "output_tokens": "integer"}
    sets = ", ".join(f"{c} = t.{c}" for c in names)
    listed = ", ".join(names)
    calls = ("EXISTS (SELECT 1 FROM app.paid_calls c WHERE c.owner_id = s.owner_id AND c.site_id = s.id "
             f"AND c.attempt_id = '{UUID(str(attempt_id))}' AND c.state = 'sending')")
    made = _send(
        conn,
        f"WITH t AS (SELECT * FROM {{rows}}), saved AS ("
        f"UPDATE app.sites s SET analyze_status = 'done', {sets}, analyze_error = NULL, "
        f"updated_at = date_trunc('second', now()) FROM t WHERE s.id = t.id AND s.crawl_status = 'crawled' "
        f"AND s.analyze_status = 'pending' AND {calls} "
        f"RETURNING s.id, s.crawled_at, s.crawl_error, t.email_sources, t.input_tokens, t.output_tokens, "
        f"{', '.join('s.' + c for c in names)}), "
        f"result AS (INSERT INTO app.site_results (owner_id, site_id, crawled_at, analyzed_at, {listed}, "
        f"email_sources, crawl_note, input_tokens, output_tokens) "
        f"SELECT app.current_user_id(), id, coalesce(crawled_at, date_trunc('second', now())), "
        f"date_trunc('second', now()), {listed}, email_sources, crawl_error, input_tokens, output_tokens "
        f"FROM saved) SELECT id FROM saved", types, done, returning=True)
    made += _send(
        conn,
        "UPDATE app.sites s SET analyze_status = t.status, "
        "analyze_error = CASE WHEN t.unknown THEN app.unknown_reason() ELSE t.error END, "
        "updated_at = date_trunc('second', now()) FROM {rows} "
        "WHERE s.id = t.id AND s.crawl_status = 'crawled' AND s.analyze_status = 'pending' RETURNING s.id",
        {"id": "bigint", "status": "text", "unknown": "boolean", "error": "text"}, other, returning=True)
    return [r["id"] for r in made]


def _close_calls(conn, attempt_id: UUID, by_site: dict[int, Analyzed], released: list[int], probes) -> None:
    calls = [{"site": site_id, "number": None,
              "state": "unknown" if item.billed_unknown
                       else "done" if item.status == "done" or item.input_tokens or item.output_tokens else "unbilled",
              "input": item.input_tokens, "output": item.output_tokens}
             for site_id, item in by_site.items() if item.status != "skipped"]
    calls += [{"site": site_id, "number": None, "state": "unbilled", "input": 0, "output": 0}
              for site_id in released if site_id not in by_site]
    calls += [{"site": None, "number": p.id, "state": "unknown" if p.billed_unknown else "done",
               "input": p.input_tokens, "output": p.output_tokens} for p in probes]
    _send(conn, "UPDATE app.paid_calls c SET state = t.state, input_tokens = t.input, output_tokens = t.output, "
                "finished_at = clock_timestamp() FROM {rows} WHERE c.attempt_id = "
                f"'{UUID(str(attempt_id))}' AND c.state = 'sending' "
                "AND (c.site_id = t.site OR (c.site_id IS NULL AND c.id = t.number))",
          {"site": "bigint", "number": "bigint", "state": "text", "input": "bigint", "output": "bigint"}, calls)


# ── Collecting ────────────────────────────────────────────────────────────────

def _collecting(conn, attempt_id: UUID) -> tuple[dict, dict]:
    """(the attempt, its job's awards by id), or Invalid for another phase."""
    attempt = _attempt(conn, attempt_id)
    if attempt["phase"] != "collect":
        raise Invalid("this attempt collects nothing")
    request = conn.execute("SELECT request FROM app.jobs WHERE id = %s", (attempt["job_id"],)).fetchone()["request"]
    return attempt, {a["id"]: a for a in request["awards"]}


def _edition(conn, attempt: dict, n: int) -> dict:
    return conn.execute("SELECT id, award_id, state FROM app.collections WHERE id = %s FOR UPDATE",
                        (_site_of(attempt, n),)).fetchone()


def editions(jobs: Jobs, attempt_id: UUID, token: str, generation: int) -> dict:
    """The attempt's editions still waiting, each with the recipe its job was
    started with, whatever the library says now."""
    with jobs.reading(attempt_id, token, generation) as conn:
        attempt, chosen = _collecting(conn, attempt_id)
        rows = {r["id"]: r for r in conn.execute(
            "SELECT id, award_id, edition_key, sample FROM app.collections "
            "WHERE id = ANY(%s::bigint[]) AND state = 'waiting'", (attempt["todo"],))}
    loaded: dict[str, awards.Award] = {}
    found = []
    for n, row_id in enumerate(attempt["todo"]):
        row = rows.get(row_id)
        if row is None:
            continue
        definition = chosen[row["award_id"]]["definition"]
        if row["award_id"] not in loaded:
            loaded[row["award_id"]] = awards.load_award(definition)
        found.append({"n": n, "recipe": definition["recipe"], "site": definition["site"],
                      "urls": loaded[row["award_id"]].edition_urls([row["edition_key"]]), "sample": row["sample"]})
    return {"editions": found}


def begin(jobs: Jobs, attempt_id: UUID, token: str, generation: int, n: int) -> dict:
    """The container is about to read an edition. Counted once, however often it says so."""
    with jobs.as_attempt(attempt_id, token, generation) as conn:
        attempt, _ = _collecting(conn, attempt_id)
        row = _edition(conn, attempt, n)
        stop = jobs.must_stop(conn, attempt_id)
        if row["state"] == "running":
            return {"stop": stop}
        if row["state"] != "waiting":
            raise Invalid("this edition is over")
        if not stop:
            conn.execute("UPDATE app.collections SET state = 'running', started_at = now(), tries = tries + 1 "
                         "WHERE id = %s", (row["id"],))
            conn.execute("UPDATE app.attempts SET done = 0 WHERE id = %s", (attempt_id,))
    return {"stop": stop}


def _address(url: str) -> str | None:
    """url if it is an http(s) address that can be stored, else None."""
    try:
        if not url or len(url) > MAX_ADDRESS or len(url.encode("utf-8")) > MAX_ADDRESS:
            return None
        if not url.lower().startswith(("http://", "https://")) or any(c.isspace() or ord(c) < 32 for c in url):
            return None
        if not 0 < len(site(url)) <= 253:
            return None
        page_key(url)
        clean_url(url)
    except ValueError:  # also a lone surrogate
        return None
    return url


def _kept(pairs: list, award_site: str) -> tuple[list[dict], bool]:
    """(the rows to store, whether some were over the limit). As the engine
    does it: pages on the award's site, authors' websites off it, each pair once."""
    rows, seen = [], set()
    for url, found_on in pairs:
        url, found_on = _address(url), _address(found_on)
        if url is None or found_on is None:
            continue
        url = clean_url(url)
        if not awards._on_site(found_on, award_site) or awards._on_site(url, award_site) or is_blocked_url(url):
            continue
        key = page_key(url)
        if (key, page_key(found_on)) in seen:
            continue
        if len(rows) == MAX_PAIRS:
            return rows, True
        seen.add((key, page_key(found_on)))
        rows.append({"url": url, "source_url": found_on, "page_key": key, "position": len(rows)})
    return rows, False


def collected(jobs: Jobs, attempt_id: UUID, token: str, generation: int, n: int, *, pairs: list,
              pages_read: int, failed_pages: int, refused_pages: int, limited: bool, broken: bool) -> dict:
    """What reading an edition found, stored with its state. The same report
    again changes nothing. broken: the container failed, not the site."""
    # Filtering a large report takes a while: not inside the lock every job shares.
    with jobs.reading(attempt_id, token, generation) as conn:
        attempt, chosen = _collecting(conn, attempt_id)
        award_id = conn.execute("SELECT award_id FROM app.collections WHERE id = %s",
                                (_site_of(attempt, n),)).fetchone()["award_id"]
    kept, cut = _kept([] if broken else pairs, chosen[award_id]["definition"]["site"])
    with jobs.as_attempt(attempt_id, token, generation) as conn:
        attempt, _ = _collecting(conn, attempt_id)
        row = _edition(conn, attempt, n)
        if row["state"] in ("complete", "partial", "failed"):
            return {"stop": jobs.must_stop(conn, attempt_id)}
        if row["state"] != "running":
            raise Invalid("this edition wasn't begun")
        limited = limited or cut
        if broken:
            state, sites, error = "failed", 0, collect.BROKEN
        else:  # the desktop's rule
            found = SimpleNamespace(pairs=[(r["url"], r["source_url"]) for r in kept], failed=[None] * failed_pages)
            state, sites, error = collect.Collector._judge(found)
        said = [error] if error else []
        if limited:
            state = "partial" if state == "complete" else state
            said.append(LIMITED)
        if refused_pages:
            said.append(f"The award's site refused our server on {refused_pages} "
                        f"page{'' if refused_pages == 1 else 's'}.")
        _send(conn, "INSERT INTO app.collection_sites (owner_id, collection_id, url, source_url, page_key, position) "
                    f"SELECT app.current_user_id(), {int(row['id'])}, url, source_url, page_key, position FROM {{rows}}",
              {"url": "text", "source_url": "text", "page_key": "text", "position": "integer"}, kept)
        conn.execute("UPDATE app.collections SET state = %s, finished_at = now(), sites = %s, failed_pages = %s, "
                     "refused_pages = %s, pages_read = %s, limited = %s, error = %s WHERE id = %s",
                     (state, sites, failed_pages, refused_pages, pages_read, limited, " ".join(said) or None,
                      row["id"]))
        conn.execute("UPDATE app.attempts SET finished_sites = finished_sites + 1 WHERE id = %s", (attempt_id,))
        stop = jobs.must_stop(conn, attempt_id)
    return {"stop": stop}


# ── Discovering ───────────────────────────────────────────────────────────────

SAVED_BYTES = 8_000_000        # of pages in one reply of saved()
SAVED_PAGES = 50


def _storable(text: str) -> str:
    """Refused, not altered: the container uses exactly what it saved."""
    if "\x00" in text:
        raise ValueError("NUL")
    text.encode("utf-8")
    return text


def _web(url: str) -> str:
    """An http(s) address that the rest of the app can read."""
    if not asking.address(url):
        raise ValueError("not a web address")
    page_key(url)
    site(url)
    return url


def _String(limit: int):
    return Annotated[str, Field(max_length=limit), AfterValidator(_storable)]


_Url = Annotated[str, Field(max_length=asking.MAX_ADDRESS), AfterValidator(_web)]
_Title = _String(asking.TITLE)
_LinkText = _String(asking.LINK_TEXT)
_Context = _String(asking.CONTEXT)
_Line = _String(asking.LINE)
_Long = _String(asking.LINE + asking.MAX_ADDRESS)
_Count = Annotated[int, Field(ge=0, le=1_000_000)]
_Status = Annotated[int, Field(ge=0, le=999)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SavedPage(_Strict):
    generation: int = Field(ge=1)
    fetcher: Literal["requests", "browser"]
    url: _String(asking.MAX_ADDRESS)
    final_url: _String(asking.MAX_ADDRESS) | None
    status: _Status | None
    html: _String(asking.MAX_PAGE) | None
    error: _String(asking.MAX_ERROR) | None
    error_status: _Status | None


class _AskedLink(_Strict):
    url: _Url
    text: _LinkText
    label: _LinkText
    context: _Context


class _ListLink(_Strict):
    url: _Url
    text: _LinkText
    in_chrome_region: bool


class _AskedPage(_Strict):
    page: _Url
    title: _Title
    links: list[_AskedLink] = Field(max_length=asking.ASK_LINKS)


class _Extract(_Strict):
    kind: Literal["extract"]
    text: _Line
    pages: list[_AskedPage] = Field(min_length=1, max_length=asking.ASK_PAGES)


class _Structure(_Strict):
    kind: Literal["structure"]
    text: _Line
    page: _Url
    title: _Title
    links: list[_ListLink] = Field(max_length=asking.ASK_LINKS)


class Asked(_Strict):
    generation: int = Field(ge=1)
    question: _Extract | _Structure


class _Publisher(_Strict):
    link: _Url
    page: _Url
    reason: _Line


class _Sample(_Strict):
    total: _Count
    pages_fetched: _Count
    failed: _Count
    no_match: _Count
    ambiguous: _Count
    publishers: list[_Publisher] = Field(max_length=asking.MAX_PUBLISHERS)


class _ResultPage(_Strict):
    page: _Url
    title: _Title
    current: _Url | None
    links: list[_AskedLink] = Field(max_length=asking.ASK_LINKS)


class _Finding(_Strict):
    step: _Line
    choice: _Line
    evidence: _Line
    confidence: _Line


class _Unsettled(_Strict):
    step: _Line
    message: _Line
    detail: _Line


class _Conflict(_Strict):
    page: _Url
    problem: _Long


class Found(_Strict):
    generation: int = Field(ge=1)
    recipe: dict | None
    rule: _Line
    confidence: _String(20)
    reason: _Line
    sample: _Sample
    pairs: list[Annotated[list[_Url], Field(min_length=2, max_length=2)]] = Field(max_length=asking.MAX_PAIRS)
    pages: list[_ResultPage] = Field(max_length=asking.ASK_PAGES)
    findings: list[_Finding] = Field(max_length=asking.MAX_FINDINGS)
    unsettled: list[_Unsettled] = Field(max_length=asking.MAX_UNSETTLED)
    conflicts: list[_Conflict] = Field(max_length=asking.MAX_CONFLICTS)
    unchecked: list[_Url] = Field(max_length=asking.MAX_UNCHECKED)
    warnings: list[_Long] = Field(max_length=asking.MAX_WARNINGS)


def _discovering(conn, attempt_id: UUID, *, lock: bool = False) -> tuple[dict, dict]:
    """(the attempt, its discovery), or Invalid for another phase."""
    attempt = _attempt(conn, attempt_id)
    if attempt["phase"] != "discover":
        raise Invalid("this attempt discovers nothing")
    row = conn.execute("SELECT d.* FROM app.jobs j JOIN app.discoveries d ON d.owner_id = j.owner_id "
                       "AND d.id = j.discovery_id WHERE j.id = %s" + (" FOR UPDATE OF d" if lock else ""),
                       (attempt["job_id"],)).fetchone()
    return attempt, row


def _stopping(conn, job_id: UUID) -> bool:
    return conn.execute("SELECT stop_requested FROM app.jobs WHERE id = %s", (job_id,)).fetchone()["stop_requested"]


def discovery(jobs: Jobs, attempt_id: UUID, token: str, generation: int) -> dict:
    """What a discover attempt is to do."""
    with jobs.reading(attempt_id, token, generation) as conn:
        _, row = _discovering(conn, attempt_id)
        saved = conn.execute("SELECT count(*) AS n FROM app.discovery_pages WHERE discovery_id = %s",
                             (row["id"],)).fetchone()["n"]
    check = row["checking"] is not None
    return {"mode": "check" if check else "discover", "url": row["url"], "name": row["name"],
            "award_id": row["award_id"], "answers": row["answers"], "recipe": row["recipe"] if check else None,
            "labels": {e["page"]: e["value"] for e in row["checking"].values()} if check else {},
            "pages": saved}


def saved(jobs: Jobs, attempt_id: UUID, token: str, generation: int, after: int) -> dict:
    """The discovery's saved pages after number `after`, in order, and where to
    ask from next (None at the end)."""
    with jobs.reading(attempt_id, token, generation) as conn:
        _, row = _discovering(conn, attempt_id)
        listed = conn.execute("SELECT n, coalesce(octet_length(html), 0) AS size FROM app.discovery_pages "
                              "WHERE discovery_id = %s AND n > %s ORDER BY n LIMIT %s",
                              (row["id"], min(after, 2**62), SAVED_PAGES + 1)).fetchall()
        taken, size = [], 0
        for entry in listed[:SAVED_PAGES]:
            if taken and size + entry["size"] > SAVED_BYTES:
                break
            taken.append(entry["n"])
            size += entry["size"]
        pages = conn.execute("SELECT fetcher, url, final_url, status, html, error, error_status "
                             "FROM app.discovery_pages WHERE discovery_id = %s AND n = ANY(%s::bigint[]) ORDER BY n",
                             (row["id"], taken)).fetchall()
    return {"pages": pages, "next": taken[-1] if len(taken) < len(listed) else None}


def page(jobs: Jobs, attempt_id: UUID, token: str, item: SavedPage) -> dict:
    """Keep a page the container has read, once. Past the limit on size it is kept
    as a page that was left out, and "full" says so."""
    good = item.html is not None and item.error is None and item.final_url is not None
    if not (asking.address(item.url) and (asking.address(item.final_url) if good else item.html is None
                                          and item.error)):
        raise Invalid("not a page")
    with jobs.as_attempt(attempt_id, token, item.generation) as conn:
        attempt, row = _discovering(conn, attempt_id)
        held = conn.execute("SELECT error FROM app.discovery_pages WHERE discovery_id = %s AND fetcher = %s "
                            "AND md5(url) = md5(%s)", (row["id"], item.fetcher, item.url)).fetchone()
        if held is None:
            used = conn.execute("SELECT count(*) AS n, coalesce(sum(length(html)), 0) AS size "
                                "FROM app.discovery_pages WHERE discovery_id = %s", (row["id"],)).fetchone()
            if used["n"] >= asking.MAX_PAGES:
                return {"stop": False, "full": True}  # nothing more is kept, so nothing more is used
            full = good and used["size"] + len(item.html) > asking.MAX_CHARS
            conn.execute(
                "INSERT INTO app.discovery_pages (owner_id, discovery_id, fetcher, url, final_url, status, html, "
                "error, error_status) VALUES (app.current_user_id(), %s, %s, %s, %s, %s, %s, %s, %s)",
                (row["id"], item.fetcher, item.url, None if full else item.final_url,
                 None if full else item.status, None if full else item.html,
                 asking.FULL if full else item.error, None if full else item.error_status))
            # A new page is progress: an attempt that dies after one isn't a wasted try.
            conn.execute("UPDATE app.attempts SET finished_sites = finished_sites + 1 WHERE id = %s", (attempt_id,))
        else:
            full = held["error"] == asking.FULL
        return {"stop": _stopping(conn, attempt["job_id"]), "full": full}


def asked(jobs: Jobs, attempt_id: UUID, token: str, generation: int, question: dict) -> dict:
    """Discovery has a question: it waits for the person, and the attempt is over."""
    question = {"id": asking.question_id(question), **question}
    with jobs.as_attempt(attempt_id, token, generation) as conn:
        attempt, row = _discovering(conn, attempt_id, lock=True)
        if row["reported"] == attempt_id:
            return {"stop": False}  # said again
        if row["state"] != "working" or row["checking"] is not None:
            raise Invalid("no question is wanted")
        if _stopping(conn, attempt["job_id"]):
            return {"stop": True}
        adding.ask(conn, row, question, attempt_id)
    return {"stop": False}


def found(jobs: Jobs, attempt_id: UUID, token: str, report: Found) -> dict:
    """What a discovery or a correction check came to."""
    with jobs.as_attempt(attempt_id, token, report.generation) as conn:
        attempt, row = _discovering(conn, attempt_id, lock=True)
        if row["reported"] == attempt_id:
            return {"stop": False}
        if row["state"] != "working":
            raise Invalid("no result is wanted")
        if _stopping(conn, attempt["job_id"]):
            return {"stop": True}
        adding.take(conn, row, report.model_dump(exclude={"generation"}), attempt_id)
    return {"stop": False}


__all__ = ["Invalid", "Refused", "Probe", "pages", "sending", "results", "editions", "begin", "collected",
           "SavedPage", "Asked", "Found", "discovery", "saved", "page", "asked", "found",
           "PAGE_SITES", "PAGE_BYTES", "MARKDOWN_LIMIT", "RESULTS_LIMIT"]
