"""The order of a run, one phase at a time, so each can be its own job.

The same order as runner.run_pipeline: crawl, analyze, rescan, analyze again if
the rescan gained a page, then pin the results. What comes next is read from the
tables alone, so it survives a save and a new workspace. The crawl and rescan
phases need the browser, analyze needs the person's key; the stages are imported
only when run, so the web service can ask next_phase.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from .. import db, runstate
from .workspace import Workspace

logger = logging.getLogger(__name__)

_WHERE = {"crawl": "crawl_status = 'pending'",
          "analyze": "crawl_status = 'crawled' AND analyze_status = 'pending'",
          "rescan": db.RESCAN_CANDIDATE}
PHASES = (*_WHERE, "finish")


def next_phase(ws: Workspace) -> str | None:
    """"crawl", "analyze", "rescan", "finish" or None (finished). In `with ws`."""
    where, params = db.scope(ws.run_id)
    with db.get_conn() as conn:
        for phase, condition in _WHERE.items():
            if conn.execute(f"SELECT 1 FROM authors WHERE ({condition}){where} LIMIT 1", params).fetchone():
                return phase
    return None if db.get_run(ws.run_id)["state"] == "finished" else "finish"


async def run_phase(ws: Workspace, phase: str, *, concurrency: int | None = None, on_progress=None) -> int:
    """Run one phase, in `with ws`; save afterwards. Returns what the stage does:
    crawl's and analyze's exit code (analyze.ABORTED leaves its rows pending),
    the number of pages rescan gained, 0 for finish."""
    if phase not in PHASES:
        raise ValueError(f"unknown phase {phase!r}")
    if not ws.markdown:
        raise ValueError("this workspace was opened without page text")
    extra = {"on_progress": on_progress} if on_progress else {}

    if phase == "crawl":
        from ..crawl import crawl
        return await crawl(concurrency=concurrency, run_id=ws.run_id, **extra)

    if phase == "analyze":
        from ..analyze import Usage, analyze
        run = db.get_run(ws.run_id)
        usage = Usage(run["input_tokens"], run["output_tokens"])
        try:
            return await analyze(concurrency=concurrency, run_id=ws.run_id, usage=usage, **extra)
        finally:
            db.update_run(ws.run_id, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                          cost=usage.cost)

    if phase == "rescan":
        from ..crawl import rescan
        try:
            found = await rescan(concurrency=concurrency, run_id=ws.run_id, **extra)
        except Exception as exc:  # as the runner: a failed bonus step must not cost the run
            logger.error("rescan failed: %s", type(exc).__name__)
            found = 0
        # Each candidate gets one try a pass. rescan leaves unmarked those whose
        # link it won't follow, which would be asked for here for ever; only a new
        # crawl, which clears the mark, could change that.
        where, params = db.scope(ws.run_id)
        with db.get_conn() as conn:
            conn.execute(f"UPDATE authors SET rescanned = 1 WHERE ({db.RESCAN_CANDIDATE}){where}", params)
        return found

    runstate.bind_results(ws.run_id, final=True)
    db.update_run(ws.run_id, state="finished", error=None,
                  ended_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    return 0
