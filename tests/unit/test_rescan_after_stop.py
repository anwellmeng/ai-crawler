"""A site whose rescan hasn't been tried stays unpinned across a stop, so Resume
still runs it (spec §3b). Offline; made-up addresses."""

import asyncio
import csv
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import analyze, crawl, db, runner, runstate
from tests.unit.test_run_passes import ALPHA, BETA, FakeStages

REAL_RESCAN = crawl.rescan


class RescanStages(FakeStages):
    """FakeStages whose analysis leaves `self.candidates` as rescan candidates the
    first time, and whose rescan fetches (marks) them and makes them pending again."""

    def install_stages(self):
        super().install_stages()
        self.candidates: set[str] = set()
        self.rescanned: list[str] = []
        self.rescan_calls = 0
        self.hang_rescan = False
        self.real_rescan = False

    async def fake_analyze(self, concurrency=None, on_progress=None, batch_id=None, usage=None, run_id=None):
        where, params = db.scope(run_id, batch_id)
        with db.get_conn() as c:
            rows = c.execute("SELECT url, rescanned FROM authors WHERE crawl_status = 'crawled' "
                             "AND analyze_status = 'pending'" + where, params).fetchall()
        for row in rows:
            url = row["url"]
            self.analysed.append(url)
            if url in self.candidates and not row["rescanned"]:
                analyze._mark_done(url, [], [], [], [], "contact_page_missing", f"{url}/contact", [])
            else:
                name = url.split("//")[1].split(".")[0]
                found = ["rescanned-" + name + "@example.test"] if row["rescanned"] else [f"{name}@example.test"]
                analyze._mark_done(url, found, [], [], [], "ok", "", [url])
        return 0

    async def fake_rescan(self, concurrency=None, on_progress=None, batch_id=None, run_id=None):
        self.rescan_calls += 1
        if self.real_rescan:
            return await REAL_RESCAN(concurrency=concurrency, on_progress=on_progress, batch_id=batch_id,
                                     run_id=run_id)
        where, params = db.scope(run_id, batch_id)
        with db.get_conn() as c:
            urls = [r["url"] for r in c.execute(
                f"SELECT url FROM authors WHERE {crawl.RESCAN_CANDIDATE}" + where, params)]
        if self.hang_rescan:
            self.hang_rescan = False
            await asyncio.sleep(60)
        with db.get_conn() as c:
            for url in urls:
                self.rescanned.append(url)
                c.execute("UPDATE authors SET rescanned = 1, analyze_status = 'pending' WHERE url = ?", (url,))
        return len(urls)


class RescanAfterStop(RescanStages, unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for p in (patch.object(db, "DB_PATH", self.tmp / "x.db"),
                  patch.object(runner, "OUTPUTS_DIR", self.tmp / "out")):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        self.install_stages()

    def start(self, *urls, stop_in_rescan=False):
        path = self.tmp / "l.csv"
        path.write_text("url\n" + "".join(f"{u}\n" for u in urls))
        self.hang_rescan = stop_in_rescan
        r = runner.Run()
        run_id = r.start(path)
        if stop_in_rescan:
            for _ in range(500):
                if self.rescan_calls:
                    break
                time.sleep(0.01)
            r.stop()
        r.join(10)
        return r, run_id

    def cont(self, run_id, action):
        r = runner.Run()
        r.continue_run(run_id, action)
        r.join(10)

    def csv_of(self, run_id):
        with open(db.get_run(run_id)["csv_path"], newline="") as f:
            return {row["url"]: row for row in csv.DictReader(f)}

    def pins(self, run_id):
        with db.get_conn() as c:
            return {r["url"]: r["result_id"] for r in c.execute("SELECT * FROM run_sites WHERE run_id = ?", (run_id,))}

    def test_stop_before_the_rescan_then_resume_runs_the_rescan_once_and_shows_its_result(self):
        self.candidates = {ALPHA}
        _, run_id = self.start(ALPHA, BETA, stop_in_rescan=True)
        self.assertEqual(db.get_run(run_id)["state"], "stopped")
        pins = self.pins(run_id)
        self.assertIsNone(pins[ALPHA])                 # its rescan is still to try
        self.assertIsNotNone(pins[BETA])
        self.assertEqual(self.rescanned, [])
        self.cont(run_id, "resume")
        self.assertEqual(self.rescanned, [ALPHA])
        self.assertEqual(db.get_run(run_id)["state"], "finished")
        rows = self.csv_of(run_id)
        self.assertEqual(rows[ALPHA]["author_emails"], "rescanned-alpha@example.test")
        self.assertEqual(rows[BETA]["author_emails"], "beta@example.test")
        self.assertTrue(all(self.pins(run_id).values()))
        self.cont_again_does_nothing(run_id)

    def cont_again_does_nothing(self, run_id):
        self.assertFalse(runstate.has_work(run_id))
        self.assertEqual(self.rescanned, [ALPHA])      # once, not twice

    def test_a_deferred_site_is_pending_so_resume_is_open_and_retry_is_not(self):
        self.candidates = {ALPHA}
        _, run_id = self.start(ALPHA, BETA, stop_in_rescan=True)
        self.assertEqual(runstate.site_status(run_id), {ALPHA: "pending", BETA: "done"})
        have = runstate.counts(run_id)
        self.assertEqual((have["pending"], have["retryable"]), (1, 0))
        self.assertEqual(runstate.retryable_urls(run_id), [])
        self.crawled.clear()
        queued = runstate.prepare(run_id, "retry")
        self.assertEqual(queued, {"crawl": 0, "analyze": 0, "refresh": 0, "moved": 0})
        with self.assertRaises(ValueError):
            runner.Run().continue_run(run_id, "retry")
        self.assertEqual(self.crawled, [])
        self.assertTrue(runstate.has_work(run_id))
        self.assertIsNone(self.pins(run_id)[ALPHA])    # prepare() didn't pin it either

    def test_a_rescanned_page_waiting_for_its_analysis_is_not_pinned_by_a_stop_either(self):
        self.candidates = {ALPHA}
        _, run_id = self.start(ALPHA)
        self.assertEqual(self.rescanned, [ALPHA])      # the whole pass ran: rescan, analyse again
        # Simulate a stop after the rescan but before the second analysis.
        with db.get_conn() as c:
            c.execute("UPDATE run_sites SET result_id = NULL WHERE url = ?", (ALPHA,))
            c.execute("UPDATE authors SET analyze_status = 'pending', rescanned = 1 WHERE url = ?", (ALPHA,))
        runstate.bind_results(run_id, final=False)
        self.assertIsNone(self.pins(run_id)[ALPHA])
        runstate.bind_results(run_id)                  # final: pinned to the latest snapshot
        self.assertIsNotNone(self.pins(run_id)[ALPHA])

    def test_a_candidate_with_no_usable_contact_link_is_pinned_at_the_end_of_the_pass(self):
        self.candidates = {ALPHA}
        self.real_rescan = True
        # The model named a page on another site: the real rescan finds nothing to fetch.
        original = analyze._mark_done

        def offsite(url, author, rep, check, links, status, contact, *rest, **kw):
            original(url, author, rep, check, links, status,
                     "https://elsewhere.test/contact" if contact else contact, *rest, **kw)

        with patch.object(analyze, "_mark_done", offsite):
            _, run_id = self.start(ALPHA, BETA)
        self.assertEqual(db.get_run(run_id)["state"], "finished")
        self.assertTrue(all(self.pins(run_id).values()))
        self.assertFalse(runstate.has_work(run_id))
        self.assertEqual(runstate.site_status(run_id), {ALPHA: "done", BETA: "done"})

    def test_bind_final_false_leaves_a_candidate_alone_and_true_binds_it(self):
        self.candidates = {ALPHA}
        self.hang_rescan = True
        _, run_id = self.start(ALPHA, stop_in_rescan=True)
        self.assertEqual(runstate.bind_results(run_id, final=False), 0)
        self.assertEqual(runstate.bind_results(run_id, final=True), 1)
