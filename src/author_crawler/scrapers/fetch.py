"""Page fetchers for the scraper engine.

Two implementations behind one interface: `RequestsFetcher` (plain HTTP, fast,
for server-rendered sites) and `BrowserFetcher` (crawl4ai, for sites that need
JavaScript). Both limit simultaneous requests and keep a minimum interval
between requests to the same host, so a recipe cannot hammer an award site.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol

import requests
from crawl4ai import AsyncWebCrawler
from crawl4ai.async_configs import BrowserConfig, CrawlerRunConfig

from .. import browser
from ..config import CRAWL_PAGE_TIMEOUT
from ..utils import site

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; author-crawler/1.0)"
REQUEST_TIMEOUT = 20.0   # seconds
RETRY_DELAY = 2.0        # seconds before the one retry


class FetchError(Exception):
    """A page could not be fetched. `reason` is short and fit to print."""

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status  # HTTP status when there was one


@dataclass(frozen=True)
class Page:
    url: str          # as requested
    final_url: str    # after redirects
    status: int | None
    html: str


class Fetcher(Protocol):
    async def fetch(self, url: str) -> Page: ...
    async def close(self) -> None: ...
    async def __aenter__(self) -> "Fetcher": ...
    async def __aexit__(self, *exc: Any) -> None: ...


class _PoliteFetcher:
    """Shared politeness: at most `concurrency` requests at once and at least
    `delay` seconds between request starts to one host.

    Waiting for the host's turn happens before taking a concurrency slot, so a
    slow host cannot occupy slots that other hosts could use.
    """

    def __init__(
        self,
        concurrency: int,
        delay: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.delay = delay
        self._slots = asyncio.Semaphore(concurrency)
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._next_start: dict[str, float] = {}
        self._clock = clock
        self._sleep = sleep

    async def fetch(self, url: str) -> Page:
        await self._wait_for_host(url)
        async with self._slots:
            return await self._fetch(url)

    async def _wait_for_host(self, url: str) -> None:
        if self.delay <= 0:
            return
        host = site(url)
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self._next_start.get(host, 0.0) - self._clock()
            if wait > 0:
                await self._sleep(wait)
            self._next_start[host] = self._clock() + self.delay

    async def _fetch(self, url: str) -> Page:  # pragma: no cover - overridden
        raise NotImplementedError

    async def close(self) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()


class RequestsFetcher(_PoliteFetcher):
    """Plain HTTP GET in a worker thread. One retry after a pause on a connection
    error, timeout, 429 or 5xx; other 4xx are final."""

    def __init__(self, concurrency: int = 5, delay: float = 0.0, **kwargs: Any) -> None:
        super().__init__(concurrency, delay, **kwargs)
        self._session = requests.Session()
        self._session.headers["User-Agent"] = USER_AGENT
        browser.configure_session(self._session)

    async def _fetch(self, url: str) -> Page:
        return await asyncio.to_thread(self._get_with_retry, url)

    def _get_with_retry(self, url: str) -> Page:
        try:
            return self._get_once(url)
        except FetchError as exc:
            if not _worth_retrying(exc):
                raise
            logger.info("retrying %s after: %s", url, exc.reason)
        time.sleep(RETRY_DELAY)
        return self._get_once(url)

    def _get_once(self, url: str) -> Page:
        try:
            response = self._session.get(url, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            raise FetchError(f"HTTP {response.status_code}", status=response.status_code)
        return Page(url=url, final_url=response.url or url, status=response.status_code, html=response.text)

    async def close(self) -> None:
        self._session.close()


def _worth_retrying(exc: FetchError) -> bool:
    """Connection errors and timeouts (no status), 429 and 5xx."""
    return exc.status is None or exc.status == 429 or exc.status >= 500


class BrowserFetcher(_PoliteFetcher):
    """Loads pages in one shared headless browser (crawl4ai).

    crawl4ai's `status_code` is the first hop's status, so any redirect reads
    301: only 400 and up counts as a failure here.
    """

    def __init__(self, concurrency: int = 5, delay: float = 0.0, **kwargs: Any) -> None:
        super().__init__(concurrency, delay, **kwargs)
        self._crawler: AsyncWebCrawler | None = None
        self._run_config = CrawlerRunConfig(verbose=False, page_timeout=int(CRAWL_PAGE_TIMEOUT * 1000))

    async def __aenter__(self):
        await self._start()
        return self

    async def _start(self) -> AsyncWebCrawler:
        if self._crawler is None:
            crawler = browser.open_crawler(AsyncWebCrawler, BrowserConfig(verbose=False))
            try:
                await crawler.start()
            except Exception as exc:  # Playwright's "executable doesn't exist" and friends
                first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
                raise FetchError(f"could not start the browser ({first_line}); run crawl4ai-setup") from exc
            self._crawler = crawler
        return self._crawler

    async def _fetch(self, url: str) -> Page:
        crawler = await self._start()
        try:
            result = await crawler.arun(url=url, config=self._run_config)
        except Exception as exc:  # crawl4ai raises its own and Playwright's errors
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc
        status = getattr(result, "status_code", None)
        if status is not None and status >= 400:
            raise FetchError(f"HTTP {status}", status=status)
        if not result.success:
            raise FetchError(result.error_message or "load failed")
        return Page(url=url, final_url=result.redirected_url or url, status=status, html=result.html or "")

    async def close(self) -> None:
        crawler, self._crawler = self._crawler, None
        if crawler is not None:
            await crawler.close()


def make_fetcher(kind: str, concurrency: int, delay: float) -> Fetcher:
    """The fetcher a recipe's `fetcher` field names."""
    if kind == "requests":
        return RequestsFetcher(concurrency, delay)
    if kind == "browser":
        return BrowserFetcher(concurrency, delay)
    raise ValueError(f"unknown fetcher {kind!r}")
