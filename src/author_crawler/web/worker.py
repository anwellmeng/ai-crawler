"""The hosted crawl job: claim some sites, run the usual crawl(), report back.

Two contracts, one job: the pilot's (/internal/attempts/, `run`) and the job
system's (/internal/work/, `run_job`, started with the argument "jobs"), which
does a crawl or a rescan phase, a collect (web/collect_worker.py) or a discover
(web/discover_worker.py). In the second the sites are named by number,
only finished results are sent, and a stop asked for by the person ("stopped")
is told from a container being shut down, after which the job goes on.

It opens pages written by strangers, so it holds no database and no keys: all it
has is a token for this one attempt, and all it can do with it is talk to the
coordinator. The pipeline's own code needs a database, so each attempt gets a
throwaway SQLite file with only its own sites in it. The coordinator's store is
the truth: results are sent as they arrive, so a job that is killed loses only
what it was working on, and the next one is given what isn't final yet.

    COORDINATOR_URL=... ATTEMPT_ID=... ATTEMPT_TOKEN=... python3 -m author_crawler.web.worker [jobs]

The logs name no visited site (see _private_output). Exit code: 0 done, stopped or out of time,
1 failed, 2 not configured, 3 superseded (another job has the attempt now).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import json
import logging
import os
import signal
import sys
import tempfile
import threading
from pathlib import Path

import httpx

from .. import browser, db
from ..config import HOSTED_MARKDOWN_LIMIT
from .netguard import NetGuard

# Named outright: run with -m, __name__ is "__main__", and only this logger's text is shown.
LOGGER = "author_crawler.web.worker"
logger = logging.getLogger(LOGGER)

RETRY_FOR = 60.0       # seconds a call is retried before giving up
BATCH_SITES = 10
BATCH_BYTES = 4_000_000
SHUTDOWN = 7.5         # seconds to report in after a stop; Cloud Run kills at 10
FINISH_RESERVE = 2.0   # of those, kept for the finish call
CRAWL_CANCEL = 3.0     # of those, the most the browser gets to close
FLUSH_EVERY = 10.0     # job system: seconds results gather before they are sent, so saves are few
JOB_BATCH_BYTES = 8_000_000   # job system: of JSON as sent; the service takes 12 MB
REFUSED = "the report for this website couldn't be accepted"
_QUIET = ("author_crawler.crawl", "author_crawler.web.netguard",
          "author_crawler.scrapers.engine", "author_crawler.scrapers.fetch", "author_crawler.scrapers.discover")
_PEAK_FILES = (("cgroup v2", Path("/sys/fs/cgroup/memory.peak")),
               ("cgroup v1", Path("/sys/fs/cgroup/memory/memory.max_usage_in_bytes")))
_PROC = Path("/proc")
_out = None  # where the JSON lines go once main() has taken stdout away; None: sys.stdout


class Superseded(Exception):
    """The attempt is no longer ours: stop at once and send nothing more."""


class CoordinatorError(Exception):
    """The coordinator couldn't be reached, or refused what was sent."""


class Rejected(CoordinatorError):
    """What was sent can't be taken (too large, or not valid)."""


class Coordinator:
    routes = "attempts"

    def __init__(self, base_url: str, attempt_id: str, token: str, *,
                 transport: httpx.AsyncBaseTransport | None = None,
                 retry_for: float = RETRY_FOR) -> None:
        self.attempt_id = attempt_id
        self.generation: int | None = None
        self._retry_for = retry_for
        # trust_env=False: this is the one thing that must not go through a proxy.
        self._client = httpx.AsyncClient(
            base_url=f"{base_url.rstrip('/')}/internal/{self.routes}/{attempt_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0, trust_env=False, transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def claim(self) -> dict:
        reply = await self._post("/claim", {})
        self.generation = reply["generation"]
        return reply

    async def sites(self, sites: list[dict]) -> dict:
        return await self._post("/sites", {"generation": self.generation, "sites": sites})

    async def heartbeat(self, stats: dict) -> dict:
        return await self._post("/heartbeat", {"generation": self.generation, "stats": stats})

    async def finish(self, outcome: str, error: str | None, stats: dict) -> dict:
        return await self._post("/finish", {"generation": self.generation, "outcome": outcome,
                                            "error": error, "stats": stats})

    async def _post(self, path: str, body: dict) -> dict:
        loop = asyncio.get_running_loop()
        give_up = loop.time() + self._retry_for
        wait = 1.0
        while True:
            try:
                response = await self._client.post(path, json=body)
            except httpx.TransportError as exc:
                problem = type(exc).__name__
            else:
                status = response.status_code
                if status in (401, 409):
                    raise Superseded(f"HTTP {status}")
                if status < 300:
                    return response.json()
                problem = f"HTTP {status}"
                if status in (413, 422):
                    raise Rejected(f"{path}: {problem}")
                if status != 429 and status < 500:
                    raise CoordinatorError(f"{path}: {problem}")
            if loop.time() + wait > give_up:
                raise CoordinatorError(f"{path}: {problem}")
            await asyncio.sleep(wait)
            wait = min(wait * 2, 16.0)


class JobCoordinator(Coordinator):
    """The job system's routes (web/internal.py)."""

    routes = "work"

    async def pages(self, after: int) -> dict:
        return await self._post("/sites", {"generation": self.generation, "after": after})

    async def all_sites(self) -> list[dict]:
        found, after = [], 0
        while after is not None:
            reply = await self.pages(after)
            found += reply["sites"]
            after = reply["next"]
        return found

    async def editions(self) -> list[dict]:
        return (await self._post("/editions", {"generation": self.generation}))["editions"]

    async def begin(self, n: int) -> dict:
        return await self._post("/begin", {"generation": self.generation, "n": n})

    async def collected(self, item: dict) -> dict:
        return await self._post("/collected", {"generation": self.generation, **item})

    async def discovery(self) -> dict:
        return await self._post("/discovery", {"generation": self.generation})

    async def saved(self, after: int) -> dict:
        return await self._post("/saved", {"generation": self.generation, "after": after})

    async def page(self, row: dict) -> dict:
        return await self._post("/page", {"generation": self.generation, **row})

    async def asked(self, question: dict) -> dict:
        return await self._post("/asked", {"generation": self.generation, "question": question})

    async def found(self, report: dict) -> dict:
        return await self._post("/found", {"generation": self.generation, **report})

    async def sending(self, sites: list[dict], probes: int) -> dict:
        return await self._post("/sending", {"generation": self.generation, "sites": sites, "probes": probes})

    async def results(self, results: list[dict], released: list[int] = (), probes: list[dict] = ()) -> dict:
        return await self._post("/results", {"generation": self.generation, "results": results,
                                             "released": list(released), "probes": list(probes)})

    async def heartbeat(self, done: int, total: int) -> dict:
        return await self._post("/heartbeat", {"generation": self.generation, "done": done, "total": total})

    async def finish(self, outcome: str, error: str | None) -> dict:
        return await self._post("/finish", {"generation": self.generation, "outcome": outcome, "error": error})


def by_size(entries, item_of, count: int):
    """Entries in batches of at most `count`, none much over JOB_BATCH_BYTES as JSON."""
    batch, size = [], 0
    for entry in entries:
        length = len(json.dumps(item_of(entry), ensure_ascii=False).encode("utf-8", "replace"))
        if batch and (len(batch) >= count or size + length > JOB_BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(entry)
        size += length
    if batch:
        yield batch


async def one_at_a_time(send, items: list[dict], smallest) -> list[dict]:
    """A refused batch, item by item. One still refused is replaced by the smallest
    valid report for it, so that one site never costs the attempt or is tried for
    ever. Returns the replies."""
    replies = []
    for item in items:
        for version in (item, smallest(item)):
            try:
                replies.append(await send([version]))
                break
            except Rejected:
                logger.warning("a report was refused")
    return replies


def _clean(text: str | None) -> str | None:
    """Text a database and JSON both accept: no NUL, no lone surrogates."""
    if text is None:
        return None
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _rss_bytes() -> int:
    """The resident memory of every process in the container, now. Shared pages are
    counted once per process, so this overstates."""
    pages = 0
    for entry in _PROC.glob("[0-9]*/statm"):
        try:
            pages += int(entry.read_text().split()[1])
        except (OSError, ValueError, IndexError):  # the process has just gone
            pass
    return pages * os.sysconf("SC_PAGE_SIZE")


class _PeakMemory:
    """The kernel's high-water mark where there is one. Cloud Run has neither file,
    so there it is the largest of the samples taken."""

    def __init__(self) -> None:
        self.sampled = 0

    def read(self) -> tuple[int | None, str | None]:
        """(MB, where it came from)."""
        for source, path in _PEAK_FILES:
            try:
                return int(path.read_text()) // (1024 * 1024), source
            except (OSError, ValueError):
                pass
        self.sampled = max(self.sampled, _rss_bytes())
        if not self.sampled:
            return None, None
        return self.sampled // (1024 * 1024), "process rss"


class _Job:
    """One claimed attempt: the crawl, the reporting beside it and the ways to stop."""

    def __init__(self, coordinator: Coordinator, claim: dict, guard: NetGuard,
                 heartbeat_every: float, stop: "_Stop") -> None:
        self.coordinator = coordinator
        self.claim = claim
        self.guard = guard
        self.heartbeat_every = heartbeat_every
        self.stop = stop
        self.started = asyncio.get_running_loop().time()
        self.sent: dict[str, tuple] = {}  # url -> what was last sent
        self.final: set[str] = set()      # urls sent as final; nothing changes them
        self.wake = asyncio.Event()
        self.closing = False
        self.memory = _PeakMemory()

    def over_budget(self) -> bool:
        limit = self.claim.get("max_bytes")
        return limit is not None and self.guard.bytes_moved >= limit

    def stats(self) -> dict:
        peak, source = self.memory.read()
        return {"seconds": round(asyncio.get_running_loop().time() - self.started, 1),
                "sites_sent": len(self.sent), "bytes": self.guard.bytes_moved,
                "refused": dict(self.guard.refused), "peak_memory_mb": peak, "peak_memory_source": source}

    # ── Results ───────────────────────────────────────────────────────────────

    def _changed(self, crawl_done: bool):
        """(url, what, item) for every finished site not yet sent as it is now."""
        from ..crawl import _blocked_links, _lost_connection

        over = self.over_budget()
        with db.get_conn() as conn:
            rows = conn.execute("SELECT url, crawl_status, crawl_error FROM authors "
                                "WHERE crawl_status != 'pending' ORDER BY rowid").fetchall()
        for row in rows:
            url, status, error = row["url"], row["crawl_status"], row["crawl_error"]
            if url in self.final:
                continue
            # Past the byte budget everything is refused, so a failure says nothing
            # about the site and a page set may be short: leave both for next time.
            if over and status == "failed":
                continue
            with db.get_conn() as conn:
                markdown = conn.execute("SELECT markdown FROM authors WHERE url = ?",
                                        (url,)).fetchone()["markdown"]
            # A failed re-crawl keeps earlier text in the row; it isn't this result.
            markdown = _clean(markdown[:BATCH_BYTES]) if status == "crawled" and markdown else None
            # A later pass of crawl() may still read a blocked or a dropped site.
            unsettled = _blocked_links(error) or (status == "failed" and _lost_connection(error))
            final = not over and (crawl_done or not unsettled)
            what = (status, hashlib.sha256((markdown or "").encode()).digest(), error, final)
            if self.sent.get(url) != what:
                yield url, what, {"url": url, "status": status, "markdown": markdown,
                                  "error": _clean(error), "final": final}

    async def flush(self, crawl_done: bool = False) -> None:
        batch, size = [], 0
        for url, what, item in self._changed(crawl_done):
            length = len((item["markdown"] or "").encode())
            if batch and (len(batch) >= BATCH_SITES or size + length > BATCH_BYTES):
                await self._send(batch)
                batch, size = [], 0
            batch.append((url, what, item))
            size += length
        if batch:
            await self._send(batch)

    async def _send(self, batch: list) -> None:
        reply = await self.coordinator.sites([item for _, _, item in batch])
        for url, what, item in batch:
            self.sent[url] = what
            if item["final"]:
                self.final.add(url)
        if reply.get("stop"):
            self.stop("stopped")

    async def report(self) -> None:
        while True:
            await self.wake.wait()
            self.wake.clear()
            await self.flush()
            if self.closing and not self.wake.is_set():
                return

    async def heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_every)
            try:
                reply = await self.beat()
            except Superseded:
                self.stop("superseded")
                return
            except Exception as exc:  # the next one may get through
                logger.warning("heartbeat failed: %s", type(exc).__name__)
                continue
            if reply.get("stop"):
                self.stop("stopped")

    async def beat(self) -> dict:
        return await self.coordinator.heartbeat(self.stats())

    # ── The job ───────────────────────────────────────────────────────────────

    async def stage(self, progress) -> None:
        from ..crawl import crawl

        await crawl(concurrency=self.claim["concurrency"], on_progress=progress)

    async def run(self) -> tuple[str, str | None]:
        """(outcome, error); "superseded" means nothing more may be sent."""

        def progress(stage: str, done: int, total: int) -> None:
            self.wake.set()
            self.memory.read()  # a short job may end before its first heartbeat
            if self.over_budget():
                self.stop("failed")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.claim["max_seconds"]
        with open(os.devnull, "w") as nowhere, contextlib.redirect_stdout(nowhere):
            crawling = asyncio.create_task(self.stage(progress))
            reporting = asyncio.create_task(self.report())
            beating = asyncio.create_task(self.heartbeat())
            halted = asyncio.create_task(self.stop.event.wait())
            try:
                while not (crawling.done() or reporting.done() or halted.done()):
                    await asyncio.wait({crawling, reporting, halted}, return_when=asyncio.FIRST_COMPLETED,
                                       timeout=max(0.0, min(1.0, deadline - loop.time())))
                    if self.over_budget():
                        self.stop("failed")
                    elif loop.time() >= deadline and not crawling.done():
                        self.stop("out_of_time")
                return await self._wind_down(crawling, reporting)
            finally:
                for task in (crawling, reporting, beating, halted):
                    task.cancel()
                await asyncio.wait({crawling, reporting, beating, halted}, timeout=0.5)

    async def _wind_down(self, crawling: asyncio.Task, reporting: asyncio.Task) -> tuple[str, str | None]:
        """Close the crawl and send what it finished."""
        error = None
        complete = crawling.done() and not crawling.cancelled() and crawling.exception() is None
        if reporting.done() and reporting.exception() is not None:
            problem = reporting.exception()
            if isinstance(problem, Superseded):
                return "superseded", None
            outcome, error = "failed", f"could not report results: {_first_line(problem)}"
        elif crawling.done() and crawling.exception() is not None:
            outcome, error = "failed", _first_line(crawling.exception())
        elif complete:
            outcome = "done"
        else:
            outcome = self.stop.reason or "failed"
        if self.stop.reason == "superseded":
            return "superseded", None
        if self.over_budget():
            outcome, error = "failed", "byte limit reached"
        if not crawling.done():
            crawling.cancel()
            await asyncio.wait({crawling}, timeout=CRAWL_CANCEL)

        self.closing = True
        self.wake.set()
        try:
            if not reporting.done():
                await self.stop.bounded(reporting, FINISH_RESERVE)
            await self.stop.bounded(self.flush(crawl_done=outcome == "done"), FINISH_RESERVE)
        except Superseded:
            return "superseded", None
        except Exception as exc:  # unsent sites stay unfinished, so say so
            outcome, error = "failed", f"could not report results: {_first_line(exc)}"
        return outcome, error


class _JobCrawl(_Job):
    """A crawl attempt of the job system."""

    def __init__(self, coordinator, claim, guard, heartbeat_every, stop, sites: list[dict],
                 flush_every: float) -> None:
        super().__init__(coordinator, claim, guard, heartbeat_every, stop)
        self.numbers = {s["url"]: s["n"] for s in sites}
        self.flush_every = flush_every
        self.ending = asyncio.Event()

    async def beat(self) -> dict:
        return await self.coordinator.heartbeat(len(self.sent), len(self.numbers))

    def _changed(self, crawl_done: bool):
        """Only what is finished, once. At the end a readable site that might
        still have improved is sent too; a failed one is left to be tried again."""
        for url, what, item in super()._changed(crawl_done):
            ready = item["final"] or (self.closing and item["status"] == "crawled" and not self.over_budget())
            if ready and url not in self.final:
                text, error = item["markdown"], item["error"]
                yield url, what, {"n": self.numbers[url], "status": item["status"],
                                  "markdown": text[:HOSTED_MARKDOWN_LIMIT] if text else None,
                                  "error": error[:2_000] if error else None}

    def smallest(self, item: dict) -> dict:
        return {"n": item["n"], "status": "failed", "markdown": None, "error": REFUSED}

    async def flush(self, crawl_done: bool = False) -> None:
        for batch in by_size(self._changed(crawl_done), lambda entry: entry[2], BATCH_SITES):
            await self._send(batch)

    async def _send(self, batch: list) -> None:
        items = [item for _, _, item in batch]
        try:
            replies = [await self.coordinator.results(items)]
        except Rejected:
            replies = await one_at_a_time(self.coordinator.results, items, self.smallest)
        for url, what, _ in batch:
            self.sent[url] = what
            self.final.add(url)
        if any(reply.get("stop") for reply in replies):
            self.stop("stopped")

    async def report(self) -> None:
        while True:
            await self.wake.wait()
            if not self.closing:  # let a few gather
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.ending.wait(), self.flush_every)
            self.wake.clear()
            await self.flush()
            if self.closing and not self.wake.is_set():
                return

    async def _wind_down(self, crawling, reporting):
        self.ending.set()
        return await super()._wind_down(crawling, reporting)


class _JobRescan(_JobCrawl):
    """A rescan attempt: crawl.rescan() over the sites as they are stored."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        sites = args[5]
        self.before = {s["url"]: (s["markdown"] or "", s["crawl_error"] or "") for s in sites}
        with db.get_conn() as conn:
            conn.executemany(
                "UPDATE authors SET crawl_status = 'crawled', analyze_status = 'done', "
                "page_status = 'contact_page_missing', markdown = ?, crawl_error = ?, contact_page_url = ? "
                "WHERE url = ?",
                [(s["markdown"], s["crawl_error"], s["contact_page_url"], s["url"]) for s in sites])

    def smallest(self, item: dict) -> dict:
        return {"n": item["n"], "url": None, "markdown": None, "problem": REFUSED}

    async def stage(self, progress) -> None:
        from ..crawl import rescan

        try:
            await rescan(concurrency=self.claim["concurrency"], on_progress=progress)
        except Exception as exc:  # as phases.run_phase: a failed bonus step must not cost the run
            logger.error("rescan failed: %s", type(exc).__name__)

    def _changed(self, crawl_done: bool):
        """What rescan did to each site; at the end, "nothing" for those it left."""
        from ..emails import split_pages

        with db.get_conn() as conn:
            rows = conn.execute("SELECT url, markdown, crawl_error, rescanned FROM authors ORDER BY rowid").fetchall()
        for row in rows:
            url = row["url"]
            if url in self.final or not (row["rescanned"] or crawl_done):
                continue
            markdown, error = self.before[url]
            page = split_pages((row["markdown"] or "")[len(markdown):])
            now = row["crawl_error"] or ""
            added = now[len(error):].lstrip("; ") if not page and now.startswith(error) else ""
            link, text = page[-1] if page else (None, None)
            if link and len(link) > 2_000:  # more than the service takes
                link, text, added = None, None, "the contact page's address was too long"
            yield url, ("rescanned",), {"n": self.numbers[url], "url": link,
                                        "markdown": _clean(text[:HOSTED_MARKDOWN_LIMIT]) if text else None,
                                        "problem": _clean(added[:2_000]) or None}


class _Stop:
    """The first reason to stop, and the time left to report in once there is one."""

    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.reason: str | None = None
        self.at = 0.0

    def __call__(self, reason: str) -> None:
        if self.reason is None:
            self.at = asyncio.get_running_loop().time()
        if self.reason is None or reason == "superseded":
            self.reason = reason
        self.event.set()

    async def bounded(self, work, reserve: float = 0.0):
        """Await `work`, but once stopped only until SHUTDOWN - reserve seconds after."""
        task = asyncio.ensure_future(work)
        loop = asyncio.get_running_loop()
        try:
            while not task.done():
                if self.reason is not None and loop.time() >= self.at + SHUTDOWN - reserve:
                    raise TimeoutError("no time left to report")
                await asyncio.wait({task}, timeout=0.2)
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=0.5)


def _first_line(exc: BaseException) -> str:
    lines = str(exc).strip().splitlines()
    return _clean(f"{type(exc).__name__}: {lines[0] if lines else ''}"[:500])


@contextlib.contextmanager
def _quiet_logs():
    """The pipeline logs a line per site; a hosted job's log must not list them."""
    def no_traceback(record: logging.LogRecord) -> bool:
        return not record.exc_info  # a traceback can carry an address

    before = []
    for name in _QUIET:
        log = logging.getLogger(name)
        before.append((log, log.level))
        log.setLevel(logging.WARNING)
        log.addFilter(no_traceback)
    try:
        yield
    finally:
        for log, level in before:
            log.setLevel(level)
            log.removeFilter(no_traceback)


@contextlib.contextmanager
def _scratch_db(urls: list[str]):
    """A database with just these sites, pending, for as long as the job runs."""
    with tempfile.TemporaryDirectory(prefix="crawl-job-") as folder, db.using(Path(folder) / "scratch.db"):
        db.init_db()
        with db.get_conn() as conn:
            conn.executemany("INSERT OR IGNORE INTO authors (url, batch_id) VALUES (?, 1)",
                             [(u,) for u in urls])
        yield


def _say(**line) -> None:
    print(json.dumps(line), file=_out, flush=True)


# ── What the process may write ────────────────────────────────────────────────
# Cloud Run keeps everything written to stdout and stderr, and the libraries put
# addresses in their messages (asyncio reports Playwright's `navigating to "..."`
# when a cancelled task is collected, which can be after run() has returned). So
# main() closes it for the life of the process; run() alone changes nothing.

def _withhold_details() -> None:
    """Every log record but our own becomes its exception's type and nothing more.
    Done where records are made, so it holds for handlers a library adds too."""
    make = logging.getLogRecordFactory()

    def record(*args, **kwargs) -> logging.LogRecord:
        made = make(*args, **kwargs)
        if made.name != LOGGER:
            kind = made.exc_info[0] if made.exc_info else None
            made.msg = f"{kind.__name__ if kind else 'message'} (details withheld)"
            made.args = None
        made.exc_info = made.exc_text = made.stack_info = None
        return made

    logging.setLogRecordFactory(record)


def _report_crash(kind) -> None:
    logging.getLogger("python").error("uncaught", exc_info=(kind, None, None))


def _loop_error(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    error = context.get("exception")
    logging.getLogger("asyncio").error("event loop error",
                                       exc_info=(type(error), None, None) if error else None)


def _private_output() -> None:
    """Keep private copies of stdout and stderr for the JSON lines and the scrubbed
    log, and give everything else (print, a library's own traceback, the browser's
    driver) nowhere to write."""
    global _out
    sys.stdout.flush()
    sys.stderr.flush()
    _out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    log = os.fdopen(os.dup(2), "w", encoding="utf-8")
    nowhere = os.open(os.devnull, os.O_WRONLY)
    os.dup2(nowhere, 1)
    os.dup2(nowhere, 2)
    os.close(nowhere)

    _withhold_details()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s",
                        stream=log, force=True)
    logging.captureWarnings(True)
    sys.excepthook = lambda kind, value, traceback: _report_crash(kind)
    sys.unraisablehook = lambda unraisable: _report_crash(unraisable.exc_type)
    threading.excepthook = lambda failed: _report_crash(failed.exc_type)


@contextlib.contextmanager
def _signals(stop: _Stop, reason: str):
    loop = asyncio.get_running_loop()
    handled = []
    for number in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(number, stop, reason)
            handled.append(number)
        except (NotImplementedError, RuntimeError, ValueError):  # not the main thread
            pass
    try:
        yield
    finally:
        for number in handled:
            loop.remove_signal_handler(number)


async def run_job(coordinator: JobCoordinator, *, resolve=None, connect=None,
                  heartbeat_every: float = 20.0, flush_every: float = FLUSH_EVERY) -> int:
    """Do one crawl, rescan, collect or discover attempt of the job system and return the exit code."""
    stop = _Stop()
    attempt = coordinator.attempt_id
    stats: dict = {}
    counts: collections.Counter = collections.Counter()
    generation, outcome, error = None, "failed", None
    with _signals(stop, "interrupted"), _quiet_logs():
        try:
            claim = await stop.bounded(coordinator.claim())
            generation = claim["generation"]
            phase = claim["phase"]  # editions or a discovery then, not sites
            if phase == "discover":
                work = await stop.bounded(coordinator.discovery())
                size = {"pages": work["pages"]}
            else:
                work = await stop.bounded(coordinator.editions() if phase == "collect" else coordinator.all_sites())
                size = {"editions" if phase == "collect" else "sites": len(work)}
                counts["claimed"] = len(work)
            _say(event="start", attempt=attempt, generation=generation, phase=phase, **size)
            if phase not in ("crawl", "rescan", "collect", "discover"):
                outcome = "cannot_start"
            elif not work:
                outcome = "done"
            elif stop.reason:
                outcome = stop.reason
            else:
                try:
                    guard = NetGuard(resolve=resolve, connect=connect, max_bytes=claim.get("max_bytes"))
                    async with guard:
                        browser.isolate(guard.url)
                        claim = {**claim, "max_seconds": claim["seconds_left"]}
                        if phase == "discover":
                            from .discover_worker import Discover

                            claim["max_seconds"] = min(claim["seconds_left"], claim["seconds"])
                            database, kind = contextlib.nullcontext(), Discover
                            options = (work,)
                        elif phase == "collect":
                            from .collect_worker import Collect

                            database, kind = contextlib.nullcontext(), Collect
                            options = (work,)
                        else:
                            database = _scratch_db([s["url"] for s in work])
                            kind = _JobCrawl if claim["phase"] == "crawl" else _JobRescan
                            options = (work, flush_every)
                        with database:
                            job = kind(coordinator, claim, guard, heartbeat_every, stop, *options)
                            try:
                                outcome, error = await job.run()
                            finally:
                                stats = job.stats()
                                counts["sent"] = len(job.sent)
                except Exception as exc:
                    outcome, error = "failed", _first_line(exc)
                finally:
                    browser.reset()
            if outcome != "superseded":
                # "interrupted": this container is being shut down, and the job goes on.
                await stop.bounded(coordinator.finish("failed" if outcome == "interrupted" else outcome, error))
        except Superseded:
            outcome = "superseded"
        except Exception as exc:  # the coordinator is out of reach
            logger.error("could not talk to the coordinator: %s", type(exc).__name__)
    _say(event="end", attempt=attempt, generation=generation, outcome=outcome, counts=dict(counts), stats=stats)
    return {"failed": 1, "cannot_start": 1, "superseded": 3}.get(outcome, 0)


async def run(coordinator: Coordinator, *, resolve=None, connect=None,
              heartbeat_every: float = 20.0) -> int:
    """Do one attempt and return the exit code. resolve and connect are NetGuard's,
    for tests only."""
    stop = _Stop()
    with _signals(stop, "stopped"), _quiet_logs():
        return await _attempt(coordinator, stop, resolve, connect, heartbeat_every)


async def _attempt(coordinator, stop, resolve, connect, heartbeat_every) -> int:
    attempt = getattr(coordinator, "attempt_id", None)  # for the log only
    generation = None  # until the claim gets through
    stats: dict = {}
    counts: collections.Counter = collections.Counter()
    outcome, error = "failed", None
    try:
        claim = await stop.bounded(coordinator.claim())
        urls = [s["url"] for s in claim["sites"]]
        generation = claim["generation"]
        _say(event="start", attempt=attempt, generation=generation, sites=len(urls))
        counts["claimed"] = len(urls)
        if not urls:
            outcome = "done"
        elif stop.reason:
            outcome = stop.reason
        else:
            try:
                guard = NetGuard(resolve=resolve, connect=connect, max_bytes=claim.get("max_bytes"))
                async with guard:
                    browser.isolate(guard.url)
                    with _scratch_db(urls):
                        job = _Job(coordinator, claim, guard, heartbeat_every, stop)
                        try:
                            outcome, error = await job.run()
                        finally:
                            stats = job.stats()
                            counts.update(what[0] for what in job.sent.values())
            except Exception as exc:
                outcome, error = "failed", _first_line(exc)
            finally:
                browser.reset()
        if outcome != "superseded":
            await stop.bounded(coordinator.finish(outcome, error, stats))
    except Superseded:
        outcome = "superseded"
    except Exception as exc:  # the coordinator is out of reach
        logger.error("could not talk to the coordinator: %s", type(exc).__name__)
        # A stop before the claim got through leaves nothing to report.
        outcome = "stopped" if stop.reason == "stopped" and generation is None else "failed"
    _say(event="end", attempt=attempt, generation=generation, outcome=outcome,
         counts=dict(counts), stats=stats)
    return {"failed": 1, "superseded": 3}.get(outcome, 0)


def main(argv: list[str] | None = None) -> int:
    jobs = (sys.argv[1:] if argv is None else argv) == ["jobs"]
    names = ("COORDINATOR_URL", "ATTEMPT_ID", "ATTEMPT_TOKEN")
    values = [os.environ.get(n, "").strip() for n in names]
    # Out of the environment before anything starts a child process (the browser).
    os.environ.pop("ATTEMPT_TOKEN", None)
    missing = [n for n, v in zip(names, values) if not v]
    if missing:
        print(f"Error: {', '.join(missing)} must be set.", file=sys.stderr)
        return 2
    _private_output()

    async def go() -> int:
        # It stays on the loop, so it also covers what asyncio.run() closes.
        asyncio.get_running_loop().set_exception_handler(_loop_error)
        coordinator = (JobCoordinator if jobs else Coordinator)(*values)
        try:
            return await (run_job if jobs else run)(coordinator)
        finally:
            await coordinator.aclose()

    return asyncio.run(go())


if __name__ == "__main__":
    # Through the module's own name, so that collect_worker's import of it is
    # this one and its exceptions are the ones caught.
    from .worker import main as _main

    raise SystemExit(_main())
