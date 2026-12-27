"""What the app does anyway when somebody looks, done once a day for everybody,
and the dropping of old page text.

Each person has a transaction of their own, so row security stays on, and it
holds the jobs' lock: no job starts or finishes meanwhile. Only numbers are logged.
"""

from __future__ import annotations

import logging

from . import adding, exports, reviews
from .jobs import Jobs

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)  # the counts line; the app's other loggers stay at WARNING

PAGE_TEXT_DAYS = 90


def _drop_page_text(conn) -> int:
    """Forget the text of pages read long ago, unless an unfinished job may still
    need it. A contact page is only followed if its link stands in that text, so
    an analysed site isn't visited again. One still waiting for its analysis is
    read again by the next search (Jobs._search_step)."""
    return conn.execute(
        "UPDATE app.sites s SET markdown = NULL, rescanned = s.rescanned OR s.analyze_status = 'done' "
        "WHERE s.markdown IS NOT NULL AND coalesce(s.crawled_at, s.updated_at) <= now() - make_interval(days => %s) "
        "AND NOT EXISTS (SELECT 1 FROM app.site_claims c WHERE c.owner_id = s.owner_id AND c.site_id = s.id) "
        "AND NOT EXISTS (SELECT 1 FROM app.run_sites rs JOIN app.jobs j "
        "                ON j.owner_id = rs.owner_id AND j.run_id = rs.run_id "
        "                WHERE rs.owner_id = s.owner_id AND rs.site_id = s.id "
        "                AND j.state NOT IN ('done', 'stopped', 'failed'))", (PAGE_TEXT_DAYS,)).rowcount


_STEPS = {"export_texts": exports._drop_expired, "export_previews": exports._drop_old_previews,
          "reviews": reviews._tidy, "discoveries": adding._drop_untouched, "page_texts": _drop_page_text}


def run(jobs: Jobs) -> dict:
    """How many of each were dropped. Raises, after everybody else has been seen
    to, if anyone's couldn't be, so that the caller tries again."""
    with jobs.store.as_service() as conn:
        counts = {"sessions": conn.execute("SELECT app.drop_old_sessions() AS n").fetchone()["n"]}
        people = [r["id"] for r in conn.execute("SELECT app.people_ids() AS id")]
    counts.update(dict.fromkeys(_STEPS, 0))
    failed = 0
    for user_id in people:
        try:
            with jobs._locked(user_id) as conn:
                done = {name: step(conn) for name, step in _STEPS.items()}
        except Exception as exc:  # their rows are as before; the others still get theirs
            logger.error("clean-up failed for one person: %s", type(exc).__name__)
            failed += 1
            continue
        for name, n in done.items():  # only what was committed
            counts[name] += n
    logger.info("clean-up: %s failed=%d", " ".join(f"{name}={n}" for name, n in counts.items()), failed)
    if failed:
        raise RuntimeError("the clean-up didn't finish")
    return counts
