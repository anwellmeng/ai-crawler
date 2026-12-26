"""The collect phase of a job: read award editions and report the authors' websites.

worker.run_job calls it, and holds the proxy, the sandbox, the signals and the
logs as for a crawl. One edition at a time, with the desktop's own engine and the
recipe the job was started with; the service decides what is kept of a report
and what state the edition is in. An edition has limits of time, pages and
traffic: past them every further page fails, so the engine ends by itself and
what it found is kept.

It reads strangers' pages: no keys, no database.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace

from bs4 import BeautifulSoup

from ..collect import SAMPLE_SIZE
from ..crawl import check_page
from ..scrapers import engine
from ..scrapers.fetch import FetchError
from ..scrapers.recipe import Seeds, load_recipe
from .asking import REFUSALS, REFUSED_PAGE
from .worker import JOB_BATCH_BYTES, LOGGER, Rejected, Superseded, _clean, _Job

logger = logging.getLogger(LOGGER)

RESERVE = 120.0                          # seconds of the job's time kept for reporting
MAX_ADDRESS = 2_000
_LIMIT = "the limit for one edition was reached"


def _visible_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def is_bot_wall(page) -> bool:
    """A page that was served and says the site doesn't want us."""
    return check_page(_visible_text(page.html), page.status) == "blocked"


class _Limited:
    """The recipe's fetcher for one edition: counts pages, notes refusals and
    ends the reading at the limits."""

    def __init__(self, inner, job: "Collect", until: float) -> None:
        self.inner, self.job, self.until = inner, job, until
        self.asked = 0
        self.refused: set[str] = set()
        self.limited = False

    def _over(self):
        self.limited = True
        return FetchError(_LIMIT)

    async def fetch(self, url: str):
        left = self.until - asyncio.get_running_loop().time()
        if left <= 0 or self.asked >= self.job.claim["edition_pages"] \
                or self.job.guard.bytes_moved >= self.job.claim["max_bytes"]:
            raise self._over()
        self.asked += 1
        try:
            page = await asyncio.wait_for(self.inner.fetch(url), left)  # a page that trickles in for ever
        except TimeoutError:
            raise self._over() from None
        except FetchError as exc:
            if exc.status in REFUSALS:
                self.refused.add(url)
            raise
        if is_bot_wall(page):
            self.refused.add(url)
            raise FetchError(REFUSED_PAGE)
        self.job.pages_read += 1
        self.job.memory.read()
        return page


class Collect(_Job):
    """A collect attempt: the editions of `editions`, as the service listed them."""

    def __init__(self, coordinator, claim, guard, heartbeat_every, stop, editions: list[dict]) -> None:
        super().__init__(coordinator, claim, guard, heartbeat_every, stop)
        self.editions = editions
        self.pages_read = 0                    # of the edition being read
        self.ends: str | None = None           # why no further edition is begun
        self.reporting_one: asyncio.Task | None = None

    def over_budget(self) -> bool:
        """Only once the edition is reported: until then the fetcher sees to it."""
        return self.ends == "failed"

    async def beat(self) -> dict:
        return await self.coordinator.heartbeat(self.pages_read, 0)

    async def stage(self, progress) -> None:
        loop = asyncio.get_running_loop()
        until = self.started + self.claim["max_seconds"] - RESERVE
        for edition in self.editions:
            if self.stop.reason:
                return
            if self.guard.bytes_moved >= self.claim["max_bytes"]:
                break
            if loop.time() >= until:
                self.ends = "out_of_time"
                return
            if not await self._edition(edition, until):
                return
        if self.guard.bytes_moved >= self.claim["max_bytes"]:
            self.ends = "failed"

    def _prepare(self, edition: dict):
        recipe = load_recipe(edition["recipe"])
        recipe = replace(recipe, seeds=Seeds(urls=tuple(edition["urls"])),
                         concurrency=min(recipe.concurrency, self.claim["concurrency"]))
        return recipe, engine.make_fetcher(recipe.fetcher, recipe.concurrency, recipe.delay)

    async def _edition(self, edition: dict, until: float) -> bool:
        """Read and report one edition. False: the job is to stop."""
        n = edition["n"]
        recipe = fetcher = None
        try:
            recipe, fetcher = self._prepare(edition)
        except Exception as exc:
            logger.error("an edition could not be prepared: %s", type(exc).__name__)
        if fetcher is not None:  # a browser that won't start ends the attempt, not the edition
            await fetcher.__aenter__()
        try:
            self.pages_read = 0
            if (await self.coordinator.begin(n)).get("stop"):
                self.stop("stopped")
                return False
            item = self._failed(n) if fetcher is None else await self._read(edition, recipe, fetcher, until)
        finally:
            if fetcher is not None:
                try:
                    await fetcher.close()
                except Exception as exc:
                    logger.warning("could not close the fetcher: %s", type(exc).__name__)
        # Shielded: a stop drops the edition being read, not one that has been.
        self.reporting_one = asyncio.ensure_future(self._report_edition(item))
        reply = await asyncio.shield(self.reporting_one)
        if reply.get("stop"):
            self.stop("stopped")
            return False
        return True

    async def _read(self, edition: dict, recipe, fetcher, until: float) -> dict:
        until = min(until, asyncio.get_running_loop().time() + self.claim["edition_seconds"])
        limited = _Limited(fetcher, self, until)
        try:
            result = await engine.run_recipe(recipe, limited, sample=SAMPLE_SIZE if edition["sample"] else None,
                                             progress=lambda line: None)
            return self._item(edition["n"], result, limited)
        except Exception as exc:
            logger.error("an edition could not be read: %s", type(exc).__name__)
            return self._failed(edition["n"])

    def _item(self, n: int, result, limited: _Limited) -> dict:
        pairs, size, cut = [], 0, False
        for url, source in result.pairs:
            if len(url) > MAX_ADDRESS or len(source) > MAX_ADDRESS:
                continue
            pair = [_clean(url), _clean(source)]
            size += len(json.dumps(pair, ensure_ascii=False).encode()) + 2
            if len(pairs) >= self.claim["max_pairs"] or size > JOB_BATCH_BYTES:
                cut = True
                break
            pairs.append(pair)
        return {"n": n, "pairs": pairs, "pages_read": self.pages_read,
                "failed_pages": sum(reason != _LIMIT for _, reason in result.failed),
                "refused_pages": len(limited.refused), "limited": limited.limited or cut}

    def _failed(self, n: int) -> dict:
        """The report for an edition this container couldn't read."""
        return {"n": n, "pairs": [], "pages_read": 0, "failed_pages": 0, "refused_pages": 0,
                "limited": False, "broken": True}

    async def _report_edition(self, item: dict) -> dict:
        reply: dict = {}
        for version in (item, self._failed(item["n"])):
            try:
                reply = await self.coordinator.collected(version)
                self.sent[item["n"]] = True
                break
            except Rejected:
                logger.warning("a report was refused")
        return reply

    async def report(self) -> None:
        """Editions are reported as they are read; this only waits for the end."""
        while not self.closing:
            await self.wake.wait()
            self.wake.clear()

    async def flush(self, crawl_done: bool = False) -> None:
        if self.reporting_one is not None and not self.reporting_one.done():
            await asyncio.shield(self.reporting_one)

    async def _wind_down(self, crawling, reporting):
        if crawling.done() and not crawling.cancelled() and isinstance(crawling.exception(), Superseded):
            return "superseded", None
        outcome, error = await super()._wind_down(crawling, reporting)
        if outcome == "done":  # the stage returned by itself, but not because all is read
            outcome = self.ends or self.stop.reason or "done"
        return outcome, error
