"""What a run's list is, and which result each of its sites shows.

A run's sites are in `run_sites` and never change because another run imported
the same site. Each site is pinned to one `site_results` snapshot, so a later
analysis of the site (by another run) doesn't change what this run shows.
`bind_results` pins; `run_rows` reads the run back in the shape export wants.
"""

from __future__ import annotations

from .db import get_conn


def has_list(run_id: int) -> bool:
    """True if the run has any site: it can be resumed, and exported."""
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM run_sites WHERE run_id = ?", (run_id,)).fetchone() is not None


def has_work(run_id: int) -> bool:
    """True if a site of the run still needs the browser or the model: its
    `authors` row is waiting to be crawled, or crawled and waiting for analysis,
    or is one the rescan would fetch a contact page for."""
    from .crawl import RESCAN_CANDIDATE
    with get_conn() as conn:
        return conn.execute(
            f"""SELECT 1 FROM authors
               WHERE url IN (SELECT url FROM run_sites WHERE run_id = ?)
                 AND (crawl_status = 'pending'
                      OR (crawl_status = 'crawled' AND analyze_status = 'pending')
                      OR ({RESCAN_CANDIDATE}))
               LIMIT 1""",
            (run_id,),
        ).fetchone() is not None


def bind_results(run_id: int) -> int:
    """Pin the run's sites to results; returns how many pins were set or moved.

    - A site with no pin takes its latest snapshot, if it has one.
    - A site with `refresh_requested_at` takes a newer snapshot analysed at or
      after the request, if there is one, and clears the request and its error.
      Otherwise it keeps its pin (and the request).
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
                if latest is None:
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
                    continue
                conn.execute(
                    """UPDATE run_sites SET result_id = ?, refresh_requested_at = NULL, refresh_error = NULL
                       WHERE run_id = ? AND url = ?""",
                    (newer, run_id, site["url"]),
                )
                changed += 1
    return changed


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
        if r["q_present"] is not None:
            row["source_award"], row["source_url"] = r["q_award"], r["q_url"]
        elif r["batch_id"] == r["run_batch"]:
            row["source_award"], row["source_url"] = r["source_award"], r["source_url"]
        else:
            row["source_award"], row["source_url"] = None, None
        result.append(row)
    return result
