"""Pinned results, run rows, export(run_id), and the window's use of a run's stored list."""

import asyncio
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import analyze, crawl, db, export, ingest, runner, runstate, suppress, window_api
from tests.unit.test_window_api import Base, KEY

BETA = "https://beta.example.org"
ALPHA = "https://alpha.example.com"


def analysed(url, *emails, markdown="page"):
    """Give a site a successful analysis, through the same function the stage uses."""
    with db.get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO authors (url, crawl_status, markdown) VALUES (?, 'crawled', ?)",
                     (url, markdown))
    analyze._mark_done(url, list(emails), [], [], [], "ok", "")


class PinningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        p = patch.object(db, "DB_PATH", self.tmp / "x.db")
        p.start()
        self.addCleanup(p.stop)
        db.init_db()

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def make_run(self, *urls):
        run_id = db.create_run("l.csv")
        with db.get_conn() as conn:
            for i, url in enumerate(urls):
                conn.execute("INSERT OR IGNORE INTO authors (url) VALUES (?)", (url,))
                conn.execute("INSERT INTO run_sites (run_id, url, position) VALUES (?, ?, ?)", (run_id, url, i))
        return run_id

    def pin(self, run_id, url="https://beta.example.org"):
        return self.q("SELECT result_id FROM run_sites WHERE run_id = ? AND url = ?", run_id, url)[0]["result_id"]

    def test_a_pinned_result_does_not_change_when_the_site_is_analysed_again(self):
        analysed(BETA, "first@beta.example.org")
        a = self.make_run(BETA)
        self.assertEqual(runstate.bind_results(a), 1)
        first = self.pin(a)
        analysed(BETA, "second@beta.example.org")   # another run re-analysed it
        self.assertEqual(runstate.bind_results(a), 0)
        self.assertEqual(self.pin(a), first)
        self.assertEqual(runstate.run_rows(a)[0]["author_emails"], "first@beta.example.org")
        b = self.make_run(BETA)
        runstate.bind_results(b)
        self.assertGreater(self.pin(b), first)
        self.assertEqual(runstate.run_rows(b)[0]["author_emails"], "second@beta.example.org")

    def test_an_unanalysed_site_stays_unpinned_and_shows_its_live_row(self):
        run_id = self.make_run(ALPHA)
        self.assertEqual(runstate.bind_results(run_id), 0)
        row = runstate.run_rows(run_id)[0]
        self.assertEqual((row["crawl_status"], row["analyze_status"], row["author_emails"]),
                         ("pending", "pending", None))

    def test_refresh_takes_a_newer_result_only_when_it_is_new_enough(self):
        analysed(BETA, "old@beta.example.org")
        run_id = self.make_run(BETA)
        runstate.bind_results(run_id)
        old = self.pin(run_id)
        with db.get_conn() as conn:
            conn.execute("UPDATE site_results SET analyzed_at = '2026-01-01 00:00:00'")
            conn.execute("UPDATE run_sites SET refresh_requested_at = '2026-01-02 12:00:00', "
                         "refresh_error = 'could not reach it'")
        analysed(BETA, "new@beta.example.org")
        with db.get_conn() as conn:  # too old: analysed before the request
            conn.execute("UPDATE site_results SET analyzed_at = '2026-01-02 11:59:59' WHERE id > ?", (old,))
        self.assertEqual(runstate.bind_results(run_id), 0)
        self.assertEqual(self.pin(run_id), old)
        site = self.q("SELECT * FROM run_sites")[0]
        self.assertEqual((site["refresh_requested_at"], site["refresh_error"]),
                         ("2026-01-02 12:00:00", "could not reach it"))   # still waiting
        with db.get_conn() as conn:  # at the moment of the request: enough
            conn.execute("UPDATE site_results SET analyzed_at = '2026-01-02 12:00:00' WHERE id > ?", (old,))
        self.assertEqual(runstate.bind_results(run_id), 1)
        self.assertGreater(self.pin(run_id), old)
        site = self.q("SELECT * FROM run_sites")[0]
        self.assertEqual((site["refresh_requested_at"], site["refresh_error"]), (None, None))
        self.assertEqual(runstate.run_rows(run_id)[0]["author_emails"], "new@beta.example.org")

    def test_a_legacy_snapshot_is_never_new_enough_for_a_refresh(self):
        analysed(BETA, "old@beta.example.org")
        run_id = self.make_run(BETA)
        runstate.bind_results(run_id)
        with db.get_conn() as conn:
            conn.execute("UPDATE run_sites SET refresh_requested_at = '2026-01-02 12:00:00'")
            conn.execute("UPDATE authors SET author_emails = 'later@beta.example.org' WHERE url = ?", (BETA,))
        db.init_db()   # the reconcile adds a legacy snapshot: no analysis date
        self.assertEqual(runstate.bind_results(run_id), 0)

    def test_rows_come_in_list_order_with_the_runs_sources(self):
        analysed(BETA, "b@beta.example.org")
        analysed(ALPHA, "a@alpha.example.com")
        run_id = self.make_run(BETA, ALPHA)
        with db.get_conn() as conn:
            conn.execute("UPDATE authors SET source_award = 'live.example.net', source_url = 'https://live.example.net/x'")
            conn.execute("INSERT INTO run_sources (run_id, url, source_url, source_award, position) "
                         "VALUES (?, ?, 'https://prize.example.org/w', 'prize.example.org', 0)", (run_id, BETA))
        runstate.bind_results(run_id)
        rows = runstate.run_rows(run_id)
        self.assertEqual([r["url"] for r in rows], [BETA, ALPHA])
        self.assertEqual((rows[0]["source_award"], rows[0]["source_url"]),
                         ("prize.example.org", "https://prize.example.org/w"))
        # no source rows for Alpha, and its batch is the run's batch (both NULL/0 here): the live row
        self.assertEqual(rows[1]["source_award"], "live.example.net")

    def test_export_of_a_run_shows_its_own_pinned_result(self):
        analysed(BETA, "first@beta.example.org")
        a = self.make_run(BETA)
        runstate.bind_results(a)
        analysed(BETA, "second@beta.example.org")
        out = self.tmp / "run-a.csv"
        with patch.object(suppress, "DO_NOT_EMAIL", self.tmp / "none.csv"):
            self.assertEqual(export.export(run_id=a, out_path=out, record=lambda *args: None), 0)
        with out.open(newline="") as f:
            (row,) = list(csv.DictReader(f))
        self.assertEqual((row["status"], row["author_emails"]), ("ok", "first@beta.example.org"))

    def test_has_list_and_has_work(self):
        self.assertFalse(runstate.has_list(1))
        run_id = self.make_run(ALPHA)
        self.assertTrue(runstate.has_list(run_id))
        self.assertTrue(runstate.has_work(run_id))      # waiting to be crawled
        with db.get_conn() as conn:
            conn.execute("UPDATE authors SET crawl_status = 'crawled'")
        self.assertTrue(runstate.has_work(run_id))      # waiting to be analysed
        with db.get_conn() as conn:
            conn.execute("UPDATE authors SET analyze_status = 'done'")
        self.assertFalse(runstate.has_work(run_id))

    def test_a_site_the_rescan_would_fetch_is_work(self):
        run_id = self.make_run(ALPHA)
        with db.get_conn() as conn:
            conn.execute("""UPDATE authors SET crawl_status = 'crawled', analyze_status = 'done',
                            author_emails = '', rep_emails = '', check_emails = '', rescanned = 0,
                            page_status = 'contact_page_missing',
                            contact_page_url = 'https://alpha.example.com/contact'""")
        self.assertTrue(runstate.has_work(run_id))
        with db.get_conn() as conn:
            conn.execute("UPDATE authors SET rescanned = 1")
        self.assertFalse(runstate.has_work(run_id))
        with db.get_conn() as conn:   # an address was found: nothing to rescan
            conn.execute("UPDATE authors SET rescanned = 0, author_emails = 'a@alpha.example.com'")
        self.assertFalse(runstate.has_work(run_id))


class WindowTest(Base):
    def setUp(self):
        super().setUp()
        self.problem = None
        for p in (patch.object(analyze, "check_llm", self._check_llm),
                  patch.object(crawl, "check_browser", self._none),
                  patch.object(crawl, "crawl", self._crawl),
                  patch.object(analyze, "analyze", self._analyze),
                  patch.object(crawl, "rescan", self._rescan)):
            p.start()
            self.addCleanup(p.stop)
        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY
        self.list = self.tmp / "list.csv"
        self.list.write_text("url\nhttps://alpha.example.com\nhttps://beta.example.org\n")

    async def _check_llm(self):
        return self.problem

    async def _none(self):
        return None

    async def _crawl(self, concurrency=None, on_progress=None, batch_id=None, run_id=None):
        where, params = db.scope(run_id, batch_id)
        with db.get_conn() as c:
            for r in c.execute("SELECT url FROM authors WHERE crawl_status = 'pending'" + where, params).fetchall():
                crawl._mark_crawled(r["url"], "page " * 30, None)
        return 0

    async def _analyze(self, concurrency=None, on_progress=None, batch_id=None, usage=None, run_id=None):
        where, params = db.scope(run_id, batch_id)
        with db.get_conn() as c:
            urls = [r["url"] for r in c.execute(
                "SELECT url FROM authors WHERE crawl_status = 'crawled' AND analyze_status = 'pending'" + where, params)]
        for url in urls:
            analyze._mark_done(url, [f"jo@{url.split('//')[1]}"], [], [], [], "ok", "")
        return 0

    async def _rescan(self, concurrency=None, on_progress=None, batch_id=None, run_id=None):
        return 0

    def test_a_bad_key_at_preflight_leaves_a_run_with_its_list_that_resume_finishes(self):
        self.problem = "Test call to m failed: Error code: 401 - {'type': 'authentication_error'}"
        api = self.api()
        run_id = api.start(str(self.list))["run_id"]
        api._run.join(10)
        run = db.get_run(run_id)
        self.assertEqual(run["state"], "failed")
        self.assertIsNotNone(run["batch_id"])
        self.assertEqual(len(runstate.run_rows(run_id)), 2)
        with self.assertLogs("author_crawler", "ERROR"):
            listed = api.list_runs()["runs"][0]
        self.assertTrue(listed["can_resume"])
        self.assertIn("history_note", listed)

        self.problem = None
        self.assertEqual(api.resume(run_id), {"run_id": run_id})
        api._run.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "finished")
        self.assertEqual(api.results(run_id)["counts"], {"ok": 2})
        self.assertFalse(api.list_runs()["runs"][0]["can_resume"])

    def test_no_work_means_no_preflight(self):
        api = self.api()
        first = api.start(str(self.list))["run_id"]
        api._run.join(10)
        self.problem = "No internet."     # everything is stored and analysed now
        second = api.start(str(self.list))["run_id"]
        api._run.join(10)
        self.assertEqual(db.get_run(second)["state"], "finished")
        self.assertNotEqual(first, second)

    def test_a_list_that_cannot_be_used_is_refused_with_the_parsers_words_and_creates_no_run(self):
        api = self.api()
        bad = self.tmp / "bad.csv"
        bad.write_text("name,a,b\nBob,https://x.example.com,https://y.example.com\n")
        reply = api.start(str(bad))
        self.assertIn("more than one column", reply["error"])
        nothing = self.tmp / "nothing.csv"
        nothing.write_text("hello\nworld\n")
        self.assertIn("no usable URL", api.start(str(nothing))["error"])
        old = self.tmp / "old.xls"
        old.write_text("x")
        self.assertIn("error", api.start(str(old)))
        self.assertEqual(api.list_runs(), {"runs": []})
        self.assertEqual(db.list_runs(), [])

    def test_listed_addresses_export_left_out_come_back_from_the_runs_pinned_result(self):
        api = self.api()
        run_id = api.start(str(self.list))["run_id"]
        api._run.join(10)
        with db.get_conn() as conn:   # another run re-analysed Alpha with a different address
            conn.execute("UPDATE authors SET author_emails = 'later@alpha.example.com' WHERE url LIKE '%alpha%'")
        # the pinned result had jo@alpha.example.com; it is listed after the run, so the CSV (written
        # before) still shows it, and a listed address export left out would come from the pin
        suppress.DO_NOT_EMAIL.write_text("jo@alpha.example.com\nlater@alpha.example.com\n")
        rows = api.results(run_id)["rows"]
        alpha = [r for r in rows if "alpha" in r["url"]][0]
        self.assertEqual(alpha["do_not_email"], {"author_emails": ["jo@alpha.example.com"]})
        self.assertNotIn("later@alpha.example.com", json.dumps(rows))
