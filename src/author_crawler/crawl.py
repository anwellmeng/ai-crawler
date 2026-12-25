"""
Crawl stage.

Fetches all `pending` authors from the database and crawls each site
concurrently, bounded by CRAWL_CONCURRENCY.  Results (combined markdown or
error) are written back to the DB row immediately so a restart picks up
exactly where it left off.

Design notes
------------
- We use a shared AsyncWebCrawler (one browser for all authors) with
  simple arun() calls — no BestFirstCrawlingStrategy. That strategy
  spawns its own internal crawlers per sub-page, causing an uncontrolled
  browser-instance explosion at scale.
- Per-author logic: crawl the root page, extract same-site links whose
  URL path or anchor text matches CRAWL_KEYWORDS, then crawl up to
  CRAWL_MAX_PAGES-1 of those sequentially.
- Every page is checked (check_page): blank, bot-wall, parked and error pages
  are never stored. A blank or bot-wall page is fetched once more after a wait,
  since many clear by themselves. A bad sub-page does not fail the site; it is
  noted in crawl_error. A bad root page does.
- Hosted only (browser.isolated()): a homepage that lost its connection is tried
  once more after the first pass, a few sites at a time, since a loaded machine
  drops connections that are fine on a quieter one.
- Sites that still show a bot wall get one slow second pass at the end of the
  stage: one site at a time, with the browser's real identity (_own_identity).
  Whoever refuses that is left alone.
- Each stored page sits behind a marker line with its final URL, so later
  stages know which page an address came from.
- rescan() fetches, once, the contact page the model said it could not see.
- A semaphore gates concurrent author sessions. Sub-page fetches happen
  inside the same semaphore slot, so concurrent page count ≤ CRAWL_CONCURRENCY.
- DB writes happen sequentially in the main coroutine after each
  as_completed yield, so no concurrent write contention.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import nullcontext
from typing import Awaitable, Callable, Optional
from urllib.parse import urldefrag, urljoin, urlparse

from crawl4ai import AsyncWebCrawler
from crawl4ai.async_configs import BrowserConfig, CrawlerRunConfig
from . import browser
from .config import (
    CRAWL_CONCURRENCY,
    CRAWL_KEYWORDS,
    CRAWL_MAX_PAGES,
    CRAWL_PAGE_TIMEOUT,
    CRAWL_RECONNECT_CONCURRENCY,
    CRAWL_RETRY_DELAY,
    CRAWL_SECOND_PASS_PAUSE,
    CRAWL_SITE_BUDGET,
)

from .db import get_conn, scope
from .utils import page_key, site
from .emails import IMAGE_EXTENSIONS, links_on_page, page_marker, split_pages

logger = logging.getLogger(__name__)

_KEYWORD_RE = re.compile("|".join(re.escape(k) for k in CRAWL_KEYWORDS), re.IGNORECASE)


# ── Link extraction ───────────────────────────────────────────────────────────

def _contact_links(result, base_url: str, limit: int) -> list[str]:
    """
    Return up to `limit` same-site URLs from a CrawlResult whose path or
    link text matches CRAWL_KEYWORDS. base_url is where the page ended up
    after redirects.
    """
    internal = result.links.get("internal", [])
    base_site = site(base_url)
    seen = {page_key(base_url)}
    out: list[str] = []
    for link in internal:
        href = link.get("href", "").strip()
        if not href:
            continue
        try:
            full = urldefrag(urljoin(base_url, href))[0]  # a "#!/route" is the same page here
            parsed = urlparse(full)
            same_site = parsed.scheme in ("http", "https") and site(full) == base_site
        except ValueError:  # a malformed href must not cost the site its other pages
            continue
        if not same_site or page_key(full) in seen:
            continue
        text = link.get("text", "")
        if _KEYWORD_RE.search(parsed.path) or _KEYWORD_RE.search(text):
            seen.add(page_key(full))
            out.append(full)
        if len(out) >= limit:
            break
    return out


# ── Page health ───────────────────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"[\w.+%-]+@[\w-]+\.[\w.-]+")
_SHORT = 1_000  # a bot wall or parked notice is short; a real page is not
_BOT_WALL = (
    "checking your browser", "just a moment", "verify you are human",
    "verifying you are human", "are you a robot",
    "enable javascript and cookies to continue", "attention required",
    "confirm you are human", "not a robot",
    "performing security verification", "checking the site connection security",
    "request is being verified",
)
# Not "coming soon": authors say that about books.
_PARKED = (
    "website expired", "domain is for sale", "buy this domain",
    "domain has expired", "account has been suspended", "site is under construction",
    "domain isn't connected to a site",  # Wix
)


def check_page(markdown: str, status_code: int | None) -> str | None:
    """None for a usable page, else "blank", "blocked", "parked" or "error_page".

    First match wins. A page with an email address on it is always usable.
    status_code is the first hop (301 for any redirect), so it counts as
    evidence only from 400 up. It can be None.
    """
    text = markdown.strip()
    low = text.lower().replace("\u2019", "'")  # curly and straight apostrophes alike
    # "logo@2x.png" is an image name, not an address.
    if any(not m.group(0).lower().endswith(IMAGE_EXTENSIONS) for m in _EMAIL_RE.finditer(text)):
        return None
    if len(text) < 50:
        return "blank"
    if len(text) < _SHORT and any(p in low for p in _BOT_WALL):
        return "blocked"
    if "parastorage.com" in low and "/error-pages/" in low:
        return "error_page"  # Wix host error page
    if len(text) < _SHORT and any(p in low for p in _PARKED):
        return "parked"
    if status_code in (403, 429, 503):
        return "blocked"
    if status_code is not None and status_code >= 400:
        return "error_page"
    return None


def _why_unreachable(error: str) -> str:
    """A short reason from a long browser error."""
    found = re.search(r"net::ERR_[A-Z_]+", error)
    if found:
        return found.group(0)
    if "timeout" in error.lower():
        return "timeout"
    # crawl4ai wraps the real reason: "...:\nError: <reason>\n\nCode context:..."
    reason = re.search(r"^Error: (.+)$", error, re.MULTILINE)
    return " ".join((reason.group(1) if reason else error).split())[:100] or "unknown"


async def _fetch_once(crawler, url: str, run_config) -> tuple[object, str | None, str | None]:
    """One fetch. Returns (result, markdown, problem); problem has no URL yet."""
    try:
        result = await crawler.arun(url, config=run_config)
    except Exception as exc:  # CancelledError is not an Exception, and passes
        return None, None, f"unreachable: {_why_unreachable(str(exc))}"
    if not result.success:
        reason = _why_unreachable(getattr(result, "error_message", None) or "")
        return result, None, f"unreachable: {reason}"
    markdown = str(result.markdown or "")
    return result, markdown, check_page(markdown, getattr(result, "status_code", None))


async def _fetch_page(crawler, url: str, run_config) -> tuple[object, str | None, str | None]:
    """Fetch one page and judge it. Returns (result, markdown, problem).

    problem is None for a usable page, else "<kind>: <url>" (unreachable ones
    read "unreachable: <reason>: <url>"). A blank or bot-wall page gets one more
    try after a wait, and that second result is the one judged.
    """
    result, markdown, problem = await _fetch_once(crawler, url, run_config)
    if problem in ("blank", "blocked"):
        slower = run_config.clone(delay_before_return_html=CRAWL_RETRY_DELAY)
        result, markdown, problem = await _fetch_once(crawler, url, slower)
    return result, markdown, f"{problem}: {url}" if problem else None


def _logged(start: float, outcome: tuple) -> tuple:
    """Log one line for a finished site and pass the outcome on."""
    url, markdown, note = outcome
    what = f"{len(split_pages(markdown))} page(s) stored" if markdown is not None else "failed"
    logger.info("%s: %s%s (%.0f s)", url, what, f" [{note}]" if note else "", time.monotonic() - start)
    return outcome


# Failures of the connection itself. A name that doesn't resolve or a bad
# certificate would only fail again. (The hosted proxy reports a failed lookup as
# a failed tunnel, so that one does get its second try.)
_CONNECTION_ERRORS = (
    "ERR_SOCKET_NOT_CONNECTED", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET",
    "ERR_TUNNEL_CONNECTION_FAILED", "ERR_TIMED_OUT", "ERR_NETWORK_CHANGED",
)


def _lost_connection(note: str | None) -> bool:
    """Whether a failed site's note says its homepage lost the connection."""
    return (note or "").startswith(tuple(f"unreachable: net::{e}: " for e in _CONNECTION_ERRORS))


# ── Per-author crawl ──────────────────────────────────────────────────────────

async def _crawl_one(
    crawler: AsyncWebCrawler,
    url: str,
    run_config: CrawlerRunConfig,
    semaphore: asyncio.Semaphore,
) -> tuple[str, Optional[str], Optional[str]]:
    """
    Returns (url, markdown, note).
    A bad root page gives (url, None, problem). Otherwise markdown is every
    good page, each behind its marker, and note lists the sub-pages that were
    bad (None if there were none).
    """
    async with semaphore:
        start = time.monotonic()  # the budget runs from the slot, not from the queue
        try:
            root, markdown, problem = await _fetch_page(crawler, url, run_config)
            if problem:
                return _logged(start, (url, None, problem))

            root_url = root.redirected_url or url
            pages = [(root_url, markdown)]
            stored = {page_key(root_url), page_key(url)}
            problems: list[str] = []

            links = _contact_links(root, root_url, limit=CRAWL_MAX_PAGES - 1)
            for i, sub_url in enumerate(links):
                if time.monotonic() - start > CRAWL_SITE_BUDGET:
                    problems += [f"out of time: {u}" for u in links[i:]]
                    break
                sub, markdown, problem = await _fetch_page(crawler, sub_url, run_config)
                if problem:
                    problems.append(problem)
                    continue
                final = sub.redirected_url or sub_url
                # A sub-page that redirects home or off-site adds nothing.
                if page_key(final) in stored or site(final) != site(root_url):
                    continue
                stored.add(page_key(final))
                pages.append((final, markdown))

            joined = "\n\n".join(page_marker(u) + md for u, md in pages)
            return _logged(start, (url, joined, "; ".join(problems) or None))
        except Exception as exc:
            return _logged(start, (url, None, str(exc)))


# ── DB writes (called from main coroutine, no concurrency) ────────────────────

def _mark_crawled(url: str, markdown: str, note: str | None = None) -> None:
    """Also sends the site back to analysis, or a re-crawl would never be re-read."""
    with get_conn() as conn:
        conn.execute(
            """UPDATE authors
               SET crawl_status   = 'crawled',
                   markdown       = ?,
                   crawl_error    = ?,
                   analyze_status = 'pending',
                   analyze_error  = NULL,
                   rescanned      = 0,
                   crawled_at     = datetime('now'),
                   updated_at     = datetime('now')
               WHERE url = ?""",
            (markdown, note, url),
        )


def _mark_crawl_failed(url: str, error: str) -> None:
    with get_conn() as conn:
        conn.execute(
            """UPDATE authors
               SET crawl_status = 'failed',
                   crawl_error  = ?,
                   updated_at   = datetime('now')
               WHERE url = ?""",
            (error, url),
        )


def _without_problems_for(crawl_error: str, link: str) -> str | None:
    """crawl_error minus the entries about `link` (each ends in ": <url>")."""
    keep = [e for e in crawl_error.split("; ")
            if e and page_key(e.rsplit(": ", 1)[-1]) != page_key(link)]
    return "; ".join(keep) or None


def _mark_rescanned(
    url: str, page: tuple[str, str] | None, problem: str | None, link: str = ""
) -> None:
    """Record the one rescan. A good page is appended and sent to analysis, and
    the earlier problem for its link is dropped; a bad one is only noted."""
    with get_conn() as conn:
        if page:
            final, markdown = page
            error = conn.execute(
                "SELECT crawl_error FROM authors WHERE url = ?", (url,)
            ).fetchone()["crawl_error"] or ""
            conn.execute(
                """UPDATE authors
                   SET markdown       = markdown || ?,
                       crawl_error    = ?,
                       analyze_status = 'pending',
                       analyze_error  = NULL,
                       rescanned      = 1,
                       updated_at     = datetime('now')
                   WHERE url = ?""",
                ("\n\n" + page_marker(final) + markdown, _without_problems_for(error, link), url),
            )
            return
        error = conn.execute(
            "SELECT crawl_error FROM authors WHERE url = ?", (url,)
        ).fetchone()["crawl_error"] or ""
        if problem and problem not in error:
            error = f"{error}; {problem}" if error else problem
        conn.execute(
            """UPDATE authors
               SET crawl_error = ?, rescanned = 1, updated_at = datetime('now')
               WHERE url = ?""",
            (error or None, url),
        )


# ── Preflight ─────────────────────────────────────────────────────────────────

async def check_browser() -> str | None:
    """Launch and close the browser. Returns a problem, or None."""
    try:
        async with browser.open_crawler(AsyncWebCrawler, BrowserConfig(verbose=False)):
            pass
    except Exception as exc:  # Playwright raises its own Error subclass
        if "Executable doesn't exist" in str(exc):
            return "Headless browser is not installed. Run: crawl4ai-setup"
        return f"Browser failed to launch: {exc}"
    return None


# ── Second pass over blocked sites ────────────────────────────────────────────

def _own_identity() -> BrowserConfig:
    """Browser settings without crawl4ai's made-up identity.

    crawl4ai claims Chrome 116 on Linux in the request headers while scripts on
    the page see the real version and platform. WordPress.com's bot check reacts
    to that mismatch. Without it the browser says what it is, HeadlessChrome.
    That is not the main pass's setting because some other sites refuse any
    browser that says so.
    """
    config = BrowserConfig(verbose=False)
    config.user_agent = None
    config.headers.pop("sec-ch-ua", None)  # BrowserConfig derives it from the user agent
    return config


def _blocked_links(note: str | None) -> list[str]:
    return [e.removeprefix("blocked: ") for e in (note or "").split("; ") if e.startswith("blocked: ")]


async def _second_look(crawler, job, run_config, semaphore):
    """Retry what was blocked on one site: all of it if the homepage was, else
    only the blocked pages. job is a _crawl_one outcome, and so is the result."""
    url, markdown, note = job
    async with semaphore:
        start = time.monotonic()
        await asyncio.sleep(CRAWL_SECOND_PASS_PAUSE)
        if markdown is None:
            return await _crawl_one(crawler, url, run_config, nullcontext())
        for link in _blocked_links(note):
            if time.monotonic() - start > CRAWL_SITE_BUDGET:
                break
            stored = [url, *(u for u, _ in split_pages(markdown))]
            target = (url, link, {site(u) for u in stored}, {page_key(u) for u in stored})
            _, page, problem = await _rescan_one(crawler, target, run_config, nullcontext())
            if page:
                markdown += "\n\n" + page_marker(page[0]) + page[1]
            if not problem:
                note = _without_problems_for(note or "", link)
        return _logged(start, (url, markdown, note))


# ── Stage entry points ────────────────────────────────────────────────────────

async def _run_browser(
    items: list,
    worker: Callable[..., Awaitable],
    handle: Callable[[object], None],
    concurrency: int,
    browser_config: BrowserConfig | None = None,
) -> None:
    """Run worker(crawler, item, run_config, semaphore) for every item in one
    browser, calling handle(result) here in the main coroutine as each finishes.
    Workers never touch the DB; handle may."""
    run_config = CrawlerRunConfig(verbose=False, page_timeout=int(CRAWL_PAGE_TIMEOUT * 1000))
    semaphore = asyncio.Semaphore(concurrency)

    try:
        async with browser.open_crawler(
            AsyncWebCrawler, browser_config or BrowserConfig(verbose=False)
        ) as crawler:
            tasks = [
                asyncio.create_task(worker(crawler, item, run_config, semaphore))
                for item in items
            ]
            try:
                for coro in asyncio.as_completed(tasks):
                    handle(await coro)
            finally:
                # On Ctrl-C, stop the workers before the browser closes under them.
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        # Ctrl-C also kills Playwright's driver, so closing the browser fails.
        # Report the interrupt, not that error.
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError from None
        raise


async def crawl(concurrency: int | None = None, on_progress=None, batch_id: int | None = None,
                run_id: int | None = None) -> int:
    """on_progress("crawl", done, total) is called after every site of the first
    pass; batch_id limits the work to that ingestion's rows, run_id to a run's
    sites (it wins)."""
    where, params = scope(run_id, batch_id)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT url FROM authors WHERE crawl_status = 'pending'" + where, params,
        ).fetchall()

    urls = [r["url"] for r in rows]
    if not urls:
        print("No pending URLs to crawl.")
        return 0

    concurrency = concurrency or CRAWL_CONCURRENCY
    print(f"Crawling {len(urls)} author(s) (concurrency={concurrency})...")

    counts = {"succeeded": 0, "failed": 0}
    blocked: dict[str, tuple] = {}  # url -> first outcome, for the second pass
    lost: list[str] = []            # homepages to try again (isolated mode only)

    def handle(outcome: tuple[str, Optional[str], Optional[str]]) -> None:
        url, markdown, note = outcome
        if markdown is None:
            _mark_crawl_failed(url, note or "No successful pages returned")
            counts["failed"] += 1
        else:
            _mark_crawled(url, markdown, note)
            counts["succeeded"] += 1
        if _blocked_links(note):
            blocked[url] = outcome
        if browser.isolated() and markdown is None and _lost_connection(note):
            lost.append(url)
        completed = counts["succeeded"] + counts["failed"]
        if completed % 25 == 0:
            print(f"  {completed}/{len(urls)} complete …")
        if on_progress:
            on_progress("crawl", completed, len(urls))

    if on_progress:
        on_progress("crawl", 0, len(urls))
    await _run_browser(urls, _crawl_one, handle, concurrency)

    def handle_again(outcome: tuple[str, Optional[str], Optional[str]]) -> None:
        url, markdown, note = outcome
        if markdown is None:
            _mark_crawl_failed(url, note or "No successful pages returned")
        else:
            _mark_crawled(url, markdown, note)
            counts["failed"] -= 1
            counts["succeeded"] += 1
        if _blocked_links(note):
            blocked[url] = outcome
        if on_progress:
            on_progress("crawl", len(urls), len(urls))

    if lost:
        print(f"Trying {len(lost)} site(s) that lost the connection again...")
        try:
            await _run_browser(lost, _crawl_one, handle_again, min(concurrency, CRAWL_RECONNECT_CONCURRENCY))
        except Exception as exc:  # as below: the first pass stands
            print(f"Retry pass failed ({exc}); continuing.")
            logger.exception("Retry pass failed")

    cleared = 0

    def handle_second(outcome: tuple[str, Optional[str], Optional[str]]) -> None:
        """Save an improvement. Otherwise the first outcome stands."""
        nonlocal cleared
        url, markdown, note = outcome
        _, first_markdown, first_note = blocked[url]
        if markdown is None or (markdown, note) == (first_markdown, first_note):
            return
        _mark_crawled(url, markdown, note)
        cleared += not _blocked_links(note)
        if first_markdown is None:
            counts["failed"] -= 1
            counts["succeeded"] += 1

    if blocked:
        print(f"Trying {len(blocked)} blocked site(s) again, slowly, one at a time...")
        try:
            await _run_browser(list(blocked.values()), _second_look, handle_second, 1, _own_identity())
        except Exception as exc:  # a failed bonus step must not cost the first pass
            print(f"Second pass failed ({exc}); continuing.")
            logger.exception("Second pass failed")
        print(f"Second pass complete: {cleared} of {len(blocked)} no longer blocked.")

    print(f"Crawl complete: {counts['succeeded']} succeeded, {counts['failed']} failed.")
    return 0 if counts["succeeded"] else 1


# ── Rescan ────────────────────────────────────────────────────────────────────

def _rescan_target(url: str, markdown: str, link: str) -> tuple[str, set[str], set[str]] | None:
    """The page to fetch, with the sites and page keys already stored, or None.

    The link comes from the model, so it is untrusted: it must be http(s), on
    this site, written out in the stored text, and not a page we already have.
    """
    stored = [u for u, _ in split_pages(markdown)]
    try:
        sites = {site(u) for u in [url, *stored]}
        keys = {page_key(u) for u in [url, *stored]}
        if not links_on_page([link], markdown):
            return None
        if site(link) not in sites or page_key(link) in keys:
            return None
    except ValueError:  # an unparseable URL, e.g. "http://[x"
        return None
    return link, sites, keys


async def _rescan_one(crawler, job, run_config, semaphore):
    """Returns (url, page, problem). page is (final_url, markdown) if the fetch
    gained a new on-site page, and both are None if it gained nothing."""
    url, link, sites, keys = job
    async with semaphore:
        start = time.monotonic()
        result, markdown, problem = await _fetch_page(crawler, link, run_config)
        final = result.redirected_url or link if not problem else None
        gained = not problem and site(final) in sites and page_key(final) not in keys
        logger.info("%s: rescan %s (%.0f s)", url,
                    problem or ("new page stored" if gained else "nothing new"),
                    time.monotonic() - start)
        if problem:
            return url, None, problem
        return url, ((final, markdown) if gained else None), None


# Which rows rescan() may fetch a contact page for. One definition: runstate.has_work
# uses it too, to know whether a run still needs the browser and the model.
RESCAN_CANDIDATE = """crawl_status = 'crawled' AND analyze_status = 'done'
                 AND rescanned = 0 AND page_status = 'contact_page_missing'
                 AND COALESCE(contact_page_url, '') != ''
                 AND COALESCE(author_emails, '') = ''
                 AND COALESCE(rep_emails, '') = ''
                 AND COALESCE(check_emails, '') = ''"""


async def rescan(concurrency: int | None = None, on_progress=None, batch_id: int | None = None,
                 run_id: int | None = None) -> int:
    """Fetch, once, the contact page the model said it could not see.

    Returns how many sites got a new page. Those go back to 'pending' for
    analysis. Every candidate is marked rescanned, so none is tried twice.
    """
    where, params = scope(run_id, batch_id)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT url, markdown, contact_page_url, crawl_error FROM authors WHERE "
            + RESCAN_CANDIDATE + where,
            params,
        ).fetchall()

    jobs = []
    for row in rows:
        target = _rescan_target(row["url"], row["markdown"] or "", row["contact_page_url"].strip())
        if target:
            link, sites, keys = target
            if page_key(link) in map(page_key, _blocked_links(row["crawl_error"])):
                continue  # it refused the second pass too; don't come back under another name
            jobs.append((row["url"], link, sites, keys))
    if not jobs:
        return 0

    concurrency = concurrency or CRAWL_CONCURRENCY
    print(f"Rescanning {len(jobs)} contact page(s) (concurrency={concurrency})...")

    gained = 0
    links = {job[0]: job[1] for job in jobs}

    def handle(outcome) -> None:
        nonlocal gained
        url, page, problem = outcome
        _mark_rescanned(url, page, problem, links[url])
        gained += page is not None
        done[0] += 1
        if on_progress:
            on_progress("rescan", done[0], len(jobs))

    done = [0]
    if on_progress:
        on_progress("rescan", 0, len(jobs))
    await _run_browser(jobs, _rescan_one, handle, concurrency)

    print(f"Rescan complete: {gained} new page(s) of {len(jobs)}.")
    return gained
