"""Resume, Retry failed websites and Refresh: what each site's status is, what a pass
queues, and what the runner does with it. Offline; made-up addresses."""

import asyncio
import csv
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import analyze, crawl, db, ingest, runner, runstate

ALPHA, BETA, GAMMA = "https://alpha.example.com", "https://beta.example.org", "https://gamma.example.com"


async def _ok():
    return None


class FakeStages:
    """The stages as fakes that pick rows the way the real ones do, and whose
    outcome for a site is set in a dict. Call install_stages() from setUp."""

    def install_stages(self):
        for p in (patch.object(analyze, "check_llm", lambda: _ok()),
                  patch.object(crawl, "check_browser", lambda: _ok()),
                  patch.object(crawl, "crawl", self.fake_crawl),
                  patch.object(analyze, "analyze", self.fake_analyze),
                  patch.object(crawl, "rescan", self.fake_rescan)):
            p.start()
            self.addCleanup(p.stop)
        self.crawled: list[str] = []
        self.analysed: list[str] = []
        self.crawl_fails: dict[str, str] = {}       # url -> reason
        self.notes: dict[str, str] = {}             # url -> crawl note of a good crawl
        self.analyze_fails: dict[str, str] = {}
        self.skips: dict[str, str] = {}
        self.emails: dict[str, list[str]] = {}      # url -> author addresses
        self.hang_after: str | None = None
        self.version = 0

    async def fake_crawl(self, concurrency=None, on_progress=None, batch_id=None, run_id=None):
        where, params = db.scope(run_id, batch_id)
        with db.get_conn() as c:
            urls = [r["url"] for r in c.execute(
                "SELECT url FROM authors WHERE crawl_status = 'pending'" + where + " ORDER BY rowid", params)]
        good = 0
        for url in urls:
            self.crawled.append(url)
            if url in self.crawl_fails:
                crawl._mark_crawl_failed(url, self.crawl_fails[url])
            else:
                crawl._mark_crawled(url, f"page of {url} " * 10, self.notes.get(url))
                good += 1
            if url == self.hang_after:
                await asyncio.sleep(60)
        return 1 if urls and not good else 0

    async def fake_analyze(self, concurrency=None, on_progress=None, batch_id=None, usage=None, run_id=None):
        where, params = db.scope(run_id, batch_id)
        with db.get_conn() as c:
            urls = [r["url"] for r in c.execute(
                "SELECT url FROM authors WHERE crawl_status = 'crawled' AND analyze_status = 'pending'"
                + where, params)]
        for url in urls:
            self.analysed.append(url)
            if usage is not None:
                usage.input_tokens += 100
                usage.output_tokens += 10
            if url in self.analyze_fails:
                analyze._mark_failed(url, self.analyze_fails[url])
            elif url in self.skips:
                analyze._mark_skipped(url, self.skips[url])
            else:
                self.version += 1
                name = url.split("//")[1].split(".")[0]
                found = self.emails.get(url, [f"{name}{self.version}@example.test"])
                analyze._mark_done(url, found, [], [], [], "ok", "", [url])
        return 0

    async def fake_rescan(self, concurrency=None, on_progress=None, batch_id=None, run_id=None):
        return 0

class Passes(FakeStages, unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for p in (patch.object(db, "DB_PATH", self.tmp / "x.db"),
                  patch.object(runner, "OUTPUTS_DIR", self.tmp / "out")):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        self.install_stages()

    # ── helpers ──

    def start(self, *urls, hang_after=None):
        path = self.tmp / "l.csv"
        path.write_text("url\n" + "".join(f"{u}\n" for u in urls))
        self.hang_after = hang_after
        r = runner.Run()
        run_id = r.start(path)
        if hang_after:
            for _ in range(500):
                if self.crawled and self.crawled[-1] == hang_after:
                    break
                time.sleep(0.01)
            r.stop()
        r.join(10)
        self.hang_after = None
        return r, run_id

    def cont(self, run_id, action, urls=None):
        r = runner.Run()
        r.continue_run(run_id, action, urls)
        r.join(10)
        return r

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def csv_of(self, run_id):
        with open(db.get_run(run_id)["csv_path"], newline="") as f:
            return {row["url"]: row for row in csv.DictReader(f)}

    def pin(self, run_id, url):
        return self.q("SELECT result_id FROM run_sites WHERE run_id = ? AND url = ?", run_id, url)[0]["result_id"]

    # ── site status and counts ──

    def test_every_status_and_the_retryable_count(self):
        urls = [f"https://{n}.example.com" for n in
                ("done", "noted", "refreshing", "refreshfailed", "pending", "analysing", "crawlfailed",
                 "analysisfailed", "skipped", "oldmodel")]
        self.start(*urls)
        run_id = 1
        with db.get_conn() as c:
            c.execute("UPDATE run_sites SET refresh_requested_at = datetime('now') WHERE url LIKE '%//refreshing.%'")
            c.execute("UPDATE run_sites SET refresh_error = '2026-01-01: down' WHERE url LIKE '%//refreshfailed.%'")
            c.execute("UPDATE run_sites SET result_id = NULL WHERE url LIKE '%//pending.%' "
                      "OR url LIKE '%//analysing.%' OR url LIKE '%//crawlfailed.%' "
                      "OR url LIKE '%//analysisfailed.%' OR url LIKE '%//skipped.%' OR url LIKE '%//oldmodel.%'")
            c.execute("UPDATE authors SET crawl_status = 'pending' WHERE url LIKE '%//pending.%'")
            c.execute("UPDATE authors SET analyze_status = 'pending' WHERE url LIKE '%//analysing.%'")
            c.execute("UPDATE authors SET crawl_status = 'failed' WHERE url LIKE '%//crawlfailed.%'")
            c.execute("UPDATE authors SET analyze_status = 'failed' WHERE url LIKE '%//analysisfailed.%'")
            c.execute("UPDATE authors SET analyze_status = 'skipped' WHERE url LIKE '%//skipped.%'")
            c.execute("UPDATE authors SET analyze_status = 'done', author_emails = NULL WHERE url LIKE '%//oldmodel.%'")
        # one site with a sub-page problem and no address: a snapshot of its own
        with db.get_conn() as c:
            c.execute("INSERT INTO site_results (url, author_emails, rep_emails, crawl_note, analyzed_at) "
                      "VALUES ('https://noted.example.com', '', '', 'blocked: x', datetime('now'))")
            c.execute("UPDATE run_sites SET result_id = (SELECT MAX(id) FROM site_results) "
                      "WHERE url = 'https://noted.example.com'")
        status = runstate.site_status(run_id)
        self.assertEqual(status, {
            "https://done.example.com": "done", "https://noted.example.com": "done",
            "https://refreshing.example.com": "refreshing", "https://refreshfailed.example.com": "refresh_failed",
            "https://pending.example.com": "pending", "https://analysing.example.com": "pending",
            "https://crawlfailed.example.com": "failed", "https://analysisfailed.example.com": "failed",
            "https://skipped.example.com": "failed", "https://oldmodel.example.com": "failed"})
        self.assertEqual(runstate.counts(run_id), {
            "total": 10, "done": 2, "pending": 2, "failed": 4, "refreshing": 1, "refresh_failed": 1,
            # four failed + the refresh failure + the done site with a sub-page problem and no address
            "retryable": 6})

    # ── Retry ──

    def test_an_all_failed_crawl_can_be_retried_and_visits_exactly_those_urls(self):
        self.crawl_fails = {ALPHA: "timed out", BETA: "timed out"}
        _, run_id = self.start(ALPHA, BETA)
        self.assertEqual(db.get_run(run_id)["state"], "failed")
        self.assertEqual(runstate.counts(run_id)["pending"], 0)
        self.assertEqual(runstate.counts(run_id)["retryable"], 2)
        self.crawled.clear()
        self.crawl_fails = {}
        self.cont(run_id, "retry")
        self.assertEqual(sorted(self.crawled), [ALPHA, BETA])
        self.assertEqual(db.get_run(run_id)["state"], "finished")
        rows = self.csv_of(run_id)
        self.assertTrue(all(r["author_emails"] for r in rows.values()))
        self.assertEqual(runstate.counts(run_id)["done"], 2)

    def test_retry_can_be_limited_to_some_sites(self):
        self.crawl_fails = {ALPHA: "timed out", BETA: "timed out"}
        _, run_id = self.start(ALPHA, BETA)
        self.crawled.clear()
        self.crawl_fails = {}
        self.cont(run_id, "retry", [BETA])
        self.assertEqual(self.crawled, [BETA])
        self.assertEqual(runstate.site_status(run_id), {ALPHA: "failed", BETA: "done"})

    def test_an_analysis_failure_is_analysed_again_not_crawled(self):
        self.analyze_fails = {ALPHA: "the model said no"}
        _, run_id = self.start(ALPHA, BETA)
        self.assertEqual(runstate.site_status(run_id)[ALPHA], "failed")
        self.crawled.clear()
        self.analysed.clear()
        self.analyze_fails = {}
        self.cont(run_id, "retry")
        self.assertEqual(self.crawled, [])
        self.assertEqual(self.analysed, [ALPHA])
        self.assertEqual(runstate.site_status(run_id)[ALPHA], "done")

    def test_a_skipped_site_is_crawled_again_not_analysed_again(self):
        self.skips = {ALPHA: "too little text"}
        _, run_id = self.start(ALPHA, BETA)
        self.assertEqual(runstate.site_status(run_id)[ALPHA], "failed")
        self.crawled.clear()
        self.analysed.clear()
        self.skips = {}
        self.cont(run_id, "retry")
        self.assertEqual(self.crawled, [ALPHA])          # fetched again ...
        self.assertEqual(self.analysed, [ALPHA])         # ... and analysed once, from the new pages
        self.assertEqual(runstate.site_status(run_id)[ALPHA], "done")

    def test_a_skipped_site_is_queued_for_the_browser_only(self):
        self.skips = {ALPHA: "too little text"}
        _, run_id = self.start(ALPHA)
        queued = runstate.prepare(run_id, "retry")
        self.assertEqual((queued["crawl"], queued["analyze"]), (1, 0))
        row = self.q("SELECT crawl_status, analyze_status, analyze_error FROM authors")[0]
        self.assertEqual(row["crawl_status"], "pending")
        self.assertEqual(row["analyze_error"], "too little text")      # old text stays until replaced

    def test_adoption_pins_the_other_runs_result_and_crawls_nothing(self):
        self.crawl_fails = {BETA: "timed out"}
        _, run_a = self.start(BETA)
        self.assertEqual(runstate.site_status(run_a), {BETA: "failed"})
        self.crawl_fails = {}
        self.q("UPDATE authors SET crawl_status = 'pending'")   # as the CLI's retry does, for another list
        _, run_b = self.start(BETA)                       # B picks up the pending row and succeeds
        self.assertEqual(db.get_run(run_b)["state"], "finished")
        self.crawled.clear()
        self.analysed.clear()
        self.cont(run_a, "retry")
        self.assertEqual((self.crawled, self.analysed), ([], []))
        self.assertEqual(self.pin(run_a, BETA), self.pin(run_b, BETA))
        self.assertEqual(db.get_run(run_a)["state"], "finished")

    def test_a_done_site_with_a_sub_page_problem_moves_to_a_better_snapshot_or_crawls_again(self):
        self.notes = {ALPHA: "blocked: https://alpha.example.com/contact"}
        self.emails = {ALPHA: []}
        _, run_id = self.start(ALPHA)
        self.assertEqual(runstate.counts(run_id)["retryable"], 1)
        old = self.pin(run_id, ALPHA)
        # nothing better exists: crawl again, with a refresh request
        queued = runstate.prepare(run_id, "retry")
        self.assertEqual((queued["refresh"], queued["moved"]), (1, 0))
        site = self.q("SELECT * FROM run_sites")[0]
        self.assertIsNotNone(site["refresh_requested_at"])
        self.assertEqual(self.q("SELECT crawl_status FROM authors")[0]["crawl_status"], "pending")
        self.assertEqual(self.pin(run_id, ALPHA), old)
        # now a newer snapshot with an address exists (another run found it): the pin moves, nothing is crawled
        self.q("UPDATE authors SET crawl_status = 'crawled'")
        self.emails = {ALPHA: ["alpha@example.test"]}
        self.notes = {}
        analyze._mark_done(ALPHA, ["alpha@example.test"], [], [], [], "ok", "")
        queued = runstate.prepare(run_id, "retry")
        self.assertEqual(queued["moved"], 0)    # bind already took it, as the refresh request was older
        self.assertGreater(self.pin(run_id, ALPHA), old)

    def test_retry_moves_the_pin_without_crawling_when_a_better_snapshot_is_waiting(self):
        self.notes = {ALPHA: "blocked: https://alpha.example.com/contact"}
        self.emails = {ALPHA: []}
        _, run_id = self.start(ALPHA)
        old = self.pin(run_id, ALPHA)
        analyze._mark_done(ALPHA, ["alpha@example.test"], [], [], [], "ok", "")   # another run, no note
        with db.get_conn() as c:
            c.execute("UPDATE authors SET crawl_error = NULL")
        queued = runstate.prepare(run_id, "retry")
        self.assertEqual((queued["moved"], queued["refresh"]), (1, 0))
        self.assertGreater(self.pin(run_id, ALPHA), old)
        self.assertEqual(self.q("SELECT crawl_status FROM authors")[0]["crawl_status"], "crawled")
        self.assertIsNone(self.q("SELECT refresh_requested_at FROM run_sites")[0]["refresh_requested_at"])

    # ── Refresh ──

    def test_a_successful_refresh_moves_the_pin_and_leaves_another_run_on_the_old_one(self):
        _, run_a = self.start(ALPHA)
        _, run_b = self.start(ALPHA)
        old = self.pin(run_a, ALPHA)
        self.assertEqual(self.pin(run_b, ALPHA), old)
        self.crawled.clear()
        self.cont(run_a, "refresh")
        self.assertEqual(self.crawled, [ALPHA])
        self.assertGreater(self.pin(run_a, ALPHA), old)
        self.assertEqual(self.pin(run_b, ALPHA), old)
        site = self.q("SELECT * FROM run_sites WHERE run_id = ?", run_a)[0]
        self.assertEqual((site["refresh_requested_at"], site["refresh_error"]), (None, None))
        self.assertEqual(runstate.site_status(run_a)[ALPHA], "done")

    def test_a_failed_refresh_keeps_the_old_pin_with_the_warning(self):
        self.emails = {ALPHA: ["old@example.test"]}
        _, run_id = self.start(ALPHA)
        old = self.pin(run_id, ALPHA)
        self.crawl_fails = {ALPHA: "timed out for old@example.test"}
        self.cont(run_id, "refresh")
        self.assertEqual(self.pin(run_id, ALPHA), old)
        site = self.q("SELECT * FROM run_sites")[0]
        self.assertIsNone(site["refresh_requested_at"])
        self.assertRegex(site["refresh_error"], r"^\d{4}-\d\d-\d\d: timed out for ")
        self.assertNotIn("old@example.test", site["refresh_error"])
        self.assertEqual(runstate.site_status(run_id)[ALPHA], "refresh_failed")
        row = runstate.run_rows(run_id)[0]
        self.assertEqual(row["author_emails"], "old@example.test")     # the earlier result survives
        today = site["refresh_error"][:10]
        self.assertIn(f"Refresh on {today} failed (timed out for ", row["crawl_error"])
        self.assertRegex(row["crawl_error"], r"showing the result from \d{4}-\d\d-\d\d$")
        self.assertNotIn("@", row["crawl_error"])
        self.assertEqual(self.csv_of(run_id)[ALPHA]["author_emails"], "old@example.test")

    def test_a_refresh_that_fails_without_a_reason_says_no_newer_result(self):
        _, run_id = self.start(ALPHA)
        self.crawl_fails = {ALPHA: ""}
        self.cont(run_id, "refresh")
        self.assertTrue(self.q("SELECT refresh_error FROM run_sites")[0]["refresh_error"].endswith(": no newer result"))

    def test_a_refresh_failure_on_a_legacy_snapshot_says_an_earlier_check(self):
        _, run_id = self.start(ALPHA)
        with db.get_conn() as c:
            c.execute("UPDATE site_results SET legacy = 1, crawled_at = NULL, analyzed_at = NULL")
            c.execute("UPDATE run_sites SET refresh_error = '2026-02-03: it was down'")
        self.assertIn("Refresh on 2026-02-03 failed (it was down); showing the result from an earlier check",
                      runstate.run_rows(run_id)[0]["crawl_error"])

    def test_a_site_still_pending_keeps_its_refresh_request(self):
        _, run_id = self.start(ALPHA)
        runstate.prepare(run_id, "refresh")
        runstate.bind_results(run_id)       # crawl still pending: the attempt is not over
        site = self.q("SELECT * FROM run_sites")[0]
        self.assertIsNotNone(site["refresh_requested_at"])
        self.assertIsNone(site["refresh_error"])

    def test_refresh_of_an_unpinned_site_is_a_retry(self):
        self.crawl_fails = {ALPHA: "timed out"}
        _, run_id = self.start(ALPHA, BETA)
        queued = runstate.prepare(run_id, "refresh")
        self.assertEqual((queued["refresh"], queued["crawl"]), (1, 1))

    # ── Resume, costs, refusals ──

    def test_stop_during_a_retry_then_resume_finishes_it(self):
        self.crawl_fails = {ALPHA: "x", BETA: "x", GAMMA: "x"}
        _, run_id = self.start(ALPHA, BETA, GAMMA)
        self.crawl_fails = {}
        self.crawled.clear()
        self.hang_after = ALPHA
        r = runner.Run()
        r.continue_run(run_id, "retry")
        for _ in range(500):
            if self.crawled and self.crawled[-1] == ALPHA:
                break
            time.sleep(0.01)
        r.stop()
        r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "stopped")
        self.hang_after = None
        self.crawled.clear()
        r.resume(run_id)
        r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "finished")
        self.assertEqual(sorted(self.crawled), [BETA, GAMMA])      # Alpha was finished before the stop
        self.assertEqual(runstate.counts(run_id)["done"], 3)

    def test_a_stop_during_a_refresh_keeps_the_request_for_resume(self):
        _, run_id = self.start(ALPHA, BETA)
        self.hang_after = ALPHA
        self.crawled.clear()
        r = runner.Run()
        r.continue_run(run_id, "refresh")
        for _ in range(500):
            if self.crawled and self.crawled[-1] == ALPHA:
                break
            time.sleep(0.01)
        r.stop()
        r.join(10)
        self.hang_after = None
        self.assertEqual(db.get_run(run_id)["state"], "stopped")
        self.assertEqual(runstate.site_status(run_id)[BETA], "refreshing")
        self.crawled.clear()
        r.resume(run_id)
        r.join(10)
        self.assertEqual(self.crawled, [BETA])
        self.assertEqual(runstate.counts(run_id)["refreshing"], 0)

    def test_costs_continue_from_the_runs_totals(self):
        self.crawl_fails = {ALPHA: "x"}
        _, run_id = self.start(ALPHA, BETA)
        before = db.get_run(run_id)
        self.assertEqual((before["input_tokens"], before["output_tokens"]), (100, 10))
        self.crawl_fails = {}
        self.cont(run_id, "retry")
        after = db.get_run(run_id)
        self.assertEqual((after["input_tokens"], after["output_tokens"]), (200, 20))
        self.assertGreater(after["cost"], before["cost"])
        self.assertIsNone(after["error"])

    def test_the_csv_is_written_again_after_a_pass(self):
        self.crawl_fails = {ALPHA: "x"}
        _, run_id = self.start(ALPHA, BETA)
        path = Path(db.get_run(run_id)["csv_path"])
        self.assertEqual(self.csv_of(run_id)[ALPHA]["author_emails"], "")
        self.crawl_fails = {}
        self.cont(run_id, "retry")
        self.assertTrue(self.csv_of(run_id)[ALPHA]["author_emails"])
        self.assertTrue(path.with_name(f"{path.stem}-hypermail.csv").is_file())

    def test_refusals(self):
        _, run_id = self.start(ALPHA, BETA)          # finished, all done
        r = runner.Run()
        with self.assertRaisesRegex(ValueError, "no website"):
            r.continue_run(run_id, "retry")
        with self.assertRaisesRegex(ValueError, "only a stopped or failed"):
            r.resume(run_id)
        with self.assertRaisesRegex(ValueError, "no website"):
            r.continue_run(run_id, "refresh", ["https://nothere.example.com"])
        with self.assertRaises(ValueError):
            r.continue_run(999, "retry")
        # failed with nothing pending and a CSV: nothing to resume
        db.update_run(run_id, state="failed")
        with self.assertRaisesRegex(ValueError, "nothing to resume"):
            r.resume(run_id)
        # a run with no list
        empty = db.create_run("e.csv")
        db.update_run(empty, state="stopped")
        with self.assertRaisesRegex(ValueError, "before its list was read"):
            r.continue_run(empty, "refresh")
        # a run that is going
        running = db.create_run("g.csv")
        with self.assertRaisesRegex(ValueError, "still going"):
            r.continue_run(running, "retry")
        self.assertEqual(db.get_run(running)["state"], "running")

    def test_a_busy_runner_refuses_any_action(self):
        _, run_id = self.start(ALPHA)
        self.hang_after = ALPHA
        r = runner.Run()
        r.continue_run(run_id, "refresh")
        for _ in range(500):
            if r.snapshot()["stage"] == "crawl" and self.crawled.count(ALPHA) > 1:
                break
            time.sleep(0.01)
        with self.assertRaises(RuntimeError):
            r.continue_run(run_id, "refresh")
        r.stop()
        r.join(10)
