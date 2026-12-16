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
    if batch_id is not None:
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

    def start(self, csv_path) -> int:
        """Begin a run on this CSV. Returns the run's id."""
        if self.busy:
            raise RuntimeError("A run is already in progress.")
        path = Path(csv_path)
        run_id = db.create_run(path.name)
        self._launch(run_id, path, None, path.name, 0, 0)
        return run_id

    def resume(self, run_id: int) -> None:
        """Continue a stopped or failed run: the pending rows of its batch."""
        if self.busy:
            raise RuntimeError("A run is already in progress.")
        row = db.get_run(run_id)
        if row is None:
            raise ValueError(f"no run {run_id}")
        if row["state"] not in ("stopped", "failed"):
            raise ValueError(f"run {run_id} is {row['state']}; only a stopped or failed run can be resumed")
        if row["batch_id"] is None:
            raise ValueError("this run stopped before its list was read; start it again with the file")
        db.update_run(run_id, state="running", ended_at=None, error=None)
        self._launch(run_id, None, row["batch_id"], row["file_name"],
                     row["input_tokens"], row["output_tokens"])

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

    def _launch(self, run_id, csv_path, batch_id, file_name, input_tokens, output_tokens) -> None:
        from .analyze import Usage
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RuntimeError("A run is already in progress.")
            usage = Usage(input_tokens, output_tokens)
            self._state = dict(self._blank(), run_id=run_id, file_name=file_name, state="running")
            loop = asyncio.new_event_loop()
            task = loop.create_task(self._execute(run_id, csv_path, batch_id, usage))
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

    async def _execute(self, run_id: int, csv_path, batch_id, usage) -> None:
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
            problem = await preflight()
            if problem:
                state, error = "failed", problem
            else:
                rc = await run_pipeline(
                    csv_path, ingest_first=batch_id is None, scoped=True, batch_id=batch_id,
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
        if not exported and known["batch_id"] is not None:
            try:
                from .export import export
                if await _in_thread(export, batch_id=known["batch_id"], out_path=out_path,
                                    record=record) != 0:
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

