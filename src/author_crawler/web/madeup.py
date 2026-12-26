"""Made-up author sites (under /fake/) and two made-up book awards, for trying the
app on the test service without real ones. Served only when FAKE_AUTHORS_URL is
set (web/main.py).
"""

from __future__ import annotations

import asyncio
import os
from html import escape

from fastapi import APIRouter, FastAPI, Path
from fastapi.responses import HTMLResponse, Response

_SLOW_SECONDS = 3.0


# ── Fake author sites ─────────────────────────────────────────────────────────
# Public and made up, under the reserved ".example" domain. Every 10th is slow and
# every 25th is missing, as on a real list.

router = APIRouter(prefix="/fake")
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


@router.get("/award/")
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


@router.get("/award/{year}/")
def award_year(year: int = Path(ge=0, le=9999)):
    return _award_list(year, 1)


@router.get("/award/{year}/page/{page}/")
def award_year_page(year: int = Path(ge=0, le=9999), page: int = Path(ge=1, le=99)):
    return _award_list(year, page)


@router.get("/award/book/{number}/")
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


@router.get("/newaward/")
def new_award_home():
    books = "".join(f'<li><a class="book" href="/fake/newaward/book/{b}/">Book number {b}</a></li>'
                    for b in _NEW_BOOKS)
    return _new_page("Our winners", f"<p>This year's winning books.</p><ul>{books}</ul>")


@router.get("/newaward/book/{number}/")
def new_award_book(number: int = Path(ge=0, le=999)):
    if number not in _NEW_BOOKS:
        return HTMLResponse("There is no such book.", 404)
    return _new_page(f"Book number {number}",
                     f"<p>A patient novel about a harbour, a ferry and two old friends who meet again. Entry {number}</p>"
                     f'<div class="first"><a href="{escape(_author_link(number))}">Visit site</a></div>'
                     f'<div class="second"><a href="https://press{number}.example/">Visit site</a></div>')


@router.get("/{n}/")
async def home(n: int = _NUMBER):
    text = "".join(f"<p>{_PARAGRAPH.format(n=n)}</p>" for _ in range(6))
    images = "".join(f'<img src="/fake/{n}/img/{k}.svg" alt="Book cover {k}" width="120" height="180">'
                     for k in range(12))
    return await _site(n, f"Books by Writer {n}", f'{text}<div>{images}</div><p id="news"></p>')


@router.get("/{n}/contact")
async def contact(n: int = _NUMBER):
    return await _site(n, "Contact", f"<p>For readings, book clubs and school visits, write to "
                                     f"hello@author{n}.example and expect an answer within a week.</p>"
                                     f"<p>{_PARAGRAPH.format(n=n)}</p>")


@router.get("/{n}/style.css")
def style(n: int = _NUMBER):
    return Response("body{font-family:Georgia,serif;margin:2rem auto;max-width:42rem}img{margin:4px}",
                    media_type="text/css")


@router.get("/{n}/app.js")
def script(n: int = _NUMBER):
    return Response("setTimeout(function(){var e=document.getElementById('news');"
                    "if(e)e.textContent='A new book arrives next spring.'},300)",
                    media_type="text/javascript")


@router.get("/{n}/img/{k}.svg")
def image(n: int = _NUMBER, k: int = Path(ge=0, le=99)):
    colour = f"hsl({(n * 37 + k * 29) % 360},45%,55%)"
    return Response(f'<svg xmlns="http://www.w3.org/2000/svg" width="120" height="180">'
                    f'<rect width="120" height="180" fill="{colour}"/></svg>', media_type="image/svg+xml")


def create_app() -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router)
    return app
