"""What a run's list is, and which result each of its sites shows.

A run's sites are in `run_sites` and never change because another run imported
the same site. Each site is pinned to one `site_results` snapshot, so a later
analysis of the site (by another run) doesn't change what this run shows.
`bind_results` pins; `run_rows` reads the run back in the shape export wants.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone, tzinfo
from zoneinfo import ZoneInfo

from .db import RESCAN_CANDIDATE, WORK_SITES, get_conn
from .diagnostics import redact

_REASON_LENGTH = 200
_NO_NEWER = "no newer result"
_EARLIER_CHECK = "an earlier check"

# Whose calendar dates are counted in: None is this computer's. The hosted app sets
# each person's (web/workspace.py), since its own clock is in UTC.
_ZONE: ContextVar[tzinfo | None] = ContextVar("time_zone", default=None)


@contextmanager
def in_time_zone(name: str):
    """Dates in this context are the calendar dates of the zone `name` (IANA)."""
    token = _ZONE.set(ZoneInfo(name))
    try:
        yield
    finally:
        _ZONE.reset(token)


def local_now() -> datetime:
    return datetime.now(timezone.utc).astimezone(_ZONE.get())


def today() -> date:
    return local_now().date()


def has_list(run_id: int) -> bool:
    """True if the run has any site: it can be resumed, and exported."""
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM run_sites WHERE run_id = ?", (run_id,)).fetchone() is not None


def has_work(run_id: int) -> bool:
    """True if a site of the run still needs the browser or the model: it is
    unpinned or has a refresh request (see db.WORK_SITES), and its `authors`
    row is waiting to be crawled, or crawled and waiting for analysis, or is
    one the rescan would fetch a contact page for."""
    with get_conn() as conn:
        return conn.execute(
            f"""SELECT 1 FROM authors
               WHERE url IN ({WORK_SITES})
                 AND (crawl_status = 'pending'
                      OR (crawl_status = 'crawled' AND analyze_status = 'pending')
                      OR ({RESCAN_CANDIDATE}))
               LIMIT 1""",
            (run_id,),
        ).fetchone() is not None


def _rescan_pending(conn, url: str) -> bool:
    """True if the site's row is one whose rescan hasn't been tried: a candidate,
    or a rescanned page still waiting for its analysis."""
    return conn.execute(
        f"""SELECT 1 FROM authors WHERE url = ?
              AND (({RESCAN_CANDIDATE})
                   OR (crawl_status = 'crawled' AND analyze_status = 'pending' AND rescanned = 1))""",
        (url,)).fetchone() is not None


def bind_results(run_id: int, *, final: bool = True) -> int:
    """Pin the run's sites to results; returns how many pins were set or moved.

    final=False (a stop, a failure, or the start of another pass): a site with
    no pin whose rescan hasn't been tried yet stays unpinned, so the next pass
    still works on it. final=True (the end of a pass, after the rescan stage)
    binds everything.

    - A site with no pin takes its latest snapshot, if it has one.
    - A site with `refresh_requested_at` takes a newer snapshot analysed at or
      after the request, if there is one, and clears the request and its error.
      Otherwise it keeps its pin. If its row is no longer pending (the crawl
      failed, or the analysis failed or was skipped) the attempt is over: the
      request is cleared and `refresh_error` says why. A row still pending (the
      run was stopped) keeps the request, so Resume finishes it.
    - Any other pinned site never changes.
    """
    changed = 0
    with get_conn() as conn:
        sites = conn.execute(
            "SELECT url, result_id, refresh_requested_at FROM run_sites WHERE run_id = ?", (run_id,)
        ).fetchall()
        for site in sites:
            if site["result_id"] is None:
                latest = conn.execute("SELECT MAX(id) FROM site_results WHERE url = ?",
                                      (site["url"],)).fetchone()[0]
                if latest is None or (not final and _rescan_pending(conn, site["url"])):
                    continue
                conn.execute("UPDATE run_sites SET result_id = ? WHERE run_id = ? AND url = ?",
                             (latest, run_id, site["url"]))
                changed += 1
            elif site["refresh_requested_at"] is not None:
                newer = conn.execute(
                    """SELECT MAX(id) FROM site_results
                       WHERE url = ? AND id > ? AND analyzed_at >= ?""",
                    (site["url"], site["result_id"], site["refresh_requested_at"]),
                ).fetchone()[0]
                if newer is None:
                    _note_refresh_failure(conn, run_id, site["url"])
                    continue
                conn.execute(
                    """UPDATE run_sites SET result_id = ?, refresh_requested_at = NULL, refresh_error = NULL
                       WHERE run_id = ? AND url = ?""",
                    (newer, run_id, site["url"]),
                )
                changed += 1
    return changed


def _note_refresh_failure(conn, run_id: int, url: str) -> None:
    """A refresh attempt that ended without a newer result: record why, keep the pin."""
    row = conn.execute(
        "SELECT crawl_status, crawl_error, analyze_status, analyze_error FROM authors WHERE url = ?", (url,)
    ).fetchone()
    if row is None:
        return
    if row["crawl_status"] == "failed":
        reason = row["crawl_error"] or row["analyze_error"]
    elif row["crawl_status"] == "crawled" and row["analyze_status"] in ("failed", "skipped"):
        reason = row["analyze_error"] or row["crawl_error"]
    else:
        return  # still pending (or nothing to blame): the request stays
    reason = " ".join(redact(reason).split())[:_REASON_LENGTH] or _NO_NEWER
    conn.execute(
        "UPDATE run_sites SET refresh_requested_at = NULL, refresh_error = ? WHERE run_id = ? AND url = ?",
        (f"{local_now():%Y-%m-%d}: {reason}", run_id, url),
    )


def local_date(stamp: str | None) -> str | None:
    """A stored UTC time ("YYYY-MM-DD HH:MM:SS") as a local date, or None if unreadable."""
    try:
        moment = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return f"{moment.astimezone(_ZONE.get()):%Y-%m-%d}"


def snapshot_dates(run_id: int) -> dict[str, str | None]:
    """url -> the local date the pinned snapshot was crawled, "age unknown" for a
    legacy snapshot (or one with no date), None for an unpinned site."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT rs.url, rs.result_id, s.crawled_at, s.legacy
               FROM run_sites rs LEFT JOIN site_results s ON s.id = rs.result_id
               WHERE rs.run_id = ?""", (run_id,)).fetchall()
    return {r["url"]: (None if r["result_id"] is None
                       else "age unknown" if r["legacy"] or not local_date(r["crawled_at"])
                       else local_date(r["crawled_at"])) for r in rows}


def refresh_info(run_id: int) -> dict[str, dict]:
    """url -> {refresh_error, refreshing} for the run's sites."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT url, refresh_requested_at, refresh_error FROM run_sites WHERE run_id = ?", (run_id,)
        ).fetchall()
    return {r["url"]: {"refresh_error": r["refresh_error"],
                       "refreshing": r["refresh_requested_at"] is not None} for r in rows}


# ── What state each site is in, and what a new pass queues ────────────────────

STATUSES = ("done", "pending", "failed", "refreshing", "refresh_failed")


def _site_rows() -> str:
    """The query behind site_status, counts, retryable_urls and prepare."""
    return f"""SELECT rs.url, rs.result_id, rs.refresh_requested_at, rs.refresh_error,
                       a.crawl_status, a.analyze_status, a.author_emails,
                       EXISTS (SELECT 1 FROM authors x WHERE x.url = rs.url AND ({RESCAN_CANDIDATE})) AS deferred,
                       s.author_emails AS s_author, s.rep_emails AS s_rep, s.crawl_note AS s_note
                FROM run_sites rs
                JOIN authors a ON a.url = rs.url
                LEFT JOIN site_results s ON s.id = rs.result_id
                WHERE rs.run_id = ?
                ORDER BY rs.position"""


def _status_of(r) -> str:
    if r["result_id"] is not None:
        if r["refresh_requested_at"] is not None:
            return "refreshing"
        return "refresh_failed" if r["refresh_error"] else "done"
    if r["crawl_status"] == "pending" or (r["crawl_status"] == "crawled" and r["analyze_status"] == "pending"):
        return "pending"
    if r["deferred"]:
        return "pending"  # analysed, its rescan still to try (bind_results(final=False) left it unpinned)
    return "failed"


def _sub_page_problem(r) -> bool:
    """A done site with no author or rep address whose snapshot has a crawl note."""
    return (r["result_id"] is not None and not r["s_author"] and not r["s_rep"]
            and bool((r["s_note"] or "").strip()))


def _is_retryable(r, status: str) -> bool:
    return status in ("failed", "refresh_failed") or (status == "done" and _sub_page_problem(r))


def site_status(run_id: int) -> dict[str, str]:
    """url -> exactly one of done, pending, failed, refreshing, refresh_failed."""
    with get_conn() as conn:
        return {r["url"]: _status_of(r) for r in conn.execute(_site_rows(), (run_id,))}


def counts(run_id: int) -> dict[str, int]:
    """How many sites are in each status, and how many Retry would act on."""
    result = {"total": 0, "done": 0, "pending": 0, "failed": 0, "refreshing": 0,
              "refresh_failed": 0, "retryable": 0}
    with get_conn() as conn:
        for r in conn.execute(_site_rows(), (run_id,)):
            status = _status_of(r)
            result["total"] += 1
            result[status] += 1
            result["retryable"] += _is_retryable(r, status)
    return result


def retryable_urls(run_id: int, urls=None) -> list[str]:
    """The sites Retry would act on, limited to `urls` if given."""
    wanted = None if urls is None else set(urls)
    with get_conn() as conn:
        return [r["url"] for r in conn.execute(_site_rows(), (run_id,))
                if (wanted is None or r["url"] in wanted) and _is_retryable(r, _status_of(r))]


def _requeue_failed(conn, r) -> str:
    """Put an unpinned failed site back in the queue: "analyze" for a failed
    analysis, else "crawl" (the crawl failed, the analysis was skipped for too
    little text, or it is an old-model row)."""
    if r["crawl_status"] == "crawled" and r["analyze_status"] == "failed":
        conn.execute("UPDATE authors SET analyze_status = 'pending' WHERE url = ?", (r["url"],))
        return "analyze"
    conn.execute("UPDATE authors SET crawl_status = 'pending' WHERE url = ?", (r["url"],))
    return "crawl"


def apply_review(run_id: int, kinds: dict[str, str], refresh_urls=()) -> dict:
    """What a run does with the sites of a reviewed list (see planning.classify),
    once its list is stored. `kinds` maps page_key -> kind; `refresh_urls` are the
    outdated sites the user chose to refresh. Sites are matched to the run's
    sites by page_key, not by the url as written in the list.

    - reuse, and outdated sites not chosen: pinned to their latest snapshot now.
    - outdated sites chosen: pinned the same way, with a refresh request and the
      row set to pending (as prepare("refresh") does).
    - retry: queued as prepare("retry") queues an unpinned failed site.
    - new: nothing; the row is pending already.
    Returns {"pinned", "refresh", "crawl", "analyze"} counts.
    """
    from .ingest import _key
    wanted = {k for k in map(_key, refresh_urls) if k is not None}
    done = {"pinned": 0, "refresh": 0, "crawl": 0, "analyze": 0}
    with get_conn() as conn:
        rows = {}
        for r in conn.execute(_site_rows(), (run_id,)).fetchall():
            key = _key(r["url"])
            if key is not None:
                rows.setdefault(key, r)
        for key, kind in kinds.items():
            r = rows.get(key)
            if r is None or kind == "new":
                continue
            url = r["url"]
            if kind == "retry":
                if r["result_id"] is None and _status_of(r) == "failed":
                    done[_requeue_failed(conn, r)] += 1
                continue
            if kind not in ("reuse", "outdated") or r["result_id"] is not None:
                continue
            latest = conn.execute("SELECT MAX(id) FROM site_results WHERE url = ?", (url,)).fetchone()[0]
            if latest is None:
                continue
            conn.execute("UPDATE run_sites SET result_id = ? WHERE run_id = ? AND url = ?", (latest, run_id, url))
            done["pinned"] += 1
            if kind == "outdated" and key in wanted:
                conn.execute("UPDATE run_sites SET refresh_requested_at = datetime('now'), refresh_error = NULL "
                             "WHERE run_id = ? AND url = ?", (run_id, url))
                conn.execute("UPDATE authors SET crawl_status = 'pending' WHERE url = ?", (url,))
                done["refresh"] += 1
    return done


def prepare(run_id: int, action: str, urls=None) -> dict:
    """Queue what a pass of `action` ("resume", "retry", "refresh") works on.

    Binds first, so a site another run has since analysed is adopted rather
    than crawled again. Then, in one transaction, puts the sites back to
    pending. Old error texts stay until a new outcome replaces them. Returns
    what it queued: {"crawl", "analyze", "refresh", "moved"} counts.
    """
    if action not in ("resume", "retry", "refresh"):
        raise ValueError(f"unknown action {action!r}")
    queued = {"crawl": 0, "analyze": 0, "refresh": 0, "moved": 0}
    bind_results(run_id, final=False)
    if action == "resume":
        return queued
    wanted = None if urls is None else set(urls)
    with get_conn() as conn:
        for r in conn.execute(_site_rows(), (run_id,)).fetchall():
            url = r["url"]
            if wanted is not None and url not in wanted:
                continue
            status = _status_of(r)
            pinned = r["result_id"] is not None
            if action == "refresh" and pinned:
                conn.execute("UPDATE run_sites SET refresh_requested_at = datetime('now'), refresh_error = NULL "
                             "WHERE run_id = ? AND url = ?", (run_id, url))
                conn.execute("UPDATE authors SET crawl_status = 'pending' WHERE url = ?", (url,))
                queued["refresh"] += 1
                continue
            if not _is_retryable(r, status):
                continue
            if status == "failed":
                queued[_requeue_failed(conn, r)] += 1
                continue
            # a pinned site with a sub-page problem or a failed refresh
            better = conn.execute(
                """SELECT MAX(id) FROM site_results
                   WHERE url = ? AND id > ?
                     AND (COALESCE(author_emails, '') != '' OR COALESCE(rep_emails, '') != ''
                          OR TRIM(COALESCE(crawl_note, '')) = '')""",
                (url, r["result_id"])).fetchone()[0]
            if better is not None:
                conn.execute("UPDATE run_sites SET result_id = ?, refresh_requested_at = NULL, "
                             "refresh_error = NULL WHERE run_id = ? AND url = ?", (better, run_id, url))
                queued["moved"] += 1
            else:
                conn.execute("UPDATE run_sites SET refresh_requested_at = datetime('now'), refresh_error = NULL "
                             "WHERE run_id = ? AND url = ?", (run_id, url))
                conn.execute("UPDATE authors SET crawl_status = 'pending' WHERE url = ?", (url,))
                queued["refresh"] += 1
    return queued


def _refresh_note(r) -> str:
    """For a pinned site whose refresh failed: both dates, never an address."""
    date, _, reason = (r["refresh_error"] or "").partition(": ")
    if not reason:  # no date part
        date, reason = "an earlier date", date
    shown = _EARLIER_CHECK if r["s_legacy"] else (local_date(r["s_crawled"]) or _EARLIER_CHECK)
    return redact(f"Refresh on {date} failed ({reason}); showing the result from {shown}")


def run_rows(run_id: int) -> list[dict]:
    """The run's sites in list order, with the keys export's row query gives.

    A pinned site shows its snapshot, as a successful crawl and analysis, with
    the snapshot's crawl note as `crawl_error`. An unpinned site shows its live
    `authors` row. The source columns come from the site's first `run_sources`
    row; with none, from `authors` if that row still belongs to the run's batch.
    """
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT a.url, a.crawl_status, a.crawl_error, a.analyze_status, a.analyze_error,
                      a.author_emails, a.rep_emails, a.check_emails, a.contact_links, a.page_status,
                      a.contact_page_url, a.email_pages, a.source_award, a.source_url, a.batch_id,
                      s.id AS snap_id, s.author_emails AS s_author, s.rep_emails AS s_rep,
                      s.check_emails AS s_check, s.contact_links AS s_links,
                      s.page_status AS s_page_status, s.contact_page_url AS s_contact_page,
                      s.email_pages AS s_pages, s.crawl_note AS s_note,
                      s.crawled_at AS s_crawled, s.legacy AS s_legacy, rs.refresh_error AS refresh_error,
                      q.source_award AS q_award, q.source_url AS q_url, q.url AS q_present,
                      r.batch_id AS run_batch
               FROM run_sites rs
               JOIN authors a ON a.url = rs.url
               JOIN runs r ON r.id = rs.run_id
               LEFT JOIN site_results s ON s.id = rs.result_id
               LEFT JOIN run_sources q ON q.run_id = rs.run_id AND q.url = rs.url AND q.position = 0
               WHERE rs.run_id = ?
               ORDER BY rs.position""",
            (run_id,),
        ).fetchall()
    result = []
    for r in rows:
        row = {
            "url": r["url"], "crawl_status": r["crawl_status"], "crawl_error": r["crawl_error"],
            "analyze_status": r["analyze_status"], "analyze_error": r["analyze_error"],
            "author_emails": r["author_emails"], "rep_emails": r["rep_emails"],
            "check_emails": r["check_emails"], "contact_links": r["contact_links"],
            "page_status": r["page_status"], "contact_page_url": r["contact_page_url"],
            "email_pages": r["email_pages"], "batch_id": r["batch_id"],
        }
        if r["snap_id"] is not None:
            row.update(
                crawl_status="crawled", analyze_status="done", crawl_error=r["s_note"], analyze_error=None,
                author_emails=r["s_author"], rep_emails=r["s_rep"], check_emails=r["s_check"],
                contact_links=r["s_links"], page_status=r["s_page_status"],
                contact_page_url=r["s_contact_page"], email_pages=r["s_pages"],
            )
            if r["refresh_error"]:
                row["crawl_error"] = "; ".join(filter(None, [row["crawl_error"], _refresh_note(r)]))
        if r["q_present"] is not None:
            row["source_award"], row["source_url"] = r["q_award"], r["q_url"]
        elif r["batch_id"] == r["run_batch"]:
            row["source_award"], row["source_url"] = r["source_award"], r["source_url"]
        else:
            row["source_award"], row["source_url"] = None, None
        result.append(row)
    return result
