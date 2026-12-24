"""The window's side of Resume, Retry failed websites and Refresh."""

import time
import unittest

from author_crawler import db, runstate, window_api
from tests.unit.test_run_passes import ALPHA, BETA, FakeStages
from tests.unit.test_window_api import KEY, Base


class WindowPasses(FakeStages, Base):
    def setUp(self):
        super().setUp()
        self.install_stages()
        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY
        self.list = self.tmp / "list.csv"
        self.list.write_text(f"url\n{ALPHA}\n{BETA}\n")

    def start(self, api, hang_after=None):
        self.hang_after = hang_after
        run_id = api.start(str(self.list))["run_id"]
        if hang_after:
            for _ in range(500):
                if self.crawled and self.crawled[-1] == hang_after:
                    break
                time.sleep(0.01)
        else:
            api._run.join(10)
        return run_id

    def run_info(self, api, run_id):
        return next(r for r in api.list_runs()["runs"] if r["id"] == run_id)

    def test_an_all_failed_crawl_can_be_retried_but_not_resumed(self):
        self.crawl_fails = {ALPHA: "timed out", BETA: "timed out"}
        api = self.api()
        run_id = self.start(api)
        info = self.run_info(api, run_id)
        self.assertEqual(info["state"], "failed")
        self.assertEqual((info["can_resume"], info["can_retry"], info["can_refresh"]), (False, True, False))
        self.assertEqual(info["counts_detail"], {"total": 2, "done": 0, "pending": 0, "failed": 2,
                                                 "refreshing": 0, "refresh_failed": 0, "retryable": 2})
        self.assertIn("error", api.resume(run_id))
        self.crawled.clear()
        self.crawl_fails = {}
        self.assertEqual(api.retry(run_id), {"run_id": run_id})
        api._run.join(10)
        self.assertEqual(sorted(self.crawled), [ALPHA, BETA])        # exactly those websites
        info = self.run_info(api, run_id)
        self.assertEqual((info["state"], info["can_retry"], info["can_refresh"]), ("finished", False, True))
        self.assertEqual(info["counts_detail"]["done"], 2)

    def test_retry_and_refresh_take_a_list_of_websites(self):
        self.crawl_fails = {ALPHA: "x", BETA: "x"}
        api = self.api()
        run_id = self.start(api)
        self.crawl_fails = {}
        self.crawled.clear()
        self.assertIn("error", api.retry(run_id, "not a list"))
        self.assertIn("error", api.retry(run_id, ["https://nothere.example.com"]))
        self.assertEqual(api.retry(run_id, [BETA]), {"run_id": run_id})
        api._run.join(10)
        self.assertEqual(self.crawled, [BETA])
        self.crawled.clear()
        self.assertEqual(api.refresh(run_id, [BETA]), {"run_id": run_id})
        api._run.join(10)
        self.assertEqual(self.crawled, [BETA])

    def test_nothing_is_offered_or_allowed_while_a_run_goes(self):
        self.crawl_fails = {ALPHA: "x"}
        api = self.api()
        first = self.start(api)
        self.crawl_fails = {}
        new = "https://gamma.example.com"        # not BETA: its fresh result is reused, so that run would end at once
        self.list.write_text(f"url\n{new}\n")
        second = self.start(api, hang_after=new)
        try:
            self.assertEqual(self.crawled[-1], new)
            self.assertEqual(api.retry(first), {"error": window_api.BUSY})
            self.assertEqual(api.refresh(first), {"error": window_api.BUSY})
            self.assertEqual(api.refresh(second)["error"], "This run is still going.")
            info = self.run_info(api, second)
            self.assertEqual((info["can_retry"], info["can_refresh"], info["can_resume"]), (False, False, False))
        finally:
            api.stop()
            api._run.join(10)

    def test_results_say_when_each_site_was_checked_and_how_a_refresh_went(self):
        api = self.api()
        run_id = self.start(api)
        rows = {r["url"]: r for r in api.results(run_id)["rows"]}
        with db.get_conn() as c:
            today = runstate.local_date(c.execute("SELECT crawled_at FROM site_results LIMIT 1").fetchone()[0])
        for row in rows.values():
            self.assertEqual((row["checked_on"], row["refresh_error"], row["refreshing"]), (today, None, False))
        with db.get_conn() as c:
            c.execute("UPDATE site_results SET legacy = 1 WHERE url = ?", (BETA,))
            c.execute("UPDATE run_sites SET refresh_error = '2026-03-04: it timed out' WHERE url = ?", (ALPHA,))
            c.execute("UPDATE run_sites SET refresh_requested_at = datetime('now') WHERE url = ?", (BETA,))
        rows = {r["url"]: r for r in api.results(run_id)["rows"]}
        self.assertEqual(rows[BETA]["checked_on"], "age unknown")
        self.assertTrue(rows[BETA]["refreshing"])
        self.assertEqual(rows[ALPHA]["refresh_error"], "2026-03-04: it timed out")
        self.assertFalse(rows[ALPHA]["refreshing"])

    def test_a_failed_refresh_shows_the_warning_and_keeps_the_result(self):
        self.emails = {ALPHA: ["old@example.test"]}
        api = self.api()
        run_id = self.start(api)
        self.crawl_fails = {ALPHA: "timed out"}
        self.assertEqual(api.refresh(run_id, [ALPHA]), {"run_id": run_id})
        api._run.join(10)
        rows = {r["url"]: r for r in api.results(run_id)["rows"]}
        self.assertTrue(rows[ALPHA]["refresh_error"].endswith(": timed out"))
        self.assertEqual(rows[ALPHA]["author_emails"], "old@example.test")
        self.assertIn("Refresh on ", rows[ALPHA]["note"])
        self.assertIn("showing the result from", rows[ALPHA]["note"])
        self.assertIsNone(rows[BETA]["refresh_error"])
        info = self.run_info(api, run_id)
        self.assertEqual(info["counts_detail"]["refresh_failed"], 1)
        self.assertTrue(info["can_retry"])

    def test_a_stopped_run_can_always_be_resumed_and_a_busy_start_is_refused(self):
        api = self.api()
        run_id = self.start(api, hang_after=ALPHA)
        api.stop()
        api._run.join(10)
        info = self.run_info(api, run_id)
        self.assertEqual((info["state"], info["can_resume"]), ("stopped", True))
        self.hang_after = None
        self.assertEqual(api.resume(run_id), {"run_id": run_id})
        api._run.join(10)
        self.assertEqual(self.run_info(api, run_id)["state"], "finished")

    def test_costs_after_a_retry_add_to_the_run(self):
        self.crawl_fails = {ALPHA: "x"}
        api = self.api()
        run_id = self.start(api)
        before = self.run_info(api, run_id)["input_tokens"]
        self.crawl_fails = {}
        api.retry(run_id)
        api._run.join(10)
        self.assertEqual(self.run_info(api, run_id)["input_tokens"], before + 100)


if __name__ == "__main__":
    unittest.main()
