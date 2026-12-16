"""Runs the whole pipeline for one input file in a background thread.

The window (step 3) calls start() / stop() / resume() and polls progress().
Stopping cancels the running stage; every finished site is already saved, so
resume() carries on with what is left and then exports. Each run gets a row in
the `runs` table and its own CSV in data/outputs/runs/.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path

from . import db
from .config import OUTPUTS_DIR

logger = logging.getLogger(__name__)

RUNS_DIR = OUTPUTS_DIR / "runs"


class RunnerBusy(RuntimeError):
    pass


class Runner:
    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._stop_requested = False
        self._lock = threading.Lock()
        self._progress = {"stage": "", "done": 0, "total": 0}
        self.run_id: int | None = None

    # ── Controls (any thread) ────────────────────────────────────────────────

    def start(self, csv_path: Path) -> int:
        """Begin a run on a list of URLs. Returns the run's id."""
        csv_path = Path(csv_path)
        with self._lock:
            self._ensure_idle()
            run_id = db.create_run(csv_path.name)
            self._launch(run_id, csv_path)
        return run_id

    def resume(self, run_id: int) -> None:
        """Carry on with a stopped or failed run: what is left, then export."""
        with self._lock:
            self._ensure_idle()
            run = db.get_run(run_id)
            if run is None:
                raise ValueError(f"no run {run_id}")
            if run["state"] not in ("stopped", "failed"):
                raise ValueError(f"run {run_id} is {run['state']}, not stopped")
            if run["batch_id"] is None:
                raise ValueError(f"run {run_id} stopped before its list was loaded; start it again")
            db.update_run(run_id, state="running", ended_at=None, error=None)
            self._launch(run_id, None, run["batch_id"])

    def stop(self) -> None:
        """Ask the run to stop. Returns at once; poll is_running()."""
        with self._lock:
            self._stop_requested = True
            if self._loop and self._task:
                self._loop.call_soon_threadsafe(self._task.cancel)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def progress(self) -> dict:
        return {"run_id": self.run_id, **self._progress}

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    # ── Inside ───────────────────────────────────────────────────────────────

    def _ensure_idle(self) -> None:
        if self.is_running():
            raise RunnerBusy("a run is already in progress")

    def _launch(self, run_id: int, csv_path: Path | None, batch_id: int | None = None) -> None:
        self.run_id = run_id
        self._stop_requested = False
        self._progress = {"stage": "starting", "done": 0, "total": 0}
        self._thread = threading.Thread(
            target=self._thread_main, args=(run_id, csv_path, batch_id), daemon=True)
        self._thread.start()

    def _on_progress(self, stage: str, done: int, total: int) -> None:
        self._progress = {"stage": stage, "done": done, "total": total}

    def _thread_main(self, run_id: int, csv_path: Path | None, batch_id: int | None) -> None:
        try:
            state, error = asyncio.run(self._guarded(run_id, csv_path, batch_id))
        except Exception as exc:  # last resort: the run must never stay 'running'
            logger.exception("Run %d crashed", run_id)
            state, error = "failed", str(exc)
        db.update_run(run_id, state=state, error=error, ended_at=_now())
        self._progress = {"stage": state, "done": self._progress["done"], "total": self._progress["total"]}

    async def _guarded(self, run_id, csv_path, batch_id) -> tuple[str, str | None]:
        with self._lock:
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.create_task(self._pipeline(run_id, csv_path, batch_id))
            if self._stop_requested:  # stop() came in before the task existed
                self._task.cancel()
            task = self._task
        try:
            return await task
        except asyncio.CancelledError:
            return "stopped", None

    async def _pipeline(self, run_id, csv_path, batch_id) -> tuple[str, str | None]:
        from .analyze import ABORTED, Usage, analyze, check_llm
        from .crawl import check_browser, crawl, rescan
        from .export import export
        from .ingest import ingest

        usage = Usage()
        row = db.get_run(run_id)
        usage.input_tokens, usage.output_tokens = row["input_tokens"], row["output_tokens"]
        saved = lambda: db.update_run(  # noqa: E731 - keep the totals current if we are cancelled
            run_id, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, cost=usage.cost)
        progress = self._on_progress

        try:
            for problem in (await check_llm(), await check_browser()):
                if problem:
                    return "failed", problem

            if batch_id is None:
                progress("ingest", 0, 0)
                if await asyncio.to_thread(ingest, csv_path) != 0:
                    return "failed", "The list could not be read. Is it a CSV with a website in the first column?"
                with db.get_conn() as conn:
                    batch_id = conn.execute("SELECT MAX(batch_id) FROM authors").fetchone()[0]
                    sites = conn.execute("SELECT COUNT(*) FROM authors WHERE batch_id = ?", (batch_id,)).fetchone()[0]
                db.update_run(run_id, batch_id=batch_id, sites=sites)

            await crawl(on_progress=progress, batch_id=batch_id)
            if await analyze(on_progress=progress, batch_id=batch_id, usage=usage) == ABORTED:
                return "failed", "Claude refused the requests (key, credit or spending limit). Finished sites are saved."
            saved()
            try:
                gained = await rescan(on_progress=progress, batch_id=batch_id)
            except Exception:  # a failed bonus step must not cost the export
                logger.exception("Rescan failed")
                gained = 0
            if gained > 0 and await analyze(on_progress=progress, batch_id=batch_id, usage=usage) == ABORTED:
                return "failed", "Claude refused the requests (key, credit or spending limit). Finished sites are saved."

            progress("export", 0, 0)
            out = RUNS_DIR / f"run-{run_id}.csv"
            if await asyncio.to_thread(export, False, batch_id, out) != 0:
                return "failed", "The results file could not be written."
            db.update_run(run_id, csv_path=str(out), counts=json.dumps(_counts(out)))
            return "finished", None
        finally:
            saved()


def _counts(csv_file: Path) -> dict[str, int]:
    import csv
    counts: dict[str, int] = {}
    with csv_file.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            counts[r["status"]] = counts.get(r["status"], 0) + 1
    return counts


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
