"""Build a run whose results are already pinned, without crawling or analysing."""

import json

from author_crawler import db


def make_run(sites, *, name=None, batch=5, state="finished", file_name="list.csv"):
    """sites: dicts with url and optional author, rep, check (lists of addresses), links (list),
    pages ({address: page}), legacy (no email_sources), sources ([(source_url, award)]),
    page_status. Returns the run's id."""
    run_id = db.create_run(file_name)
    db.update_run(run_id, batch_id=batch, state=state, name=name)
    with db.get_conn() as conn:
        for position, site in enumerate(sites):
            url = site["url"]
            author, rep, check = ("; ".join(site.get(k, [])) for k in ("author", "rep", "check"))
            conn.execute("INSERT OR IGNORE INTO authors (url, crawl_status, analyze_status, batch_id) "
                         "VALUES (?, 'crawled', 'done', ?)", (url, batch))
            result = conn.execute(
                """INSERT INTO site_results (url, legacy, author_emails, rep_emails, check_emails,
                       contact_links, page_status, email_sources, crawled_at, analyzed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-03-04 05:06:07', '2026-03-04 05:07:07')""",
                (url, 1 if site.get("legacy") else 0, author, rep, check, "; ".join(site.get("links", [])),
                 site.get("page_status", "ok"),
                 None if site.get("legacy") else json.dumps(site.get("pages", {})))).lastrowid
            conn.execute("INSERT INTO run_sites (run_id, url, position, result_id) VALUES (?, ?, ?, ?)",
                         (run_id, url, position, result))
            for i, (source_url, award) in enumerate(site.get("sources", [])):
                conn.execute("INSERT INTO run_sources (run_id, url, source_url, source_award, position) "
                             "VALUES (?, ?, ?, ?, ?)", (run_id, url, source_url, award, i))
    return run_id
