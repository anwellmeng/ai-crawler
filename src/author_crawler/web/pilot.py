"""The pilot's coordinator: hand a crawl job its sites and keep what it reports.

This is the throwaway pilot version, for trying the worker on Cloud Run with a
handful of attempts. Stages 1 and 2 (docs/WEB.md) replace its storage and add
sign-in; the /internal contract with the worker stays. It also serves made-up
author websites under /fake/, and a made-up book award under /fake/award/, so
load tests need no real ones. It must not import the crawler: its image has no
browser.

    DATABASE_URL=... PILOT_ADMIN_TOKEN=... uvicorn --factory author_crawler.web.pilot:from_env
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import secrets
import uuid
from contextlib import contextmanager
from html import escape
from typing import Literal
from urllib.parse import urlsplit

import psycopg
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Path, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from ..config import HOSTED_CRAWL_CONCURRENCY
from ..utils import page_key

MAX_BODY = 32 * 1024 * 1024
MAX_URLS = 500
_SLOW_SECONDS = 3.0

_TABLES = (
    """CREATE TABLE IF NOT EXISTS pilot_attempts (
        id             text PRIMARY KEY,
        token_hash     text NOT NULL,
        generation     integer NOT NULL DEFAULT 0,
        state          text NOT NULL DEFAULT 'new',   -- new, running, done, stopped, out_of_time, failed
        stop_requested boolean NOT NULL DEFAULT false,
        concurrency    integer NOT NULL,
        max_seconds    integer NOT NULL,
        max_bytes      bigint,
        created_at     timestamptz NOT NULL DEFAULT now(),
        claimed_at     timestamptz,
        last_seen      timestamptz,
        finished_at    timestamptz,
        stats          jsonb,
        error          text
    )""",
    """CREATE TABLE IF NOT EXISTS pilot_sites (
        attempt_id text NOT NULL REFERENCES pilot_attempts(id) ON DELETE CASCADE,
        position   integer NOT NULL,
        url        text NOT NULL,
        status     text,                              -- crawled, failed; NULL until reported
        markdown   text,
        error      text,
        final      boolean NOT NULL DEFAULT false,
        sends      integer NOT NULL DEFAULT 0,
        generation integer,
        updated_at timestamptz,
        PRIMARY KEY (attempt_id, url)
    )""",
)


# ── Request bodies ────────────────────────────────────────────────────────────

class NewAttempt(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=MAX_URLS)
    concurrency: int = Field(HOSTED_CRAWL_CONCURRENCY, ge=1, le=20)
    max_seconds: int = Field(3600, ge=1, le=7200)
    max_bytes: int | None = Field(None, ge=1)


class Site(BaseModel):
    url: str
    status: Literal["crawled", "failed"]
    markdown: str | None = None
    error: str | None = None
    final: bool


class Sites(BaseModel):
    generation: int
    sites: list[Site]


class Heartbeat(BaseModel):
    generation: int
    stats: dict = Field(default_factory=dict)


class Finish(BaseModel):
    generation: int
    outcome: Literal["done", "stopped", "out_of_time", "failed"]
    error: str | None = None
    stats: dict = Field(default_factory=dict)


class _LimitBody:
    """413 for a body over MAX_BODY, counted as it arrives: a length header may be missing."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            chunks.append(message.get("body", b""))
            size += len(chunks[-1])
            if size > MAX_BODY:
                return await JSONResponse({"detail": "body too large"}, 413)(scope, receive, send)
            if not message.get("more_body"):
                break
        replay = [{"type": "http.request", "body": b"".join(chunks), "more_body": False}]

        async def again():
            return replay.pop() if replay else await receive()

        await self.app(scope, again, send)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _bearer(authorization: str = Header("")) -> str:
    scheme, _, token = authorization.partition(" ")
    return token if scheme.lower() == "bearer" else ""


def _text(value: str | None) -> str | None:
    """Postgres text can't hold NUL."""
    return None if value is None else value.replace("\x00", "")


def _urls(given: list[str]) -> list[str]:
    """http(s) addresses, one per page, in order; 422 for anything else."""
    kept: dict[str, str] = {}
    for url in (u.strip() for u in given):
        try:
            parts = urlsplit(url)
            if parts.scheme.lower() not in ("http", "https") or not parts.hostname or "\x00" in url:
                raise ValueError
            kept.setdefault(page_key(url), url)
        except ValueError:
            raise HTTPException(422, f"not an http(s) URL: {url[:200]!r}") from None
    return list(kept.values())


def create_app(database_url: str, admin_token: str) -> FastAPI:
    if len(admin_token or "") < 32:
        raise ValueError("PILOT_ADMIN_TOKEN must be at least 32 characters")
    if not database_url:
        raise ValueError("DATABASE_URL is not set")
    ready = False

    @contextmanager
    def database():
        """One connection per request, committed on success. The wait allows for a
        database that is asleep."""
        nonlocal ready
        with psycopg.connect(database_url, connect_timeout=15, row_factory=dict_row,
                             prepare_threshold=None) as conn:  # works behind a pooler
            if not ready:
                # Two first requests at once would otherwise race to create them.
                conn.execute("SELECT pg_advisory_xact_lock(781200)")
                for statement in _TABLES:
                    conn.execute(statement)
                conn.commit()
                ready = True
            yield conn

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(_LimitBody)

    @app.exception_handler(psycopg.OperationalError)
    def unavailable(request: Request, exc: psycopg.OperationalError):
        return JSONResponse({"detail": "database unavailable"}, 503)  # the worker retries

    # ── The worker ────────────────────────────────────────────────────────────

    def attempt(conn, attempt_id: str, token: str) -> dict:
        """The locked row. The same 401 for no such attempt and a wrong token."""
        row = conn.execute("SELECT * FROM pilot_attempts WHERE id = %s FOR UPDATE",
                           (_text(attempt_id),)).fetchone()
        if not hmac.compare_digest(_hash(token), row["token_hash"] if row else "0" * 64) or not row:
            raise HTTPException(401, "not authorized")
        return row

    def current(conn, attempt_id: str, token: str, generation: int) -> dict:
        row = attempt(conn, attempt_id, token)
        if row["generation"] != generation or row["state"] != "running":
            raise HTTPException(409, "superseded")
        conn.execute("UPDATE pilot_attempts SET last_seen = now() WHERE id = %s", (attempt_id,))
        return row

    @app.post("/internal/attempts/{attempt_id}/claim")
    def claim(attempt_id: str, token: str = Depends(_bearer)):
        with database() as conn:
            row = attempt(conn, attempt_id, token)
            if row["state"] == "done":
                raise HTTPException(409, "already finished")
            generation = row["generation"] + 1
            conn.execute(
                """UPDATE pilot_attempts SET generation = %s, state = 'running', stop_requested = false,
                       claimed_at = now(), last_seen = now(), finished_at = NULL, error = NULL
                   WHERE id = %s""", (generation, attempt_id))
            sites = conn.execute("SELECT url FROM pilot_sites WHERE attempt_id = %s AND NOT final "
                                 "ORDER BY position", (attempt_id,)).fetchall()
        return {"generation": generation, "sites": sites, "concurrency": row["concurrency"],
                "max_seconds": row["max_seconds"], "max_bytes": row["max_bytes"]}

    @app.post("/internal/attempts/{attempt_id}/sites")
    def report_sites(attempt_id: str, body: Sites, token: str = Depends(_bearer)):
        with database() as conn:
            row = current(conn, attempt_id, token, body.generation)
            for site in body.sites:
                conn.execute(
                    """UPDATE pilot_sites SET status = %s, markdown = %s, error = %s, final = %s,
                           sends = sends + 1, generation = %s, updated_at = now()
                       WHERE attempt_id = %s AND url = %s AND NOT final""",
                    (site.status, _text(site.markdown), _text(site.error), site.final,
                     body.generation, attempt_id, _text(site.url)))
        return {"stop": row["stop_requested"]}

    @app.post("/internal/attempts/{attempt_id}/heartbeat")
    def heartbeat(attempt_id: str, body: Heartbeat, token: str = Depends(_bearer)):
        with database() as conn:
            row = current(conn, attempt_id, token, body.generation)
            conn.execute("UPDATE pilot_attempts SET stats = %s WHERE id = %s",
                         (Jsonb(body.stats), attempt_id))
        return {"stop": row["stop_requested"]}

    @app.post("/internal/attempts/{attempt_id}/finish")
    def finish(attempt_id: str, body: Finish, token: str = Depends(_bearer)):
        with database() as conn:
            current(conn, attempt_id, token, body.generation)
            conn.execute("UPDATE pilot_attempts SET state = %s, error = %s, stats = %s, "
                         "finished_at = now() WHERE id = %s",
                         (body.outcome, _text(body.error), Jsonb(body.stats), attempt_id))
        return {"ok": True}

    # ── The person running the pilot ──────────────────────────────────────────

    def admin(token: str = Depends(_bearer)) -> None:
        if not hmac.compare_digest(_hash(token), _hash(admin_token)):
            raise HTTPException(401, "not authorized")

    pilot = APIRouter(prefix="/pilot", dependencies=[Depends(admin)])

    def found(conn, attempt_id: str) -> dict:
        row = conn.execute(
            "SELECT *, extract(epoch FROM now() - last_seen)::float AS seconds_since_seen "
            "FROM pilot_attempts WHERE id = %s", (_text(attempt_id),)).fetchone()
        if not row:
            raise HTTPException(404, "no such attempt")
        return row

    @pilot.post("/attempts")
    def create(body: NewAttempt):
        urls = _urls(body.urls)
        attempt_id, token = str(uuid.uuid4()), secrets.token_urlsafe(32)
        with database() as conn:
            conn.execute("INSERT INTO pilot_attempts (id, token_hash, concurrency, max_seconds, max_bytes) "
                         "VALUES (%s, %s, %s, %s, %s)",
                         (attempt_id, _hash(token), body.concurrency, body.max_seconds, body.max_bytes))
            with conn.cursor() as cursor:
                cursor.executemany("INSERT INTO pilot_sites (attempt_id, position, url) VALUES (%s, %s, %s)",
                                   [(attempt_id, i, url) for i, url in enumerate(urls)])
        return {"id": attempt_id, "token": token}

    @pilot.get("/attempts/{attempt_id}")
    def show(attempt_id: str):
        with database() as conn:
            row = found(conn, attempt_id)
            counts = conn.execute(
                """SELECT count(*) AS total,
                          count(*) FILTER (WHERE status = 'crawled') AS crawled,
                          count(*) FILTER (WHERE status = 'failed') AS failed,
                          count(*) FILTER (WHERE status IS NULL) AS unreported,
                          count(*) FILTER (WHERE final) AS final,
                          coalesce(sum(sends), 0)::int AS sends,
                          count(*) FILTER (WHERE strpos(error, 'blocked:') > 0) AS blocked
                   FROM pilot_sites WHERE attempt_id = %s""", (attempt_id,)).fetchone()
        sends, blocked = counts.pop("sends"), counts.pop("blocked")
        keys = ("id", "state", "generation", "stop_requested", "stats", "error", "created_at",
                "claimed_at", "last_seen", "seconds_since_seen", "finished_at")
        return {**{k: row[k] for k in keys}, "counts": counts, "total_sends": sends, "blocked": blocked}

    @pilot.post("/attempts/{attempt_id}/stop")
    def request_stop(attempt_id: str):
        with database() as conn:
            found(conn, attempt_id)
            conn.execute("UPDATE pilot_attempts SET stop_requested = true WHERE id = %s", (attempt_id,))
        return {"ok": True}

    @pilot.get("/attempts/{attempt_id}/sites")
    def sites(attempt_id: str):
        with database() as conn:
            found(conn, attempt_id)
            rows = conn.execute(
                "SELECT url, status, error, final, sends, length(markdown) AS markdown_length "
                "FROM pilot_sites WHERE attempt_id = %s ORDER BY position", (attempt_id,)).fetchall()
        return {"sites": rows}

    @pilot.delete("/attempts/{attempt_id}")
    def delete(attempt_id: str):
        with database() as conn:
            found(conn, attempt_id)
            conn.execute("DELETE FROM pilot_attempts WHERE id = %s", (attempt_id,))
        return {"ok": True}

    app.include_router(pilot)

    # Not "/healthz": Cloud Run reserves some paths ending in "z".
    @app.get("/health")
    def health():
        return {"ok": True}  # no database: a health check must not wake it

    app.include_router(_fake)
    return app


def from_env() -> FastAPI:
    return create_app(os.environ.get("DATABASE_URL", ""), os.environ.get("PILOT_ADMIN_TOKEN", ""))


# ── Fake author sites ─────────────────────────────────────────────────────────
# Public and made up, under the reserved ".example" domain. Every 10th is slow and
# every 25th is missing, as on a real list.

_fake = APIRouter(prefix="/fake")
_NUMBER = Path(ge=0, le=999)
_PARAGRAPH = (
    "Writer {n} has been telling stories since a rainy summer spent in a town library. The novels "
    "follow ordinary people who find that a small decision can change the shape of a whole year. "
    "Readers often mention the gardens, the kitchens and the long conversations between sisters."
)


async def _site(n: int, title: str, body: str) -> HTMLResponse:
    if n % 10 == 9:
        await asyncio.sleep(_SLOW_SECONDS)
    if n % 25 == 24:
        return HTMLResponse("<!doctype html><title>Not found</title><h1>Page not found</h1>", 404)
    base = f"/fake/{n}"
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>{title} | Writer {n}, author</title><link rel="stylesheet" href="{base}/style.css"></head>
<body><nav><a href="{base}/">Home</a> <a href="{base}/contact">Contact</a></nav>
<main><h1>{title}</h1>{body}</main>
<footer>Writer {n} &middot; Books and readings</footer>
<script src="{base}/app.js"></script></body></html>""")


# ── A fake award site ─────────────────────────────────────────────────────────
# For trying a collection. 2024: two list pages of four books, all complete.
# 2023: one book's page is missing (partial). 2022: no author links (failed).
# Registered before /{n}/, which would otherwise take "award" for a number.

_BOOKS = {2024: (tuple(range(1, 5)), tuple(range(5, 9))), 2023: ((11, 12, 13, 14),), 2022: ((21, 22, 23),)}
_MISSING_BOOK = 13
_NO_LINK_YEAR = 2022


def _award_page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title} | Lantern Book Award</title>
</head><body><nav><a href="/fake/award/">Winners</a></nav><main><h1>{title}</h1>{body}</main>
<footer>The Lantern Book Award reads independent books every year.</footer></body></html>""", status)


def _author_link(number: int) -> str:
    """FAKE_AUTHORS_URL: another address of this service, so the links leave the award's site."""
    base = os.environ.get("FAKE_AUTHORS_URL", "").strip().rstrip("/")
    return f"{base}/fake/{number}/" if base else f"https://writer{number}.example/"


@_fake.get("/award/")
def award_home():
    links = "".join(f'<li><a href="/fake/award/{year}/">Winners of {year}</a></li>' for year in _BOOKS)
    return _award_page("Winners by year", f"<ul>{links}</ul>")


def _award_list(year: int, page: int) -> HTMLResponse:
    pages = _BOOKS.get(year, ())
    if not 1 <= page <= len(pages):
        return _award_page("Not found", "<p>There is no such page.</p>", 404)
    books = "".join(f'<li><a class="book" href="/fake/award/book/{b}/">Book number {b}</a></li>'
                    for b in pages[page - 1])
    more = (f'<a class="next" href="/fake/award/{year}/page/{page + 1}/">Next page</a>'
            if page < len(pages) else "")
    return _award_page(f"Winners of {year}", f"<p>This year's winning books.</p><ul>{books}</ul>{more}")


@_fake.get("/award/{year}/")
def award_year(year: int = Path(ge=0, le=9999)):
    return _award_list(year, 1)


@_fake.get("/award/{year}/page/{page}/")
def award_year_page(year: int = Path(ge=0, le=9999), page: int = Path(ge=1, le=99)):
    return _award_list(year, page)


@_fake.get("/award/book/{number}/")
def award_book(number: int = Path(ge=0, le=999)):
    year = next((y for y, pages in _BOOKS.items() if any(number in p for p in pages)), None)
    if year is None or number == _MISSING_BOOK:
        return _award_page("Not found", "<p>There is no such book.</p>", 404)
    link = "" if year == _NO_LINK_YEAR else f'<p><a href="{escape(_author_link(number))}">Author Website</a></p>'
    return _award_page(f"Book number {number}",
                       f"<p>A winner of {year}: a patient novel about a garden, a kitchen and two sisters.</p>{link}")


# A second award, for trying "Add award": each book has two outside links and
# nothing to tell the author's from the publisher's, so discovery has to ask.

_NEW_BOOKS = tuple(range(31, 39))


def _new_page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title} | Harbor Book Prize</title>
</head><body><nav><a href="/fake/newaward/">Winners</a></nav><main><h1>{title}</h1>{body}</main>
<footer>The Harbor Book Prize reads independent books every year.</footer></body></html>""")


@_fake.get("/newaward/")
def new_award_home():
    books = "".join(f'<li><a class="book" href="/fake/newaward/book/{b}/">Book number {b}</a></li>'
                    for b in _NEW_BOOKS)
    return _new_page("Our winners", f"<p>This year's winning books.</p><ul>{books}</ul>")


@_fake.get("/newaward/book/{number}/")
def new_award_book(number: int = Path(ge=0, le=999)):
    if number not in _NEW_BOOKS:
        return HTMLResponse("There is no such book.", 404)
    return _new_page(f"Book number {number}",
                     f"<p>A patient novel about a harbour, a ferry and two old friends who meet again. Entry {number}</p>"
                     f'<div class="first"><a href="{escape(_author_link(number))}">Visit site</a></div>'
                     f'<div class="second"><a href="https://press{number}.example/">Visit site</a></div>')


@_fake.get("/{n}/")
async def home(n: int = _NUMBER):
    text = "".join(f"<p>{_PARAGRAPH.format(n=n)}</p>" for _ in range(6))
    images = "".join(f'<img src="/fake/{n}/img/{k}.svg" alt="Book cover {k}" width="120" height="180">'
                     for k in range(12))
    return await _site(n, f"Books by Writer {n}", f'{text}<div>{images}</div><p id="news"></p>')


@_fake.get("/{n}/contact")
async def contact(n: int = _NUMBER):
    return await _site(n, "Contact", f"<p>For readings, book clubs and school visits, write to "
                                     f"hello@author{n}.example and expect an answer within a week.</p>"
                                     f"<p>{_PARAGRAPH.format(n=n)}</p>")


@_fake.get("/{n}/style.css")
def style(n: int = _NUMBER):
    return Response("body{font-family:Georgia,serif;margin:2rem auto;max-width:42rem}img{margin:4px}",
                    media_type="text/css")


@_fake.get("/{n}/app.js")
def script(n: int = _NUMBER):
    return Response("setTimeout(function(){var e=document.getElementById('news');"
                    "if(e)e.textContent='A new book arrives next spring.'},300)",
                    media_type="text/javascript")


@_fake.get("/{n}/img/{k}.svg")
def image(n: int = _NUMBER, k: int = Path(ge=0, le=99)):
    colour = f"hsl({(n * 37 + k * 29) % 360},45%,55%)"
    return Response(f'<svg xmlns="http://www.w3.org/2000/svg" width="120" height="180">'
                    f'<rect width="120" height="180" fill="{colour}"/></svg>', media_type="image/svg+xml")
