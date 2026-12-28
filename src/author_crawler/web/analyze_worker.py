"""The hosted analyze job: the usual analyze() over one attempt's sites.

It reads page text written by strangers and holds one person's Claude key, and
nothing else: no database, and it fetches no page. Every paid request is recorded
with the service before it leaves (web/work.py), so one whose answer is lost is
known about and never sent again by itself.

    COORDINATOR_URL=... ATTEMPT_ID=... ATTEMPT_TOKEN=... python3 -m author_crawler.web.analyze_worker

The key is read once: from ANTHROPIC_API_KEY, or the file ANTHROPIC_API_KEY_FILE
names, or else from Secret Manager, the version the service says, of the secret
CLAUDE_KEY_SECRET names (projects/P/secrets/claude-key-N). It is in no log,
error or reply. Logs name no site. Exit code: 0 done, stopped or superseded,
1 failed, 2 not configured. Superseded (the attempt is no longer this container's)
is 0 because the job goes on or has ended elsewhere, and a non-zero status would
send the owner an alert.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx
from anthropic import APIStatusError

from .. import analyze, db
from ..diagnostics import redact
from .worker import (FINISH_RESERVE, REFUSED, SHUTDOWN, Coordinator, Rejected, Superseded, _clean, _first_line,
                     _loop_error, _private_output, _say, _signals, _Stop, by_size, logger, one_at_a_time)

SEND_WINDOW = 0.5      # seconds requests gather so that one call records several
FLUSH_EVERY = 2.0      # seconds results gather before they are sent
DRAIN = 90.0           # after a stop asked for, the longest wait for requests in flight (the lease is 120)
_METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
_SECRETS = "https://secretmanager.googleapis.com/v1"


@dataclass
class _Call:
    """What has happened to one site's request, or one test request."""
    tries: int = 0
    in_flight: bool = False
    replied: bool = False
    maybe_billed: bool = False   # a try ended without an answer Anthropic surely didn't charge for
    recorded: bool = False       # the service holds it as "sending"
    input_tokens: int = 0
    output_tokens: int = 0
    number: int | None = None    # a test request's id
    reported: bool = False


def _not_billed(error: Exception) -> bool:
    """Anthropic said no: nothing was generated."""
    return isinstance(error, APIStatusError) and (400 <= error.status_code < 500 or error.status_code == 529)


def _smallest(item: dict) -> dict:
    """For a result the service won't take: failed, with what its call really cost."""
    return {"n": item["n"], "status": "failed", "error": REFUSED, "billed_unknown": item.get("billed_unknown", False),
            "input_tokens": item["input_tokens"], "output_tokens": item["output_tokens"]}


class Gate:
    """analyze()'s gate (see analyze.py): records each request before it goes."""

    def __init__(self, coordinator: Coordinator, stop: _Stop, window: float = SEND_WINDOW) -> None:
        self.coordinator, self.stop, self.window = coordinator, stop, window
        self.numbers: dict[str, int] = {}     # url -> the site's number in the attempt
        self.calls: dict[str, _Call] = {}
        self.probes: list[_Call] = []
        self._probing: dict = {}              # task -> its test request
        self.closed = False                   # nothing more may be sent
        self.fatal: str | None = None         # the outcome, if every request would fail
        self.failure: str | None = None
        self._queue: list[tuple[str | None, asyncio.Future]] = []
        self._wake = asyncio.Event()

    def abort(self) -> None:
        self.closed = True

    async def before_send(self, url: str | None) -> None:
        if self.closed:
            raise analyze.Held
        allowed = asyncio.get_running_loop().create_future()
        self._queue.append((url, allowed))
        self._wake.set()
        number = await allowed
        if url is None:
            if number is None:
                raise analyze.Held
            call = _Call(number=number)
            self.probes.append(call)
            self._probing[asyncio.current_task()] = call
        else:
            if number is None:
                raise analyze.Held
            call = self.calls[url]
        call.recorded = True
        if self.closed:  # stopped while it was being recorded: it never leaves
            raise analyze.Held
        call.tries += 1
        call.in_flight = True

    def after_reply(self, url: str | None, message, error: Exception | None) -> None:
        call = self._probing[asyncio.current_task()] if url is None else self.calls[url]
        call.in_flight = False
        if message is not None:
            call.replied = True
            usage = analyze.Usage()
            usage.add(message)
            call.input_tokens, call.output_tokens = usage.input_tokens, usage.output_tokens
            return
        if not _not_billed(error):
            call.maybe_billed = True
        status = getattr(error, "status_code", None)
        if status == 401:
            self.fatal = "key_rejected"
        elif status == 404:
            self.fatal = "no_model"
        elif status == 402 or isinstance(error, analyze._SPEND_LIMIT):
            self.fatal = "no_credit"

    async def send(self) -> None:
        """Record what is waiting, one call at a time."""
        while True:
            await self._wake.wait()
            await asyncio.sleep(self.window)
            self._wake.clear()
            batch, self._queue = self._queue[:100], self._queue[100:]
            if self._queue:
                self._wake.set()
            answers: dict = {}
            probes: list = []
            try:
                if not self.closed:
                    sites = []
                    for url, _ in batch:
                        if url is not None:
                            call = self.calls.setdefault(url, _Call())
                            sites.append({"n": self.numbers[url], "tries": call.tries + 1})
                    reply = await self.coordinator.sending(sites, sum(url is None for url, _ in batch))
                    if reply["stop"]:
                        self.closed = True
                        self.stop("stopped")
                    answers = {n: n for n in reply["allowed"]}
                    probes = list(reply["probes"])
            except Superseded:
                self.closed = True
                self.stop("superseded")
            except Exception as exc:  # not recorded, so not sent
                self.closed = True
                self.failure = f"could not record a request: {_first_line(exc)}"
                self.stop("failed")
            for url, allowed in batch:
                if allowed.done():
                    continue
                if url is None:
                    allowed.set_result(probes.pop() if probes else None)
                else:
                    allowed.set_result(answers.get(self.numbers[url]))


class _Attempt:
    """One claimed attempt: the sites a page at a time, and the reporting beside it."""

    def __init__(self, coordinator: Coordinator, claim: dict, client, key: str, stop: _Stop,
                 heartbeat_every: float, flush_every: float, window: float) -> None:
        self.coordinator, self.claim, self.client, self.key, self.stop = coordinator, claim, client, key, stop
        self.heartbeat_every, self.flush_every, self.window = heartbeat_every, flush_every, window
        self.done = 0

    def _safe(self, text: str | None) -> str | None:
        return None if text is None else _clean(redact(text.replace(self.key, "[key]"))[:500])

    def _report(self, gate: Gate, reported: set, last: bool) -> tuple[list, list, list]:
        """(results, released, probes) not yet sent."""
        results = []
        with db.get_conn() as conn:
            rows = conn.execute("SELECT * FROM authors WHERE analyze_status != 'pending' ORDER BY rowid").fetchall()
            for row in rows:
                url = row["url"]
                if url in reported:
                    continue
                call = gate.calls.get(url) or _Call()
                item = {"n": gate.numbers[url], "status": row["analyze_status"],
                        "input_tokens": call.input_tokens, "output_tokens": call.output_tokens}
                if row["analyze_status"] == "done":
                    split = lambda column: [v.strip() for v in (row[column] or "").split(";") if v.strip()][:200]
                    sources = conn.execute("SELECT email_sources FROM site_results WHERE url = ? ORDER BY id DESC "
                                           "LIMIT 1", (url,)).fetchone()
                    item.update(
                        author=split("author_emails"), rep=split("rep_emails"), check=split("check_emails"),
                        contact_links=split("contact_links"), email_pages=split("email_pages"),
                        page_status=row["page_status"], contact_page_url=link if len(link := row["contact_page_url"] or "") <= 2_000 else "",  # never cut: that is another address
                        email_sources=dict(list(json.loads(sources[0] or "{}").items())[:600]) if sources else {})
                else:
                    item.update(error=self._safe(row["analyze_error"]),
                                billed_unknown=call.maybe_billed and not call.replied)
                results.append((url, item))
        released = []
        if last:  # recorded, never answered, and surely not charged: back to waiting
            finished = reported | {url for url, _ in results}
            released = [gate.numbers[url] for url, call in gate.calls.items()
                        if url not in finished and call.recorded and not (call.in_flight or call.maybe_billed
                                                                          or call.replied)]
        probes = [c for c in gate.probes if not c.reported and not c.in_flight and (c.tries or last)]
        return results, released, probes

    async def _flush(self, gate: Gate, reported: set, last: bool = False) -> None:
        results, released, probes = self._report(gate, reported, last)
        replies = []
        for batch in by_size(results, lambda entry: entry[1], 100):
            items = [item for _, item in batch]
            try:
                replies.append(await self.coordinator.results(items))
            except Rejected:
                replies += await one_at_a_time(self.coordinator.results, items, _smallest)
            reported.update(url for url, _ in batch)
            self.done += len(batch)
        # What became of requests without a result: after the results, which close their own.
        while released or probes:
            sent_probes, probes = probes[:100], probes[100:]
            try:
                replies.append(await self.coordinator.results(
                    [], released[:100],
                    [{"id": c.number, "input_tokens": c.input_tokens, "output_tokens": c.output_tokens,
                      "billed_unknown": c.maybe_billed and not c.replied} for c in sent_probes]))
            except Rejected:  # they stay "sending", and end as unknown
                logger.warning("a report was refused")
            released = released[100:]
            for call in sent_probes:
                call.reported = True
        if any(reply.get("stop") for reply in replies):
            gate.abort()
            self.stop("stopped")

    async def _within(self, work, reserve: float):
        """Await `work`; in a container being shut down, only for as long as is left."""
        if self.stop.reason == "interrupted":
            return await self.stop.bounded(work, reserve)
        return await asyncio.wait_for(work, 60.0)

    async def _heartbeat(self, gates: list) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_every)
            try:
                reply = await self.coordinator.heartbeat(self.done, self.claim["total"])
            except Superseded:
                self.stop("superseded")
                return
            except Exception as exc:  # the next one may get through
                logger.warning("heartbeat failed: %s", type(exc).__name__)
                continue
            if reply.get("stop"):
                for gate in gates:
                    gate.abort()
                self.stop("stopped")

    async def _page(self, gate: Gate, sites: list[dict], deadline: float) -> tuple[str | None, str | None]:
        """Analyse one page of sites. (None, None) to go on to the next."""
        loop = asyncio.get_running_loop()
        gate.numbers = {s["url"]: s["n"] for s in sites}
        reported: set = set()
        wake = asyncio.Event()

        async def report() -> None:
            while True:
                await wake.wait()
                await asyncio.sleep(self.flush_every)
                wake.clear()
                await self._flush(gate, reported)

        with tempfile.TemporaryDirectory(prefix="analyze-job-") as folder, db.using(Path(folder) / "scratch.db"):
            db.init_db()
            with db.get_conn() as conn:
                conn.executemany("INSERT OR IGNORE INTO authors (url, batch_id, crawl_status, markdown) "
                                 "VALUES (?, 1, 'crawled', ?)", [(s["url"], s["markdown"]) for s in sites])
            working = asyncio.create_task(analyze.analyze(
                concurrency=self.claim["concurrency"], client=self.client, gate=gate,
                on_progress=lambda *a: wake.set()))
            sending = asyncio.create_task(gate.send())
            reporting = asyncio.create_task(report())
            halted = asyncio.create_task(self.stop.event.wait())
            try:
                while not (working.done() or reporting.done() or halted.done()):
                    await asyncio.wait({working, reporting, halted}, return_when=asyncio.FIRST_COMPLETED,
                                       timeout=max(0.0, min(1.0, deadline - loop.time())))
                    if loop.time() >= deadline and not working.done():
                        self.stop("out_of_time")
                if self.stop.reason == "superseded":
                    return "superseded", None
                if reporting.done() and reporting.exception() is not None:
                    problem = reporting.exception()
                    if isinstance(problem, Superseded):
                        return "superseded", None
                    return "failed", f"could not report results: {_first_line(problem)}"
                if self.stop.reason:
                    # No new requests; those in flight are paid for, so let them finish.
                    gate.abort()
                    wait = SHUTDOWN - FINISH_RESERVE if self.stop.reason == "interrupted" else DRAIN
                    give_up = loop.time() + wait
                    while not working.done() and loop.time() < give_up:
                        await asyncio.wait({working}, timeout=0.2)
                        if self.stop.reason == "superseded":
                            return "superseded", None
                        if self.stop.reason == "interrupted":
                            give_up = min(give_up, self.stop.at + SHUTDOWN - FINISH_RESERVE)
                code = None
                if working.done():
                    if working.exception() is not None:
                        return "failed", self._safe(_first_line(working.exception()))
                    code = working.result()
                else:
                    working.cancel()
                    await asyncio.wait({working}, timeout=1.0)
                reporting.cancel()
                await asyncio.wait({reporting}, timeout=0.5)
                # One still in flight keeps its record, and counts as unknown.
                await self._within(self._flush(gate, reported, last=True), FINISH_RESERVE / 2)
                if code == analyze.ABORTED:
                    return gate.fatal or "no_credit", None
                if self.stop.reason:
                    return self.stop.reason, gate.failure
                return None, None
            finally:
                for task in (working, sending, reporting, halted):
                    task.cancel()
                await asyncio.wait({working, sending, reporting, halted}, timeout=0.5)

    async def run(self) -> tuple[str, str | None]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.claim["seconds_left"]
        gate = Gate(self.coordinator, self.stop, self.window)
        beating = asyncio.create_task(self._heartbeat([gate]))
        try:
            after = 0
            with open(os.devnull, "w") as nowhere, contextlib.redirect_stdout(nowhere):
                while after is not None:
                    if self.stop.reason:
                        return self.stop.reason, gate.failure
                    page = await self.stop.bounded(self.coordinator.pages(after))
                    after = page["next"]
                    if not page["sites"]:
                        continue
                    gate.calls, gate.probes = {}, []
                    outcome, error = await self._page(gate, page["sites"], deadline)
                    if outcome:
                        return outcome, error
            return "done", None
        finally:
            beating.cancel()
            await asyncio.wait({beating}, timeout=0.5)


def _secret_version(secret: str, version: str | None) -> str:
    """The key, from Secret Manager, with this job's own account."""
    if not (version and version.isdigit()):
        raise RuntimeError("no key version to read")
    with httpx.Client(timeout=30, trust_env=False) as http:
        token = http.get(_METADATA, headers={"Metadata-Flavor": "Google"}).raise_for_status().json()["access_token"]
        reply = http.get(f"{_SECRETS}/{secret}/versions/{version}:access",
                         headers={"Authorization": f"Bearer {token}"}).raise_for_status().json()
    return base64.b64decode(reply["payload"]["data"]).decode().strip()


def _key_source() -> Callable[[str | None], str]:
    """Read where the key comes from once, and take it out of the environment.
    Returns version -> key. The key is held only in the closure."""
    key = os.environ.pop("ANTHROPIC_API_KEY", "").strip()
    path = os.environ.pop("ANTHROPIC_API_KEY_FILE", "").strip()
    secret = os.environ.get("CLAUDE_KEY_SECRET", "").strip()
    if not key and path:
        key = Path(path).read_text().strip()
    if key:
        return lambda version: key
    if secret:
        return lambda version: _secret_version(secret, version)
    raise ValueError("no key")


async def run(coordinator: Coordinator, load_key: Callable[[str | None], str], *,
              heartbeat_every: float = 20.0, flush_every: float = FLUSH_EVERY,
              window: float = SEND_WINDOW) -> int:
    """Do one attempt and return the exit code."""
    stop = _Stop()
    attempt = coordinator.attempt_id
    generation, outcome, error, done = None, "failed", None, 0
    with _signals(stop, "interrupted"):
        try:
            claim = await stop.bounded(coordinator.claim())
            generation = claim["generation"]
            _say(event="start", attempt=attempt, generation=generation, phase=claim["phase"], sites=claim["total"])
            client = None
            try:
                if claim["phase"] != "analyze":
                    raise RuntimeError("not an analysis")
                key = await asyncio.to_thread(load_key, claim.get("key_version"))
                client = analyze.make_client(key)
                if client is None:
                    raise RuntimeError("no key")
            except Exception as exc:  # its message could hold anything
                logger.error("cannot start: %s", type(exc).__name__)
                outcome = "cannot_start"
            if client is not None:
                job = _Attempt(coordinator, claim, client, key, stop, heartbeat_every, flush_every, window)
                try:
                    outcome, error = await job.run()
                except Superseded:
                    outcome = "superseded"
                except Exception as exc:
                    outcome, error = "failed", job._safe(_first_line(exc))
                finally:
                    done = job.done
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(client.close(), 1.0)
            if outcome != "superseded":
                # "interrupted": this container is being shut down, and the job goes on.
                told = coordinator.finish("failed" if outcome == "interrupted" else outcome, error)
                await (stop.bounded(told) if stop.reason == "interrupted" else asyncio.wait_for(told, 60.0))
        except Superseded:
            outcome = "superseded"
        except Exception as exc:  # the coordinator is out of reach
            logger.error("could not talk to the coordinator: %s", type(exc).__name__)
    _say(event="end", attempt=attempt, generation=generation, outcome=outcome, counts={"sent": done})
    return {"done": 0, "stopped": 0, "out_of_time": 0, "interrupted": 0, "superseded": 0}.get(outcome, 1)


def main() -> int:
    names = ("COORDINATOR_URL", "ATTEMPT_ID", "ATTEMPT_TOKEN")
    values = [os.environ.get(n, "").strip() for n in names]
    os.environ.pop("ATTEMPT_TOKEN", None)
    missing = [n for n, v in zip(names, values) if not v]
    try:
        load_key = _key_source()
    except (OSError, ValueError):
        missing.append("a key (ANTHROPIC_API_KEY, ANTHROPIC_API_KEY_FILE or CLAUDE_KEY_SECRET)")
    if missing:
        print(f"Error: {', '.join(missing)} must be set.", file=sys.stderr)
        return 2
    _private_output()

    async def go() -> int:
        asyncio.get_running_loop().set_exception_handler(_loop_error)
        coordinator = Coordinator(*values)
        try:
            return await run(coordinator, load_key)
        finally:
            await coordinator.aclose()

    return asyncio.run(go())


if __name__ == "__main__":
    raise SystemExit(main())
