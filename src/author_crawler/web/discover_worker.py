"""The discover phase of a job: work out how to read a new award site.

worker.run_job calls it, and holds the proxy, the sandbox, the signals and the
logs as for a crawl. It runs the desktop's own discovery, or its correction
check, with three differences:

- every page is saved to the service before it is used, and a saved page is
  never fetched again;
- a question discovery asks is answered from the answers the service holds, and
  one that has none ends this attempt: the next starts again from the saved
  pages, so it reaches the same question and has the answer;
- there is no Claude here.

It reads strangers' pages: no keys, no database. The service decides what of a
report is kept.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from .. import discovering
from ..scrapers import discover as dsc
from ..scrapers.fetch import FetchError, Page
from . import asking
from .collect_worker import is_bot_wall
from .worker import LOGGER, Rejected, Superseded, _clean, _Job

logger = logging.getLogger(LOGGER)

PAGE_SECONDS = 120.0       # for one page, however slowly it arrives


class _Halt(Exception):
    """This attempt can read no more."""


class _Question(Exception):
    def __init__(self, question: dict) -> None:
        super().__init__("a question")
        self.question = question


def _short(items, limit: int) -> list:
    return list(items or [])[:limit]


def _cut(text, limit: int) -> str:
    return (_clean(str(text or "")) or "")[:limit]


def _trim(question: dict) -> tuple[dict, dict]:
    """(what the service is sent, {page: the places discovery had its links at})."""
    places: dict = {}

    def links(page, given, extra) -> list[dict]:
        kept = [(i, link) for i, link in enumerate(given) if asking.address(link["url"])][:asking.ASK_LINKS]
        places[page] = [i for i, _ in kept]
        return [{"url": link["url"], **extra(link)} for _, link in kept]

    text = _cut(question["text"], asking.LINE)
    if question["kind"] == "extract":
        pages = [{"page": p["page"], "title": _cut(p["title"], asking.TITLE), "links": links(
            p["page"], p["links"], lambda link: {
                "text": _cut(link["text"], asking.LINK_TEXT), "label": _cut(link["label"], asking.LINK_TEXT),
                "context": _cut(link["context"], asking.CONTEXT)})}
            for p in question["pages"]][:asking.ASK_PAGES]
        return {"kind": "extract", "text": text, "pages": pages}, places
    page = question["page"]
    return {"kind": "structure", "text": text, "page": page, "title": _cut(question["title"], asking.TITLE),
            "links": links(page, question["links"], lambda link: {
                "text": _cut(link["text"], asking.LINK_TEXT), "in_chrome_region": link["in_chrome_region"]})}, places


class _Stored(discovering.WindowAsker):
    """The window's asker, answered from what the person has said so far."""

    def __init__(self, answers: list[dict]) -> None:
        self.answers = {a["id"]: a["value"] for a in answers}

    async def _ask(self, question: dict):
        shown, places = _trim(question)
        name = asking.question_id(shown)
        if name not in self.answers:
            raise _Question(shown)
        value = self.answers[name]
        if question["kind"] == "extract":
            return {page: places[page][i] if i >= 0 else -1 for page, i in value.items() if page in places}
        return places[question["page"]][value] if value >= 0 else -1


def _as_page(row: dict) -> Page:
    """A saved row as the fetcher gave it: the page, or its error."""
    if row["error"] is not None:
        raise FetchError(row["error"], row["error_status"])
    return Page(url=row["url"], final_url=row["final_url"], status=row["status"], html=row["html"])


def _failure(kind: str, url: str, reason: str, status: int | None = None) -> dict:
    return {"fetcher": kind, "url": url, "final_url": None, "status": None, "html": None,
            "error": _cut(reason, asking.MAX_ERROR) or "the page could not be read", "error_status": status}


def _status(value) -> int | None:
    return value if isinstance(value, int) and 0 <= value <= 999 else None


class _Saved:
    """One of discovery's fetchers, under its cache and budget: a saved page as it
    was saved, else a real one, saved before it is handed on."""

    def __init__(self, kind: str, inner, job: "Discover") -> None:
        self.kind, self.inner, self.job = kind, inner, job

    async def fetch(self, url: str) -> Page:
        row = self.job.saved.get((self.kind, url))
        if row is None:
            if not asking.address(url):
                raise FetchError("not an address that can be read")
            row = await self.job.keep(await self._read(url))
        return _as_page(row)

    async def _read(self, url: str) -> dict:
        self.job.check_room()
        try:
            page = await asyncio.wait_for(self.inner.fetch(url), PAGE_SECONDS)
        except TimeoutError:
            row = _failure(self.kind, url, "the page took too long")
        except FetchError as exc:
            if exc.reason.startswith("could not start the browser"):
                self.job.halt("cannot_start")
            row = _failure(self.kind, url, exc.reason, _status(exc.status))
        else:
            if is_bot_wall(page):
                row = _failure(self.kind, url, asking.REFUSED_PAGE)
            elif not asking.address(page.final_url):
                row = _failure(self.kind, url, "it led to an address that can't be read")
            else:
                row = {"fetcher": self.kind, "url": url, "final_url": page.final_url,
                       "status": _status(page.status), "html": _clean(page.html[:self.job.claim["max_page"]]),
                       "error": None, "error_status": None}
        self.job.check_room()  # cut off by the byte limit: not the site's fault, so not saved
        return row

    async def close(self) -> None:
        await self.inner.close()


class Discover(_Job):
    """A discover attempt; `work` is what the service said to do."""

    def __init__(self, coordinator, claim, guard, heartbeat_every, stop, work: dict) -> None:
        super().__init__(coordinator, claim, guard, heartbeat_every, stop)
        self.work = work
        self.saved: dict[tuple[str, str], dict] = {}
        self.halted = False

    async def beat(self) -> dict:
        return await self.coordinator.heartbeat(len(self.saved), 0)

    def halt(self, reason: str):
        self.halted = True
        self.stop(reason)
        raise _Halt(reason)

    def check_room(self) -> None:
        if self.halted:
            raise _Halt()
        if self.over_budget():
            self.halt("failed")

    async def keep(self, row: dict) -> dict:
        """Save the row; returns it as the service holds it."""
        try:
            reply = await self.coordinator.page(row)
        except Rejected:
            logger.warning("a page was refused")
            row = _failure(row["fetcher"], row["url"], "the page couldn't be kept")
            try:
                reply = await self.coordinator.page(row)
            except Rejected:
                self.halt("failed")
        if reply.get("full"):
            row = _failure(row["fetcher"], row["url"], asking.FULL)
        self.saved[row["fetcher"], row["url"]] = row
        self.sent[str(len(self.saved))] = True
        if reply.get("stop"):
            self.halt("stopped")
        return row

    async def stage(self, progress) -> None:
        after = 0
        while after is not None:
            reply = await self.coordinator.saved(after)
            for row in reply["pages"]:
                self.saved[row["fetcher"], row["url"]] = row
            after = reply["next"]
        fetchers = {kind: _Saved(kind, inner, self) for kind, inner in dsc.make_fetchers(None).items()}
        try:
            if self.work["mode"] == "check":
                await self._check(fetchers)
            else:
                await self._discover(fetchers)
        except _Halt:
            pass  # self.stop says why
        finally:
            for fetcher in fetchers.values():
                try:
                    await fetcher.close()
                except Exception as exc:
                    logger.warning("could not close a fetcher: %s", type(exc).__name__)

    async def _discover(self, fetchers) -> None:
        try:
            found = await dsc.discover(self.work["url"], fetchers, name=self.work["award_id"],
                                       progress=lambda line: None, ask=_Stored(self.work["answers"]))
        except _Question as asked:
            self.check_room()
            try:
                await self.coordinator.asked(asked.question)
            except Rejected:
                await self._nothing("The question about this site was too large to ask.")
            return
        self.check_room()
        # How the pages are read is of no use to the person.
        found.findings = [f for f in found.findings if f.step != "fetcher"]
        await self._found(found.recipe, discovering.summarize(found), found.sample)

    async def _check(self, fetchers) -> None:
        labels = self.work["labels"]
        relabel = await dsc.relabel(self.work["recipe"], labels, fetchers, sample=discovering.SAMPLE_SIZE,
                                    progress=lambda line: None)
        self.check_room()
        if relabel.recipe is None:
            await self._found(None, {"reason": relabel.reason, "conflicts": relabel.conflicts,
                                     "unchecked": relabel.unchecked}, None)
            return
        view = SimpleNamespace(
            findings=[discovering.correction_finding(relabel)], sample=relabel.sample, unsettled=[], llm=[],
            llm_error="", recipe=relabel.recipe, pages=relabel.pages)
        await self._found(relabel.recipe, discovering.summarize(view, {
            "rule": relabel.rule, "confidence": relabel.confidence, "conflicts": relabel.conflicts,
            "unchecked": relabel.unchecked, "warnings": relabel.warnings,
            "reason": discovering.check_reason(relabel)}), relabel.sample)

    async def _found(self, recipe: dict | None, shown: dict, sample) -> None:
        try:
            await self.coordinator.found(_report(recipe, shown, sample))
        except Rejected:
            logger.warning("a report was refused")
            await self._nothing("What was found about this site was too large to keep.")

    async def _nothing(self, why: str) -> None:
        await self.coordinator.found(_report(None, {
            "unsettled": [{"step": "recipe", "message": why, "detail": ""}], "reason": why}, None))

    async def report(self) -> None:
        """What is found is reported as it is found; this only waits for the end."""
        while not self.closing:
            await self.wake.wait()
            self.wake.clear()

    async def flush(self, crawl_done: bool = False) -> None:
        return None

    async def _wind_down(self, crawling, reporting):
        if crawling.done() and not crawling.cancelled() and isinstance(crawling.exception(), Superseded):
            return "superseded", None
        outcome, error = await super()._wind_down(crawling, reporting)
        if outcome == "done":  # the stage returned, perhaps because it was halted
            outcome = self.stop.reason or "done"
        return outcome, error


def _report(recipe: dict | None, shown: dict, sample) -> dict:
    """What is sent as `found`, cut to what the service takes. `shown` is summarize()'s."""
    pairs = []
    if sample:
        pairs = [[_clean(a), _clean(p)] for a, p in (sample.pairs or sample.rows)
                 if asking.address(a) and asking.address(p)][:asking.MAX_PAIRS]
    counted = shown.get("sample") or {}
    publishers = [{"link": p["link"], "page": p["page"], "reason": _cut(p["reason"], asking.LINE)}
                  for p in counted.get("publishers", [])
                  if asking.address(p["link"]) and asking.address(p["page"])][:asking.MAX_PUBLISHERS]
    pages = []
    for page in shown.get("pages", [])[:asking.ASK_PAGES]:
        if not asking.address(page["page"]):
            continue
        current = page["current"] if asking.address(page["current"]) else None
        pages.append({"page": page["page"], "title": _cut(page["title"], asking.TITLE), "current": current,
                      "links": [{"url": link["url"], "text": _cut(link["text"], asking.LINK_TEXT),
                                 "label": _cut(link["label"], asking.LINK_TEXT),
                                 "context": _cut(link["context"], asking.CONTEXT)}
                                for link in page["links"] if asking.address(link["url"])][:asking.ASK_LINKS]})
    return {
        "recipe": None if recipe is None else {k: v for k, v in recipe.items() if k != "discovery"},
        "rule": _cut(shown.get("rule"), asking.LINE), "confidence": _cut(shown.get("confidence"), 20),
        "reason": _cut(shown.get("reason"), asking.LINE),
        "sample": {**{name: counted.get(name, 0)
                      for name in ("total", "pages_fetched", "failed", "no_match", "ambiguous")},
                   "publishers": publishers},
        "pairs": pairs, "pages": pages,
        "findings": [{name: _cut(f[name], asking.LINE) for name in ("step", "choice", "evidence", "confidence")}
                     for f in _short(shown.get("findings"), asking.MAX_FINDINGS)],
        "unsettled": [{name: _cut(u[name], asking.LINE) for name in ("step", "message", "detail")}
                      for u in _short(shown.get("unsettled"), asking.MAX_UNSETTLED)],
        "conflicts": [{"page": c["page"], "problem": _cut(c["problem"], asking.LINE + asking.MAX_ADDRESS)}
                      for c in _short(shown.get("conflicts"), asking.MAX_CONFLICTS) if asking.address(c["page"])],
        "unchecked": [u for u in _short(shown.get("unchecked"), asking.MAX_UNCHECKED) if asking.address(u)],
        "warnings": [_cut(w, asking.LINE + asking.MAX_ADDRESS)
                     for w in _short(shown.get("warnings"), asking.MAX_WARNINGS)],
    }
