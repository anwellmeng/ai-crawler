"""Adding an award from the window: guided discovery.

`Discoverer` runs `scrapers/discover.py` in a background thread, like `collect.Collector`. Where the page
structure can't decide, the window's user labels: `WindowAsker` puts the question in the snapshot and
waits for `answer()`. With the user's permission and a key, Claude labels first through `ChainAsker`, but
its answer is only a proposal the user confirms or changes. Neither Claude nor the user writes a rule:
discovery derives the rule from the labels and checks it on the sampled pages, and writes a recipe only
when its own sample has rows. Nothing is saved until the user approves (`save_discovered`).

The engine, the browser and the Anthropic client are imported inside functions: they must not be
imported before the app has set up its environment.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import uuid
from datetime import datetime, timezone

from . import awards, config, db
from .utils import site

logger = logging.getLogger(__name__)

NAME_MAX = 80
KEPT_LINES = 50
SAMPLE_ROWS = 20
RESERVED_IDS = frozenset({"library"})
STOPPED = "Stopped. Nothing was saved."

# Discovery's step names in plain words. An unknown step is shown as it is.
STEP_WORDS = {
    "fetcher": "How the pages are read",
    "seeds": "Where to start",
    "structure": "How the pages are laid out",
    "pagination": "How it moves from page to page",
    "extract": "Where the author's website is",
    "chrome": "Links it ignored because they repeat on every page",
    "claude": "What was labelled for it",
    "verify": "A trial run on a sample",
}
UNSETTLED_WORDS = {
    "extract": "It could not tell which link on these pages is the author's own website.",
    "structure": "It could not tell which links on the page lead to the authors' pages.",
    "budget": "It used up the pages it is allowed to read before it was sure.",
    "fetch": "The start page could not be read.",
    "recipe": "It could not put a working definition together.",
}


class DiscoverError(ValueError):
    """A request that can't be done; the text is fit to show."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def question_cost() -> float:
    """What one question to Claude is assumed to cost, in US dollars (a fixed size of question)."""
    return (config.DISCOVER_ESTIMATE_INPUT_TOKENS * config.DISCOVER_LLM_PRICE_INPUT
            + config.DISCOVER_ESTIMATE_OUTPUT_TOKENS * config.DISCOVER_LLM_PRICE_OUTPUT) / 1_000_000


def price(tokens_in: int, tokens_out: int) -> float:
    return (tokens_in * config.DISCOVER_LLM_PRICE_INPUT + tokens_out * config.DISCOVER_LLM_PRICE_OUTPUT) / 1_000_000


def new_award_id(url: str, taken) -> str:
    """The id for an award found at `url`: discover's name for it, unique among `taken`, never 'library'."""
    from .scrapers.discover import derive_name
    base = re.sub(r"[^a-z0-9_]+", "_", derive_name(url).lower()).strip("_") or "site"
    taken = set(taken) | RESERVED_IDS
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{base}_{n}", n + 1
    return candidate


def _taken_ids() -> set[str]:
    return {a.id for a in awards.library().awards}


# ── Who labels ────────────────────────────────────────────────────────────────

class WindowAsker:
    """Asks the user, in the window. Satisfies discover.Asker. One question at a time."""

    model = "you"

    def __init__(self, owner: "Discoverer", loop: asyncio.AbstractEventLoop) -> None:
        self.owner = owner
        self.loop = loop

    async def _ask(self, question: dict):
        future = self.loop.create_future()   # in the loop's own thread
        self.owner._open_question(question, future)
        try:
            return await future
        finally:
            self.owner._close_question(question["id"])

    async def author_links(self, unsettled, proposal: dict | None = None, note: str = ""):
        from .scrapers.discover import ExtractAnswer
        pages = [{"page": c["page"], "title": c.get("title", ""),
                  "links": [{"url": l["url"], "text": l.get("text", ""), "label": l.get("label", ""),
                             "context": l.get("context", "")} for l in c["links"]]}
                 for c in unsettled.candidates if c.get("kind") == "page_links"]
        question = {"id": uuid.uuid4().hex, "kind": "extract", "text": unsettled.question, "pages": pages,
                    "proposal": proposal, "note": note}
        picks = await self._ask(question)
        return ExtractAnswer(picks, "Labelled by you.")

    async def listing_link(self, unsettled, proposal: dict | None = None, note: str = ""):
        from .scrapers.discover import StructureAnswer
        cand = next(c for c in unsettled.candidates if c.get("kind") == "links")
        links = [{"url": l["url"], "text": l.get("text", ""), "in_chrome_region": bool(l.get("in_chrome_region"))}
                 for l in cand["links"]]
        question = {"id": uuid.uuid4().hex, "kind": "structure", "text": unsettled.question, "page": cand["page"],
                    "title": cand.get("title", ""), "links": links, "proposal": proposal, "note": note}
        index = await self._ask(question)
        if index < 0:
            return StructureAnswer(None, -1, "You found no link to a list.")
        return StructureAnswer(links[index]["url"], index, "Chosen by you.")


class ChainAsker:
    """Claude first, when allowed and a key is set; the user always decides. Satisfies discover.Asker.

    Claude's usable answer becomes a proposal on the question; the user's answer is what discovery gets.
    An unusable answer is mentioned and the user is asked plainly. AskAborted (bad key, no credit, spend
    limit) is shown once; after it Claude is not asked again."""

    def __init__(self, window: WindowAsker, claude, notify) -> None:
        self.window = window
        self.claude = claude
        self.notify = notify
        self.down = False
        self.model = claude.model if claude is not None else window.model

    async def _claude(self, ask):
        """(answer, note): the answer only when Claude gave a usable one."""
        if self.claude is None or self.down:
            return None, ""
        try:
            return await ask(), ""
        except _aborted() as exc:
            self.down = True
            self.notify(f"Claude can't be asked: {exc}")
            return None, ""

    async def author_links(self, unsettled):
        answer, _ = await self._claude(lambda: self.claude.author_links(unsettled))
        proposal, note = None, ""
        if answer is not None:
            if answer.picks is not None and not answer.error:
                proposal = {"picks": dict(answer.picks), "reason": answer.reason}
            else:
                note = f"Claude had no usable answer ({answer.error or 'its labels did not fit'}). Please choose."
        return await self.window.author_links(unsettled, proposal, note)

    async def listing_link(self, unsettled):
        answer, _ = await self._claude(lambda: self.claude.listing_link(unsettled))
        proposal, note = None, ""
        if answer is not None:
            if answer.error:
                note = f"Claude had no usable answer ({answer.error}). Please choose."
            elif answer.url is not None:
                proposal = {"index": answer.index, "reason": answer.reason}
            else:
                note = f"Claude found no link to a list. {answer.reason}".strip()
        return await self.window.listing_link(unsettled, proposal, note)


def _aborted():
    from .scrapers.discover import AskAborted
    return AskAborted


# ── The job ───────────────────────────────────────────────────────────────────

class Discoverer:
    """One discovery at a time, in a background thread. Safe to call from the window's threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._future: asyncio.Future | None = None
        self._state = self._blank()
        self._pending: dict | None = None    # what Approve saves: {token, award_id, name, recipe, url, tokens}

    @staticmethod
    def _blank() -> dict:
        return {"state": "idle", "url": None, "name": None, "award_id": None, "use_claude": False,
                "progress": [], "question": None, "notice": "", "result": None, "problem": None,
                "cost": {"input_tokens": 0, "output_tokens": 0, "usd": 0.0}, "token": None}

    def snapshot(self) -> dict:
        with self._lock:
            state = dict(self._state, progress=list(self._state["progress"]), cost=dict(self._state["cost"]))
            return state

    def _set(self, **fields) -> None:
        with self._lock:
            self._state.update(fields)

    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def reset(self) -> None:
        """Back to idle. Not while a job is running."""
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._state = self._blank()
            self._pending = None

    @property
    def pending(self) -> dict | None:
        return self._pending

    # the window's side

    def start(self, url: str, name: str, use_claude: bool, *, claude_factory=None) -> str:
        """Begin discovery for the page at `url`. `claude_factory()` makes the Claude asker (in the job's
        thread) and is only called when `use_claude`. Returns the new award's id."""
        if not re.match(r"https?://[^/\s]+", url or "", re.IGNORECASE) or any(c.isspace() for c in url):
            raise DiscoverError("Give the web address of the winners, finalists or books page (http:// or https://).")
        title = " ".join(str(name or "").split())
        if not title or len(title) > NAME_MAX:
            raise DiscoverError(f"Give the award a name of 1 to {NAME_MAX} characters.")
        try:
            site(url)
        except ValueError:
            raise DiscoverError("That is not a usable web address.") from None
        award_id = new_award_id(url, _taken_ids())
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise DiscoverError("Another award is being added already.")
            self._pending = None
            self._future = None
            self._state = dict(self._blank(), state="running", url=url, name=title, award_id=award_id,
                               use_claude=bool(use_claude))
            loop = asyncio.new_event_loop()
            task = loop.create_task(self._execute(loop, url, title, award_id, bool(use_claude), claude_factory))
            self._loop, self._task = loop, task
            self._thread = threading.Thread(target=self._work, args=(loop, task), name=f"discover-{award_id}",
                                            daemon=True)
            self._thread.start()
        return award_id

    def stop(self) -> None:
        """Ask the job to stop (also while it waits for an answer). Nothing is saved."""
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

    def answer(self, question_id: str, answer) -> None:
        """The user's answer to the open question. A stale or unknown id, or an answer that doesn't fit
        the question, raises DiscoverError and leaves the question open."""
        with self._lock:
            question = self._state["question"]
            future, loop = self._future, self._loop
            if question is None or future is None or loop is None or question["id"] != str(question_id):
                raise DiscoverError("That question is no longer open.")
            value = self._check(question, answer)
            self._state["question"] = None     # answered once
            self._future = None
        loop.call_soon_threadsafe(self._resolve, future, value)

    @staticmethod
    def _resolve(future: asyncio.Future, value) -> None:
        if not future.done():
            future.set_result(value)

    @staticmethod
    def _check(question: dict, answer):
        """The answer as discovery takes it: {page: index} for extract, an index for structure."""
        def index(value, size) -> int:
            if isinstance(value, bool) or not isinstance(value, int) or not -1 <= value < size:
                raise DiscoverError("Choose one of the listed links, or None of these.")
            return value
        if question["kind"] == "extract":
            picks = (answer or {}).get("picks") if isinstance(answer, dict) else None
            if not isinstance(picks, dict):
                raise DiscoverError("Choose a link for each page, or None of these.")
            sizes = {p["page"]: len(p["links"]) for p in question["pages"]}
            if set(picks) - set(sizes):
                raise DiscoverError("That answer names a page that was not asked about.")
            return {page: index(picks.get(page, -1), size) for page, size in sizes.items()}
        value = answer.get("index") if isinstance(answer, dict) else None
        return index(value, len(question["links"]))

    # the job's side (the job's own thread)

    def _open_question(self, question: dict, future) -> None:
        with self._lock:
            self._future = future
            self._state["question"] = question

    def _close_question(self, question_id: str) -> None:
        with self._lock:
            if self._state["question"] and self._state["question"]["id"] == question_id:
                self._state["question"] = None
            self._future = None

    def _progress(self, line: str) -> None:
        with self._lock:
            self._state["progress"] = (self._state["progress"] + [str(line)])[-KEPT_LINES:]

    def _work(self, loop, task) -> None:
        try:
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        except BaseException:
            logger.exception("Discovery thread failed")
        finally:
            loop.close()

    async def _execute(self, loop, url, title, award_id, use_claude, claude_factory) -> None:
        from .scrapers import discover as dsc
        fetchers, claude = {}, None
        final, error, discovery = "finished", None, None
        try:
            claude = claude_factory() if (use_claude and claude_factory) else None
            if use_claude and claude is None:
                self._set(notice="Claude can't be asked: no API key is set. You will be asked instead.")
            asker = ChainAsker(WindowAsker(self, loop), claude, lambda text: self._set(notice=text))
            fetchers = dsc.make_fetchers(None)
            discovery = await dsc.discover(url, fetchers, name=award_id, progress=self._progress, ask=asker)
        except asyncio.CancelledError:
            final = "stopped"
        except ValueError as exc:
            final, error = "failed", str(exc)
        except Exception:
            logger.exception("Discovery of %s failed", url)
            final, error = "failed", "Something went wrong while reading the site. The details are in the log file."
        finally:
            for fetcher in fetchers.values():
                try:
                    await fetcher.close()
                except BaseException:   # a close during a cancel must not hide the cancel
                    logger.debug("closing a fetcher failed", exc_info=True)
            tokens = claude.tokens if claude is not None else (0, 0)
            if claude is not None:
                try:
                    await claude.close()
                except BaseException:
                    logger.debug("closing the Claude client failed", exc_info=True)
        cost = {"input_tokens": tokens[0], "output_tokens": tokens[1], "usd": price(*tokens)}
        if final == "stopped":
            self._set(state="stopped", question=None, cost=cost, problem=STOPPED)
            return
        result = summarize(discovery) if discovery is not None else None
        token = None
        if result is not None and discovery.recipe is not None:
            token = uuid.uuid4().hex
            self._pending = {"token": token, "award_id": award_id, "name": title, "recipe": discovery.recipe,
                             "url": url, "tokens": tokens, "usd": cost["usd"], "ready": result["recipe_ready"]}
            token = token if result["recipe_ready"] else None
        self._set(state=final, result=result, problem=error, cost=cost, token=token, question=None)


# ── The result ────────────────────────────────────────────────────────────────

def summarize(discovery) -> dict:
    """What the window shows of a finished discovery, in plain words. Holds no recipe."""
    findings = [{"step": STEP_WORDS.get(f.step, f.step), "choice": f.choice, "evidence": f.evidence,
                 "confidence": f.confidence} for f in discovery.findings]
    sample = discovery.sample
    rows = [{"page": page, "website": author} for author, page in (sample.rows if sample else [])[:SAMPLE_ROWS]]
    unsettled = [{"step": u.step, "message": UNSETTLED_WORDS.get(u.step, u.question),
                  "detail": u.question if u.step in ("fetch", "recipe", "budget") else ""}
                 for u in discovery.unsettled]
    return {
        "findings": findings,
        "sample": {
            "rows": rows, "total": len(sample.rows) if sample else 0,
            "pages_fetched": sample.pages_fetched if sample else 0,
            "failed": len(sample.failed) if sample else 0, "no_match": len(sample.no_match) if sample else 0,
            "ambiguous": len(sample.ambiguous) if sample else 0,
            "publishers": [{"link": link, "page": page, "reason": reason}
                           for link, page, reason in (sample.publishers[:SAMPLE_ROWS] if sample else [])],
        },
        "unsettled": unsettled,
        "answers": [{"kind": e.get("kind"), "outcome": e.get("outcome"), "reason": e.get("reason", "")}
                    for e in discovery.llm],
        "claude_error": discovery.llm_error,
        "recipe_ready": discovery.recipe is not None and sample is not None and len(sample.rows) > 0,
    }


def save_discovered(pending: dict | None, token: str) -> awards.Award:
    """Approve: save the discovered award as a local award ("yours") and record what finding it cost.
    Refuses without a pending recipe, with another token, or if the id is taken (a file may have appeared)."""
    if not pending or pending["token"] != token or not pending.get("ready"):
        raise DiscoverError("There is nothing to save. Run the search again.")
    award_id = pending["award_id"]
    if award_id in RESERVED_IDS or award_id in _taken_ids():
        raise DiscoverError(f"An award called '{award_id}' exists already. Run the search again.")
    path = awards.local_dir() / f"{award_id}.award.json"
    if path.exists():
        raise DiscoverError(f"A file for '{award_id}' exists already. Run the search again.")
    recipe = {k: v for k, v in pending["recipe"].items() if k != "discovery"}
    try:
        award = awards.load_award({"format": awards.FORMAT, "version": awards.VERSION, "id": award_id,
                                   "name": pending["name"], "site": recipe["site"], "recipe": recipe})
    except awards.AwardError as exc:
        raise DiscoverError(f"The award could not be saved: {exc}") from None
    awards.save_award(award, path)
    tokens_in, tokens_out = pending["tokens"]
    with db.get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO award_meta (award_id, created_at, discovered_from, discovery_cost, "
            "discovery_tokens_in, discovery_tokens_out) VALUES (?, ?, ?, ?, ?, ?)",
            (award_id, _now(), pending["url"], pending["usd"], tokens_in, tokens_out))
    return award


def award_meta(award_ids) -> dict[str, dict]:
    """{award_id: {discovered_from, discovery_cost}} for the awards that have them."""
    ids = list(award_ids)
    if not ids:
        return {}
    with db.get_conn() as conn:
        rows = conn.execute(
            f"SELECT award_id, discovered_from, discovery_cost FROM award_meta WHERE award_id IN ({','.join('?' * len(ids))})",
            ids).fetchall()
    return {r["award_id"]: {"discovered_from": r["discovered_from"], "discovery_cost": r["discovery_cost"]} for r in rows}
