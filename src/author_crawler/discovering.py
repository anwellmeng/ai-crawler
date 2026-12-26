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
from types import SimpleNamespace
from datetime import datetime, timezone

from . import awards, config, db
from .utils import derive_name, page_key, site

logger = logging.getLogger(__name__)

SAMPLE_SIZE = 5       # pages a discovery sample, and a correction check's sample, carry into each step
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
    "correction": "Your corrections",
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
    return free_id(re.sub(r"[^a-z0-9_]+", "_", derive_name(url).lower()).strip("_") or "site", taken)


def free_id(base: str, taken) -> str:
    """`base`, or the first of `base_2`, `base_3`... that is neither taken nor reserved."""
    taken = set(taken) | RESERVED_IDS
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{base}_{n}", n + 1
    return candidate


def check_request(url: str, name: str) -> str:
    """The award's name, tidied; DiscoverError if the address or the name can't be used."""
    if not re.match(r"https?://[^/\s]+", url or "", re.IGNORECASE) or any(c.isspace() for c in url):
        raise DiscoverError("Give the web address of the winners, finalists or books page (http:// or https://).")
    title = " ".join(str(name or "").split())
    if not title or len(title) > NAME_MAX:
        raise DiscoverError(f"Give the award a name of 1 to {NAME_MAX} characters.")
    try:
        site(url)
    except ValueError:
        raise DiscoverError("That is not a usable web address.") from None
    return title


def _taken_ids() -> set[str]:
    return {a.id for a in awards.library().awards}


# ── Who labels ────────────────────────────────────────────────────────────────

class WindowAsker:
    """Asks the user, in the window. Satisfies discover.Asker. One question at a time."""

    model = "you"
    answerer = "you"       # discover.py's messages name who answered
    structure_questions = 3   # the user may pick an overview page that has no list itself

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
        self.answerer = "you"   # Claude only proposes; the user's answer is what discovery gets
        self.structure_questions = WindowAsker.structure_questions
        self._claude_structure = 0   # Claude is asked the structure question at most once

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
        if self._claude_structure:
            return await self.window.listing_link(unsettled, None, "")
        self._claude_structure += 1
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
        self._pending: dict | None = None    # what Approve saves: {token, award_id, name, recipe, url, tokens, ...}
        self._labels: dict[str, dict] = {}   # the session's labels: page_key -> {page, value}; the newest answer wins

    @staticmethod
    def _blank() -> dict:
        return {"state": "idle", "url": None, "name": None, "award_id": None, "use_claude": False,
                "progress": [], "question": None, "notice": "", "result": None, "problem": None, "check": None,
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
            self._labels = {}

    @property
    def pending(self) -> dict | None:
        return self._pending

    # the window's side

    def start(self, url: str, name: str, use_claude: bool, *, claude_factory=None) -> str:
        """Begin discovery for the page at `url`. `claude_factory()` makes the Claude asker (in the job's
        thread) and is only called when `use_claude`. Returns the new award's id."""
        title = check_request(url, name)
        award_id = new_award_id(url, _taken_ids())
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise DiscoverError("Another award is being added already.")
            self._pending = None
            self._labels = {}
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
            if question["kind"] == "extract":   # the user's answer (also a confirmed proposal) is a label
                for entry in question["pages"]:
                    index = value[entry["page"]]
                    self._labels[page_key(entry["page"])] = {
                        "page": entry["page"], "value": entry["links"][index]["url"] if index >= 0 else None}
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

    def check(self, token: str, labels) -> None:
        """Check the user's corrections: derive the author rule again from every label of the session and try
        it on a sample (a job in the same one-job slot). Every label is validated first, and one bad label
        refuses the whole call. At the end the result has a new token and the old one is refused."""
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise DiscoverError("Another job is running already.")
            pending = self._pending
            if not pending or pending["token"] != str(token):
                raise DiscoverError("That result is no longer current. Start the correction from the latest result.")
            merged = self._validated(pending, labels, self._labels)
            before = {k: dict(v) for k, v in self._labels.items()}
            self._labels = merged
            self._future = None
            self._state.update(state="running", progress=[], question=None, notice="", problem=None, check=None)
            loop = asyncio.new_event_loop()
            task = loop.create_task(self._execute_check(pending, before))
            self._loop, self._task = loop, task
            self._thread = threading.Thread(target=self._work, args=(loop, task), name="discover-check", daemon=True)
            self._thread.start()

    @staticmethod
    def _validated(pending: dict, labels, session: dict) -> dict:
        """The session's labels with `labels` merged in, after every one is checked against the candidates the
        user was shown for that page (matched by page_key). Nothing is changed if any label is bad."""
        if not isinstance(labels, dict) or not labels:
            raise DiscoverError("Choose the author's website on at least one page first.")
        def key_of(url) -> str:
            try:
                return page_key(str(url))
            except ValueError:
                raise DiscoverError("One of the web addresses is not usable.") from None

        known = {page_key(p["page"]): p for p in pending.get("pages", [])}
        many = pending.get("per_page") == "many"
        # A session label of the wrong shape for this kind of recipe is ignored, and replaced below.
        merged = {k: dict(v) for k, v in session.items()
                  if isinstance(v.get("value"), dict) == many and (many or v.get("value") is None or isinstance(v["value"], str))}
        checked = {}
        for page, value in labels.items():
            entry = known.get(key_of(page)) if isinstance(page, str) else None
            if entry is None:
                raise DiscoverError("That page is not part of this result.")
            links = {key_of(l["url"]): l["url"] for l in entry["links"]}
            if many:
                if not isinstance(value, dict) or not value or not all(isinstance(ok, bool) for ok in value.values()):
                    raise DiscoverError("Mark each link of a listing as an author website or not.")
                if any(key_of(u) not in links for u in value):
                    raise DiscoverError("One of the links is not on that page's list.")
                value = {links[key_of(u)]: ok for u, ok in value.items()}
            elif value is not None:
                if not isinstance(value, str) or key_of(value) not in links:
                    raise DiscoverError("That link is not one of the links offered for the page.")
                value = links[key_of(value)]
            checked[page_key(entry["page"])] = {"page": entry["page"], "value": value}
        merged.update(checked)
        # Rows the user left unchanged are approved, so they are labels too, whether or not the caller sent them.
        for entry in pending.get("pages", []):
            key = page_key(entry["page"])
            if many:
                shown = {l["url"]: True for l in entry["links"]}
                earlier = (merged.get(key) or {}).get("value")
                merged[key] = {"page": entry["page"], "value": {**shown, **(earlier if isinstance(earlier, dict) else {})}}
            elif key not in merged and entry["current"]:
                merged[key] = {"page": entry["page"], "value": entry["current"]}
        return merged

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
                             "url": url, "tokens": tokens, "usd": cost["usd"], "ready": result["recipe_ready"],
                             "pages": discovery.pages, "findings": list(discovery.findings),
                             "per_page": (discovery.recipe.get("extract") or {}).get("per_page"),
                             "pairs": list(discovery.sample.pairs or discovery.sample.rows) if discovery.sample else []}
            result["labels_used"] = len(self._labels)
        self._set(state=final, result=result, problem=error, cost=cost, token=token, question=None)


    async def _execute_check(self, pending: dict, before: dict) -> None:
        from .scrapers import discover as dsc
        fetchers, relabel, error = {}, None, None
        labels = {e["page"]: e["value"] for e in self._labels.values()}
        try:
            fetchers = dsc.make_fetchers(None)
            relabel = await dsc.relabel(pending["recipe"], labels, fetchers, sample=SAMPLE_SIZE,
                                        progress=self._progress)
        except asyncio.CancelledError:
            self._labels = before        # Stop keeps the earlier result, token and labels
            self._set(state="finished", notice="Stopped. Your earlier result is kept.", question=None)
            return
        except Exception:
            logger.exception("A correction check failed")
            error = "Something went wrong while checking. The details are in the log file."
        finally:
            for fetcher in fetchers.values():
                try:
                    await fetcher.close()
                except BaseException:
                    logger.debug("closing a fetcher failed", exc_info=True)
        if relabel is None or relabel.recipe is None:
            check = {"reason": error or relabel.reason, "conflicts": relabel.conflicts if relabel else [],
                     "unchecked": relabel.unchecked if relabel else [], "warnings": [],
                     "labels_used": len(self._labels)}
            self._set(state="finished", check=check, problem=None)
            return
        findings = list(pending["findings"]) + [correction_finding(relabel)]
        many = pending.get("per_page") == "many"
        pairs = list(relabel.sample.pairs or relabel.sample.rows)
        view = SimpleNamespace(findings=findings, sample=relabel.sample, unsettled=[], llm=[], llm_error="",
                               recipe=relabel.recipe, pages=relabel.pages)
        result = summarize(view, {
            "recipe_ready": relabel.ready, "rule": relabel.rule, "confidence": relabel.confidence,
            "changes": compute_changes(pending["pairs"], pairs, many), "conflicts": relabel.conflicts,
            "unchecked": relabel.unchecked, "warnings": relabel.warnings, "labels_used": len(self._labels),
            "reason": check_reason(relabel)})
        token = uuid.uuid4().hex     # the old token is refused from now on
        self._pending = dict(pending, token=token, recipe=relabel.recipe, ready=relabel.ready, pages=relabel.pages,
                             findings=findings, pairs=pairs)
        self._set(state="finished", result=result, token=token, check=None, problem=None)


def correction_finding(relabel):
    """The finding a successful correction check adds."""
    from .scrapers.discover import Finding
    return Finding("correction", f"the author link is selected by {relabel.rule}",
                   f"checked on {relabel.positives + relabel.negatives} labelled pages "
                   f"({relabel.positives} with the author's website, {relabel.negatives} with none)",
                   relabel.confidence)


def check_reason(relabel) -> str:
    """Why a revised recipe isn't ready; "" when it is."""
    if relabel.ready:
        return ""
    return ("The revised sample does not agree with your choices." if relabel.conflicts
            else "The revised sample found no author websites.")


def compute_changes(before: list, after: list, many: bool) -> list[dict]:
    """How a revised sample differs from the previous one, page by page: new, changed (old -> new author),
    removed or unchanged. For a listing recipe (many authors a page) a row is its (page, author) pair."""
    if many:
        old = {(page_key(p), page_key(a)): (p, a) for a, p in before}
        new = {(page_key(p), page_key(a)): (p, a) for a, p in after}
        out = [{"page": new[k][0], "status": "unchanged" if k in old else "new", "old": None, "new": new[k][1]} for k in new]
        out += [{"page": v[0], "status": "removed", "old": v[1], "new": None} for k, v in old.items() if k not in new]
        return out
    old = {page_key(p): (p, a) for a, p in before}
    new = {page_key(p): (p, a) for a, p in after}
    out = []
    for key, (page, author) in new.items():
        if key not in old:
            out.append({"page": page, "status": "new", "old": None, "new": author})
        elif page_key(old[key][1]) != page_key(author):
            out.append({"page": page, "status": "changed", "old": old[key][1], "new": author})
        else:
            out.append({"page": page, "status": "unchanged", "old": old[key][1], "new": author})
    out += [{"page": page, "status": "removed", "old": author, "new": None}
            for key, (page, author) in old.items() if key not in new]
    return out


# ── The result ────────────────────────────────────────────────────────────────

def summarize(discovery, extra: dict | None = None) -> dict:
    """What the window shows of a finished discovery or correction check, in plain words. Holds no recipe."""
    from .scrapers.discover import _describe_rule
    findings = [{"step": STEP_WORDS.get(f.step, f.step), "choice": f.choice, "evidence": f.evidence,
                 "confidence": f.confidence} for f in discovery.findings]
    sample = discovery.sample
    rows = [{"page": page, "website": author} for author, page in (sample.rows if sample else [])[:SAMPLE_ROWS]]
    unsettled = [{"step": u.step, "message": UNSETTLED_WORDS.get(u.step, u.question),
                  "detail": u.question if u.step in ("fetch", "recipe", "budget") else ""}
                 for u in discovery.unsettled]
    recipe = discovery.recipe or {}
    rule = recipe.get("extract", {}).get("rule")
    rule = rule[0] if isinstance(rule, list) and rule else rule
    out = {
        "findings": findings,
        "per_page": recipe.get("extract", {}).get("per_page"),
        "rule": _describe_rule(rule) if isinstance(rule, dict) else "",
        "confidence": "", "changes": [], "conflicts": [], "unchecked": [], "warnings": [], "reason": "",
        "labels_used": 0,
        "pages": [{"page": p["page"], "title": p["title"], "current": p["current"], "links": list(p["links"])}
                  for p in (getattr(discovery, "pages", None) or [])[:30]],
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
    out.update(extra or {})
    return out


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
