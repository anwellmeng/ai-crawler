"""Starting from a review: what each kind of site gets, and what a stop keeps.
Offline; made-up addresses."""

import csv
import time
import unittest
from datetime import datetime

from author_crawler import db, ingest, planning, runstate
from tests.unit.test_planning import stamp as stamp_on
from tests.unit.test_run_passes import ALPHA, BETA, GAMMA, FakeStages
from tests.unit.test_window_api import KEY, Base

DELTA = "https://delta.example.net"


def stamp(days_ago: int) -> str:
    """A crawl time `days_ago` local days before the real today: the app's preview ages results from the real
    clock, so a fixed day here would make every age wrong by one each day after it."""
    return stamp_on(days_ago, today=datetime.now().astimezone().date())


class Reviewed(FakeStages, Base):
    def setUp(self):
        super().setUp()
        self.install_stages()
        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY
        self.list = self.tmp / "list.csv"
        self.api_ = self.api()

    # ── helpers ──

    def write(self, *urls):
        self.list.write_text("url\n" + "".join(f"{u}\n" for u in urls))

    def first_run(self, *urls):
        self.write(*urls)
        run_id = self.api_.start(str(self.list))["run_id"]
        self.api_._run.join(10)
        self.crawled.clear()
        self.analysed.clear()
        return run_id

    def age(self, *urls, days=200):
        with db.get_conn() as c:
            for url in urls:
                c.execute("UPDATE site_results SET crawled_at = ? WHERE url = ?", (stamp(days), url))

    def review(self, *urls, refresh="none"):
        """preview + start_reviewed; returns (preview, run id)."""
        self.write(*urls)
        preview = self.api_.preview_list(str(self.list))
        reply = self.api_.start_reviewed(preview["token"], refresh)
        self.api_._run.join(10)
        return preview, reply.get("run_id"), reply

    def q(self, sql, *params):
        with db.get_conn() as c:
            return [dict(r) for r in c.execute(sql, params)]

    def pin(self, run_id, url):
        return self.q("SELECT result_id FROM run_sites WHERE run_id = ? AND url = ?", run_id, url)[0]["result_id"]

    def csv_of(self, run_id):
        with open(db.get_run(run_id)["csv_path"], newline="") as f:
            return {r["url"]: r for r in csv.DictReader(f)}

    def latest(self, url):
        return self.q("SELECT MAX(id) AS m FROM site_results WHERE url = ?", url)[0]["m"]

    def dump(self):
        with db.get_conn() as c:
            tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
            return {t: [tuple(r) for r in c.execute(f"SELECT * FROM {t}")] for t in tables}

    # ── preview ──

    def test_the_preview_counts_each_kind_and_lists_the_outdated_sites(self):
        self.crawl_fails = {GAMMA: "down"}
        self.first_run(ALPHA, BETA, GAMMA)
        self.age(ALPHA, days=200)
        self.write(ALPHA, BETA, GAMMA, DELTA, "not a url")
        p = self.api_.preview_list(str(self.list))
        self.assertEqual(p["counts"], {"new": 1, "reuse": 1, "outdated": 1, "retry": 1})
        self.assertEqual((p["total"], p["file_name"], p["reuse_days"]), (4, "list.csv", 180))
        self.assertEqual(p["outdated"], [{"url": ALPHA, "age_days": 200}])
        self.assertEqual((p["unusable_total"], p["unusable"][0]["text"]), (1, "not a url"))

    def test_preview_and_cancel_write_nothing(self):
        self.first_run(ALPHA)
        self.age(ALPHA)
        self.write(ALPHA, BETA)
        before = self.dump()
        p = self.api_.preview_list(str(self.list))
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.api_.cancel_preview(), {})
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.api_.start_reviewed(p["token"], "none"), {"error": "Choose the list again."})

    def test_a_list_that_cannot_be_used_is_refused_and_a_new_preview_replaces_the_last(self):
        self.write("nothing here")
        self.assertIn("error", self.api_.preview_list(str(self.list)))
        self.assertIn("error", self.api_.preview_list(str(self.tmp / "nope.csv")))
        self.write(ALPHA)
        first = self.api_.preview_list(str(self.list))
        second = self.api_.preview_list(str(self.list))
        self.assertEqual(self.api_.start_reviewed(first["token"], "none"), {"error": "Choose the list again."})
        self.assertIn("run_id", self.api_.start_reviewed(second["token"], "none"))
        self.api_._run.join(10)
        # the token is spent by the start
        self.assertEqual(self.api_.start_reviewed(second["token"], "none"), {"error": "Choose the list again."})

    # ── start_reviewed ──

    def test_none_pins_outdated_sites_and_never_crawls_them(self):
        self.first_run(ALPHA, BETA)
        self.age(ALPHA, BETA)
        old = {u: self.latest(u) for u in (ALPHA, BETA)}
        with db.get_conn() as c:   # e.g. another run's stopped refresh left their rows pending
            c.execute("UPDATE authors SET crawl_status = 'pending' WHERE url IN (?, ?)", (ALPHA, BETA))
        _, run_id, _ = self.review(ALPHA, BETA, DELTA, refresh="none")
        self.assertEqual(self.crawled, [DELTA])
        self.assertEqual(self.analysed, [DELTA])
        self.assertEqual({u: self.pin(run_id, u) for u in (ALPHA, BETA)}, old)
        self.assertEqual(db.get_run(run_id)["state"], "finished")
        self.assertEqual(self.csv_of(run_id)[ALPHA]["status"], "ok")

    def test_a_list_of_urls_refreshes_only_those_and_moves_their_pins(self):
        self.first_run(ALPHA, BETA)
        self.age(ALPHA, BETA)
        old = {u: self.latest(u) for u in (ALPHA, BETA)}
        _, run_id, _ = self.review(ALPHA, BETA, DELTA, refresh=[ALPHA])
        self.assertEqual(sorted(self.crawled), sorted([ALPHA, DELTA]))
        self.assertGreater(self.pin(run_id, ALPHA), old[ALPHA])
        self.assertEqual(self.pin(run_id, ALPHA), self.latest(ALPHA))
        self.assertEqual(self.pin(run_id, BETA), old[BETA])
        self.assertIsNone(self.q("SELECT refresh_requested_at AS r FROM run_sites WHERE url = ?", ALPHA)[0]["r"])

    def test_all_refreshes_every_outdated_site_but_not_the_fresh_ones(self):
        self.first_run(ALPHA, BETA, GAMMA)
        self.age(ALPHA, BETA)
        _, run_id, _ = self.review(ALPHA, BETA, GAMMA, refresh="all")
        self.assertEqual(sorted(self.crawled), sorted([ALPHA, BETA]))
        self.assertEqual(runstate.counts(run_id)["done"], 3)

    def test_the_choice_must_come_from_the_outdated_list(self):
        self.first_run(ALPHA, BETA)
        self.age(ALPHA)
        self.write(ALPHA, BETA)
        p = self.api_.preview_list(str(self.list))
        for bad in ([BETA], ["https://other.example.com"], "maybe", None, [1]):
            self.assertEqual(self.api_.start_reviewed(p["token"], bad), {"error": "Choose websites from the list."})
        self.assertEqual(self.q("SELECT COUNT(*) AS n FROM runs")[0]["n"], 1)   # no run was made

    def test_a_chosen_site_refreshed_meanwhile_is_reused_not_refused(self):
        self.first_run(ALPHA, BETA)
        self.age(ALPHA, BETA)
        self.write(ALPHA, BETA)
        p = self.api_.preview_list(str(self.list))
        with db.get_conn() as c:   # another process refreshed ALPHA
            c.execute("UPDATE site_results SET crawled_at = ? WHERE url = ?", (stamp(1), ALPHA))
        reply = self.api_.start_reviewed(p["token"], [ALPHA, BETA])
        self.assertIn("run_id", reply)
        self.api_._run.join(10)
        self.assertEqual(self.crawled, [BETA])

    def test_retry_sites_are_crawled_or_analysed_again(self):
        self.crawl_fails = {ALPHA: "timed out"}
        self.analyze_fails = {BETA: "refused"}
        self.first_run(ALPHA, BETA, GAMMA)
        self.crawl_fails, self.analyze_fails = {}, {}
        p, run_id, _ = self.review(ALPHA, BETA, GAMMA, refresh="none")
        self.assertEqual(p["counts"]["retry"], 2)
        self.assertEqual(self.crawled, [ALPHA])
        self.assertEqual(sorted(self.analysed), sorted([ALPHA, BETA]))
        self.assertEqual(runstate.counts(run_id)["done"], 3)

    def test_start_means_preview_and_none(self):
        self.first_run(ALPHA)
        self.age(ALPHA)
        self.write(ALPHA, BETA)
        run_id = self.api_.start(str(self.list))["run_id"]
        self.api_._run.join(10)
        self.assertEqual(self.crawled, [BETA])
        self.assertIsNotNone(self.pin(run_id, ALPHA))

    def test_a_reused_site_whose_row_is_pending_is_not_crawled_or_analysed_by_this_run(self):
        self.first_run(ALPHA)
        with db.get_conn() as c:   # another run's stopped refresh
            c.execute("UPDATE authors SET crawl_status = 'pending' WHERE url = ?", (ALPHA,))
        _, run_id, _ = self.review(ALPHA, DELTA)
        self.assertEqual(self.crawled, [DELTA])
        self.assertEqual(self.analysed, [DELTA])
        self.assertFalse(runstate.has_work(run_id))

    def test_a_site_is_matched_by_page_key_not_by_the_url_as_written(self):
        self.first_run(ALPHA)
        self.age(ALPHA)
        written = "http://www.alpha.example.com/"
        _, run_id, _ = self.review(written, refresh=[written])
        self.assertEqual(self.crawled, [ALPHA])
        self.assertEqual(self.pin(run_id, ALPHA), self.latest(ALPHA))

    # ── after a stop ──

    def test_a_stop_and_resume_keep_the_choice_and_ask_nothing_again(self):
        self.first_run(ALPHA, BETA)
        self.age(ALPHA, BETA)
        old = {u: self.latest(u) for u in (ALPHA, BETA)}
        self.hang_after = ALPHA
        self.write(ALPHA, BETA, DELTA)
        p = self.api_.preview_list(str(self.list))
        run_id = self.api_.start_reviewed(p["token"], [ALPHA])["run_id"]
        for _ in range(500):
            if self.crawled and self.crawled[-1] == ALPHA:
                break
            time.sleep(0.01)
        self.api_.stop()
        self.api_._run.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "stopped")
        self.assertEqual(self.pin(run_id, ALPHA), old[ALPHA])      # still the old result
        self.hang_after = None
        self.crawled.clear()
        self.assertEqual(self.api_.resume(run_id), {"run_id": run_id})
        self.api_._run.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "finished")
        self.assertEqual(self.pin(run_id, ALPHA), self.latest(ALPHA))
        self.assertGreater(self.pin(run_id, ALPHA), old[ALPHA])
        self.assertEqual(self.pin(run_id, BETA), old[BETA])
        self.assertNotIn(BETA, self.crawled)

    # ── ages that must not move ──

    def age_of(self, url):
        self.write(url)
        review = planning.classify(ingest.read_list(self.list), 180)
        site = review.sites[0]
        return site.kind, site.age_days, self.q("SELECT crawled_at AS c FROM site_results WHERE url = ? "
                                                "ORDER BY id DESC", url)[0]["c"]

    def test_a_failed_refresh_does_not_make_a_result_look_new(self):
        self.first_run(ALPHA)
        self.age(ALPHA)
        before = self.age_of(ALPHA)
        self.crawl_fails = {ALPHA: "timed out"}
        _, run_id, _ = self.review(ALPHA, refresh="all")
        self.assertEqual(self.q("SELECT refresh_error AS e FROM run_sites WHERE run_id = ?", run_id)[0]["e"][12:], "timed out")
        self.assertEqual(self.age_of(ALPHA), before)
        self.assertEqual(before[:2], ("outdated", 200))

    def test_reimporting_the_list_does_not_change_the_age(self):
        self.first_run(ALPHA)
        self.age(ALPHA)
        before = self.age_of(ALPHA)
        ingest.store_list(ingest.read_list(self.list), None)
        ingest.store_list(ingest.read_list(self.list), None)
        self.assertEqual(self.age_of(ALPHA), before)

    def test_export_and_results_do_not_change_the_age(self):
        run_id = self.first_run(ALPHA)
        self.age(ALPHA)
        before = self.age_of(ALPHA)
        self.api_.results(run_id)
        from author_crawler.export import export
        export(run_id=run_id, batch_id=1, out_path=self.tmp / "again.csv")
        self.assertEqual(self.age_of(ALPHA), before)
        self.assertEqual(before[:2], ("outdated", 200))


if __name__ == "__main__":
    unittest.main()
