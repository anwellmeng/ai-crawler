"""Run the whole pipeline for one list of author sites.

run_pipeline() is the one definition of the order: ingest, crawl, analyze,
rescan, analyze again if the rescan gained a page, export. The `run` command
calls it as it always did (no batch scope, no callbacks, same printed output).
The desktop app uses the Run class, which runs it in a background thread with
its own event loop, so a window can start, watch, stop and resume it.

Finished sites are saved the moment they finish. Stopping cancels what is in
flight; resuming does the pending rows of that batch again from the start of
the pipeline and never reads the CSV a second time. A stopped run still writes
its CSV and mailing list, but records none of the addresses as exported.
"""

from __future__ import annotations

import asyncio
import csv
import functools
import json
import logging
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import db
from .config import OUTPUTS_DIR
from .ingest import ListPlan
from .runstate import apply_review, counts, has_list, has_work, prepare, retryable_urls, site_status

logger = logging.getLogger(__name__)


# ── The pipeline ──────────────────────────────────────────────────────────────

def _latest_batch() -> int | None:
    with db.get_conn() as conn:
        return conn.execute("SELECT MAX(batch_id) FROM authors").fetchone()[0]


async def _in_thread(fn, *args, **kwargs):
    """Call a blocking function off the event loop, so stop() is heard at once.

    A thread cannot be cancelled. If the caller is cancelled (however often),
    this still waits for the call to finish and only then raises CancelledError,
    so two exports never write the same file together.
    """
    work = asyncio.get_running_loop().run_in_executor(None, functools.partial(fn, *args, **kwargs))
    cancelled = False
    while not work.done():
        try:
            await asyncio.wait([work])  # unlike `await work`, never cancels it
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if work.exception():
            logger.error("%s failed while the run was stopping", fn.__name__, exc_info=work.exception())
        raise asyncio.CancelledError
    return work.result()


async def run_pipeline(
    csv_path=None,
    *,
    ingest_first: bool = True,
    scoped: bool = False,
    batch_id: int | None = None,
    run_id: int | None = None,
    concurrency: int | None = None,
    all_batches: bool = False,
    out_path: Path | None = None,
    on_stage: Callable[[str], None] | None = None,
    on_progress=None,
    on_batch: Callable[[int], None] | None = None,
    usage=None,
    record=None,
) -> int:
    """Run the stages and return the exit code `run` gives.

    Stops early if ingest fails or analyze aborts (bad key, spend limit). A
    crawl or analyze where nothing succeeded does not stop the run: export
    still writes the reason for every site, and the run returns 1 at the end.

    scoped=True (the app): after ingest, the stages and the export are limited to
    the batch ingest just stamped, and on_batch(batch_id) is told which. Pass
    batch_id with ingest_first=False to continue a batch. Unscoped (the `run`
    command), a stage works on every pending row, as it always did. record is
    passed to export (see there).

    With run_id (the app, whose run has its list already) the stages work on that
    run's sites, whatever batch they are stamped with now, the run's results are
    pinned just before export, and export writes the run's list.
    """
    from .analyze import ABORTED, analyze
    from .crawl import crawl, rescan
    from .export import export
    from .ingest import ingest

    def stage(name: str) -> None:
        if on_stage:
            on_stage(name)

    # Keyword arguments are passed only when they carry something, so a stage
    # called by `run` is called exactly as before.
    extra: dict = {}
    nothing_succeeded = False

    async def analyze_stage(label: str) -> bool:
        """False if analyze aborted. Notes a stage where nothing succeeded."""
        nonlocal nothing_succeeded
        stage(label)
        rc = await analyze(concurrency=concurrency, **extra, **({"usage": usage} if usage else {}))
        if rc == ABORTED:
            print("\nAnalyze stopped early. Pipeline aborted.")
            return False
        nothing_succeeded |= rc != 0
        return True

    def read_list() -> tuple[int, int | None]:
        rc = ingest(csv_path)
        if rc != 0 or not scoped:
            return rc, batch_id
        # Recorded here, in the worker thread: a stop during ingest must not
        # lose the batch, or the run could not be resumed.
        new = _latest_batch()
        if on_batch:
            on_batch(new)
        return rc, new

    if ingest_first:
        stage("ingest")
        rc, batch_id = await _in_thread(read_list)
        if rc != 0:
            print(f"\nStage 'ingest' exited with code {rc}. Pipeline aborted.")
            return rc
    if batch_id is not None:
        extra["batch_id"] = batch_id
    if run_id is not None:
        extra["run_id"] = run_id
    if on_progress:
        extra["on_progress"] = on_progress

    stage("crawl")
    nothing_succeeded |= await crawl(concurrency=concurrency, **extra) != 0
    if not await analyze_stage("analyze"):
        return 1

    stage("rescan")
    try:
        found = await rescan(concurrency=concurrency, **extra)
    except Exception as exc:  # a failed bonus step must not cost the export
        print(f"Rescan failed ({exc}); continuing.")
        logger.exception("Rescan failed")
        found = 0
    if found > 0 and not await analyze_stage("analyze (rescanned pages)"):
        return 1

    stage("export")
    keep = {"record": record} if record else {}
    if run_id is not None:
        from .runstate import bind_results
        await _in_thread(bind_results, run_id, final=True)
        rc = await _in_thread(export, batch_id=batch_id, run_id=run_id, out_path=out_path, **keep)
    elif batch_id is not None:
        rc = await _in_thread(export, batch_id=batch_id, out_path=out_path, **keep)
    else:
        rc = await _in_thread(export, all_batches=all_batches, **keep)
    if rc != 0:
        print(f"\nStage 'export' exited with code {rc}. Pipeline aborted.")
        return rc

    if nothing_succeeded:
        print("\nPipeline finished, but a stage had work and none of it succeeded. See the export notes.")
        return 1
    print("\nPipeline complete.")
    return 0


async def preflight() -> str | None:
    """What the app checks before a run: a problem in plain words, or None."""
    from .analyze import check_llm
    from .crawl import check_browser
    return await check_llm() or await check_browser()


# ── The app's run ─────────────────────────────────────────────────────────────

class Run:
    """One run at a time, in a background thread. Safe to call from the window's threads."""

    def __init__(self, concurrency: int | None = None):
        self.concurrency = concurrency
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._state = self._blank()

    @staticmethod
    def _blank() -> dict:
        return {"run_id": None, "file_name": None, "state": "idle", "stage": "", "done": 0, "total": 0,
                "counts": {}, "input_tokens": 0, "output_tokens": 0, "cost": 0.0,
                "error": None, "csv_path": None}

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state, counts=dict(self._state["counts"]))

    def _set(self, **fields) -> None:
        with self._lock:
            self._state.update(fields)

    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self, source, file_name: str | None = None, *, kinds: dict[str, str] | None = None,
              refresh=()) -> int:
        """Begin a run on a list: a ListPlan the caller has read (with the file's
        name), or the path of a file, which the run reads itself. Returns the
        run's id. `kinds` (page_key -> kind, from planning.classify) and
        `refresh` (the outdated sites to fetch again) are a reviewed list's
        choices; they are applied in the same worker step as storing the list."""
        if self.busy:
            raise RuntimeError("A run is already in progress.")
        if isinstance(source, ListPlan):
            name = file_name or source.file_name
        else:
            source = Path(source)
            name = file_name or source.name
        run_id = db.create_run(name)
        review = None if kinds is None else (dict(kinds), list(refresh))
        self._launch(run_id, source, None, name, 0, 0, review=review)
        return run_id

    def resume(self, run_id: int) -> None:
        """Continue a stopped or failed run: the pending sites of its list."""
        self.continue_run(run_id, "resume")

    def continue_run(self, run_id: int, action: str, urls=None) -> None:
        """Another pass over a finished, stopped or failed run's list, without
        reading the file again. `action`: "resume" (the sites that never
        finished), "retry" (the failed ones, or `urls` among them) or "refresh"
        (fetch again, `urls` or every site that has a result). Raises ValueError,
        in words fit to show, when the pass would do nothing."""
        if self.busy:
            raise RuntimeError("A run is already in progress.")
        if action not in ("resume", "retry", "refresh"):
            raise ValueError(f"unknown action {action!r}")
        row = db.get_run(run_id)
        if row is None:
            raise ValueError(f"no run {run_id}")
        if row["state"] in ("running", "stopping"):
            raise ValueError("this run is still going")
        allowed = ("stopped", "failed") if action == "resume" else ("finished", "stopped", "failed")
        if row["state"] not in allowed:
            raise ValueError(f"run {run_id} is {row['state']}; only a stopped or failed run can be resumed"
                             if action == "resume" else f"run {run_id} is {row['state']}")
        if not has_list(run_id):
            raise ValueError("this run stopped before its list was read; start it again with the file")
        wanted = None if urls is None else [str(u) for u in urls]
        have = counts(run_id)
        if action == "resume":
            csv_path = row["csv_path"]
            # A stopped run always has the recording of its exported addresses
            # left, so it can always be resumed; a failed one only if it has sites left.
            if (row["state"] == "failed" and have["pending"] + have["refreshing"] == 0
                    and not has_work(run_id) and csv_path and Path(csv_path).is_file()):
                raise ValueError("every website in this run has finished; there is nothing to resume")
        elif action == "retry":
            if not retryable_urls(run_id, wanted):
                raise ValueError("no website in this run needs another try")
        else:
            status = site_status(run_id)
            retryable = set(retryable_urls(run_id, wanted))
            if not any((wanted is None or u in wanted) and (s in ("done", "refresh_failed", "refreshing")
                                                             or u in retryable)
                       for u, s in status.items()):
                raise ValueError("no website in this run has a result to refresh")
        db.update_run(run_id, state="running", ended_at=None, error=None)
        self._launch(run_id, None, row["batch_id"], row["file_name"],
                     row["input_tokens"], row["output_tokens"], action=action, urls=wanted)

    def stop(self) -> None:
        """Ask the run to stop. Returns at once; watch snapshot()['state']."""
        with self._lock:
            loop, task = self._loop, self._task
            if not (self._thread and self._thread.is_alive() and loop and task):
                return
            if self._state["state"] != "running":  # already stopping, or over
                return
            self._state["state"] = "stopping"
        loop.call_soon_threadsafe(task.cancel)

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread:
            thread.join(timeout)

    def _launch(self, run_id, source, batch_id, file_name, input_tokens, output_tokens,
                action=None, urls=None, review=None) -> None:
        from .analyze import Usage
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RuntimeError("A run is already in progress.")
            usage = Usage(input_tokens, output_tokens)
            self._state = dict(self._blank(), run_id=run_id, file_name=file_name, state="running")
            loop = asyncio.new_event_loop()
            task = loop.create_task(self._execute(run_id, source, batch_id, usage, action, urls, review))
            self._loop, self._task = loop, task
            self._thread = threading.Thread(
                target=self._work, args=(loop, task), name=f"run-{run_id}", daemon=True)
            self._thread.start()

    def _work(self, loop, task) -> None:
        try:
            loop.run_until_complete(task)
        except asyncio.CancelledError:  # stop() arrived after the last step
            pass
        except BaseException:  # _execute handles its own errors; never let the thread die silently
            logger.exception("Run thread failed")
        finally:
            loop.close()

    def _save_usage(self, run_id: int, usage) -> None:
        self._set(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, cost=usage.cost)
        db.update_run(run_id, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                      cost=usage.cost)

    async def _execute(self, run_id: int, source, batch_id, usage, action=None, urls=None,
                       review=None) -> None:
        """`source` is the list a new run reads (a ListPlan or a path); None when
        a run is continued, whose list is stored already. `action` and `urls` say
        how: see continue_run. `review` is (kinds, refresh) of a reviewed list."""
        out_path = OUTPUTS_DIR / "runs" / f"run-{run_id}.csv"
        known = {"batch_id": batch_id, "stage": ""}
        db.update_run(run_id, csv_path=str(out_path))
        self._set(csv_path=str(out_path))

        def on_stage(name: str) -> None:
            known["stage"] = name
            self._set(stage=name, done=0, total=0)
            self._save_usage(run_id, usage)

        def on_batch(new: int) -> None:
            known["batch_id"] = new
            db.update_run(run_id, batch_id=new)

        def on_progress(_stage: str, done: int, total: int) -> None:
            self._set(done=done, total=total, input_tokens=usage.input_tokens,
                      output_tokens=usage.output_tokens, cost=usage.cost)

        # What the exports listed, recorded only once the final state is known:
        # a stop can arrive while an export is already running on its thread.
        listed: list[tuple[list[str], int]] = []

        def record(addresses: list[str], batch: int) -> None:
            listed.append((addresses, batch))

        state, error, exported = "finished", None, False
        try:
            rc = 0
            if source is not None:
                # Stored in the worker thread, with the batch noted there: a stop
                # during ingest must not lose the list, or the run could not resume.
                from . import ingest as ingest_module
                on_stage("ingest")
                path = None if isinstance(source, ListPlan) else source
                def store() -> int:
                    # One worker step: a stop can't fall between the list and the review.
                    code = ingest_module.ingest(
                        path or Path(source.file_name),
                        plan=source if isinstance(source, ListPlan) else None,
                        run_id=run_id, on_batch=on_batch)
                    if code == 0 and review is not None:
                        applied = apply_review(run_id, *review)
                        logger.info("Run %s: review applied %s", run_id, applied)
                    return code

                rc = await _in_thread(store)
                if rc != 0:
                    state, error = "failed", self._explain(rc, "ingest")
            if action:
                queued = await _in_thread(prepare, run_id, action, urls)
                logger.info("Run %s: %s queued %s", run_id, action, queued)
            # Only a run with work for the browser or the model needs them to be
            # working: one whose list is done already can still be exported.
            problem = await preflight() if rc == 0 and has_work(run_id) else None
            if problem:
                state, error = "failed", problem
            elif rc == 0:
                rc = await run_pipeline(
                    None, ingest_first=False, scoped=True, batch_id=known["batch_id"], run_id=run_id,
                    concurrency=self.concurrency, out_path=out_path, on_stage=on_stage,
                    on_progress=on_progress, on_batch=on_batch, usage=usage, record=record)
                exported = known["stage"] == "export"
                if rc != 0:
                    refused = self._list_problem() if exported else None
                    state, error = "failed", refused or self._explain(rc, known["stage"])
        except asyncio.CancelledError:
            state = "stopped"
        except Exception as exc:
            logger.exception("Run %s failed", run_id)
            state, error = "failed", f"Something went wrong: {exc}"

        # A stopped or broken run still gets the CSV of whatever is finished.
        if not exported and has_list(run_id):
            try:
                from .export import export
                from .runstate import bind_results
                # A stopped run shows pinned results too; a site whose rescan is still to try stays unpinned.
                await _in_thread(bind_results, run_id, final=False)
                if await _in_thread(export, batch_id=known["batch_id"], run_id=run_id,
                                    out_path=out_path, record=record) != 0:
                    # No CSV, also after a stop or another failure: say why.
                    error = " ".join(filter(None, [error, self._list_problem()])) or None
            except asyncio.CancelledError:  # stop() during this export; it has finished
                pass
            except Exception:
                logger.exception("Run %s: could not write the CSV", run_id)
        # A stopped run records nothing, so later lists don't say "exported before".
        if state != "stopped":
            try:
                from .suppress import record_exported
                for addresses, batch in listed:
                    record_exported(addresses, batch)
            except Exception as exc:
                logger.exception("Run %s: could not record the exported addresses", run_id)
                state, error = "failed", f"Something went wrong: {exc}"
        counts = self._count_statuses(out_path)
        self._save_usage(run_id, usage)
        db.update_run(run_id, state=state, error=error, ended_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), counts=json.dumps(counts),
                      sites=sum(counts.values()), batch_id=known["batch_id"])
        self._set(state=state, error=error, counts=counts,
                  csv_path=str(out_path) if out_path.exists() else None)

    @staticmethod
    def _list_problem() -> str | None:
        """Why export refuses to write anything, if the do-not-email list can't be honoured."""
        from .suppress import load_do_not_email
        try:
            load_do_not_email()
        except ValueError as exc:
            return f"Nothing was exported. {exc}"
        return None

    @staticmethod
    def _explain(rc: int, stage: str) -> str:
        if stage == "ingest":
            return "The file has no usable web addresses, or it could not be read."
        if stage.startswith("analyze"):  # the only way analyze ends the run early is an abort
            return ("Claude refused the request (a wrong key, no credit left or the spending limit). "
                    "Finished sites are saved; resume after fixing it.")
        if stage == "export":
            return "Some steps had work and none of it succeeded. The CSV says why for each site."
        return "The run stopped early. Finished sites are saved."

    @staticmethod
    def _count_statuses(path: Path) -> dict[str, int]:
        try:
            with path.open(newline="", encoding="utf-8") as f:
                return dict(Counter(row["status"] for row in csv.DictReader(f)))
        except OSError:
            return {}

