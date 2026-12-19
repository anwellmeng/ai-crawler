"""From a collection to the review: the plan, store_list, the estimate, the API and Export website URLs."""

import csv
import os
import stat
import time
from datetime import date
from unittest.mock import PropertyMock, patch

from author_crawler import awards, db, ingest, planning, window_api
from author_crawler.collect import Collector
from author_crawler.ingest import ListError, plan_from_collections, read_list
from author_crawler.scrapers import engine
from tests.fakes import FakeFetcher
from tests.unit.test_collect import JANE, LIN, SAM, SITE, Hang, make_award, pages
from tests.unit.test_run_passes import FakeStages
from tests.unit.test_window_api import KEY, Base


class Collected(Base):
    """A real Api on a database that holds an award (written to the local folder) and a fake site."""

    def setUp(self):
        super().setUp()
        db.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        db.init_db()
        self.fetcher = FakeFetcher(pages())
        for p in (patch.object(engine, "make_fetcher", side_effect=lambda *a: self.fetcher),
                  patch.object(awards, "local_dir", lambda: self.tmp / "awards")):
            p.start()
            self.addCleanup(p.stop)
        self.save_award(make_award())

    def save_award(self, award):
        awards.save_award(award, self.tmp / "awards" / f"{award.id}.award.json")

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def gather(self, keys=("2024", "2025"), award=None, sample=False):
        collector = Collector()
        collector.start(award or make_award(), list(keys), sample=sample)
        collector.join(10)
        return [r["id"] for r in self.q("SELECT id FROM collections ORDER BY id")]

    def read(self, path):
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.reader(f))


class PlanTest(Collected):
    def test_two_editions_sharing_an_author_give_one_site_with_two_sources_and_associations(self):
        ids = self.gather()
        plan = plan_from_collections(ids)
        self.assertEqual([s.url for s in plan.sites], [JANE, SAM, LIN])
        jane = plan.sites[0]
        self.assertEqual(jane.sources, [(f"{SITE}/p1", "awards.example.com"), (f"{SITE}/p3", "awards.example.com")])
        self.assertEqual(jane.awards, [("demo", "2024", f"{SITE}/p1"), ("demo", "2025", f"{SITE}/p3")])
        self.assertEqual(plan.file_name, "Demo Awards: Year 2024, Year 2025")
        self.assertEqual(plan.repeated, 1)
        self.assertEqual(plan.blocked, 0)

    def test_editions_follow_the_order_given(self):
        a, b = self.gather()
        plan = plan_from_collections([b, a])
        self.assertEqual([s.url for s in plan.sites], [JANE, LIN, SAM])
        self.assertEqual(plan.file_name, "Demo Awards: Year 2025, Year 2024")

    def test_the_file_name_is_cut_to_120_characters(self):
        long = make_award(keys=tuple(f"{n}" * 12 for n in range(1, 10)))
        for k in [e.key for e in long.editions]:
            self.fetcher.pages[f"{SITE}/{k}"] = '<a href="/p1">x</a>'
        self.save_award(long)
        ids = self.gather(keys=[e.key for e in long.editions], award=long)
        self.assertEqual(len(plan_from_collections(ids).file_name), 120)

    def test_blocked_sites_are_dropped_and_counted_once(self):
        ids = self.gather()      # the engine drops these itself; an older collection may still hold one
        with db.get_conn() as conn:
            conn.execute("INSERT INTO collection_sites VALUES (?, 'https://www.facebook.com/someone', ?, 9)", (ids[0], f"{SITE}/p2"))
            conn.execute("INSERT INTO collection_sites VALUES (?, 'https://facebook.com/someone/', ?, 9)", (ids[1], f"{SITE}/p4"))
        plan = plan_from_collections(ids)
        self.assertEqual([s.url for s in plan.sites], [JANE, SAM, LIN])
        self.assertEqual(plan.blocked, 1)

    def test_failed_stopped_running_and_sample_collections_are_refused(self):
        with db.get_conn() as conn:
            for i, state in enumerate(("failed", "stopped", "running")):
                conn.execute("INSERT INTO collections (award_id, edition_key, state) VALUES ('demo', ?, ?)", (f"k{i}", state))
            conn.execute("INSERT INTO collections (award_id, edition_key, state, sample) VALUES ('demo', 's', 'complete', 1)")
        for cid in (1, 2, 3, 4):
            with self.assertRaises(ListError):
                plan_from_collections([cid])
        with self.assertRaisesRegex(ListError, "no longer exists"):
            plan_from_collections([99])
        with self.assertRaisesRegex(ListError, "at least one"):
            plan_from_collections([])

    def test_a_partial_collection_can_be_planned(self):
        del self.fetcher.pages[f"{SITE}/p2"]
        ids = self.gather(keys=["2024"])
        self.assertEqual(self.q("SELECT state FROM collections")[0]["state"], "partial")
        self.assertEqual([s.url for s in plan_from_collections(ids).sites], [JANE])

    def test_store_list_writes_award_and_edition_for_every_source(self):
        plan = plan_from_collections(self.gather())
        run_id = db.create_run(plan.file_name)
        ingest.store_list(plan, run_id)
        rows = self.q("SELECT url, source_url, source_award, award_id, edition, position FROM run_sources "
                      "WHERE run_id = ? AND url = ? ORDER BY position", run_id, JANE)
        self.assertEqual([(r["award_id"], r["edition"], r["source_url"], r["source_award"]) for r in rows],
                         [("demo", "2024", f"{SITE}/p1", "awards.example.com"),
                          ("demo", "2025", f"{SITE}/p3", "awards.example.com")])
        self.assertEqual(len(self.q("SELECT * FROM run_sources WHERE run_id = ?", run_id)), 4)
        self.assertEqual(self.q("SELECT source_url FROM authors WHERE url = ?", JANE)[0]["source_url"], f"{SITE}/p1")

    def test_a_spreadsheet_leaves_award_and_edition_empty(self):
        path = self.tmp / "list.csv"
        path.write_text(f"url,source_url\n{JANE},{SITE}/p1\n")
        run_id = db.create_run("list.csv")
        ingest.store_list(read_list(path), run_id)
        row = self.q("SELECT award_id, edition FROM run_sources WHERE run_id = ?", run_id)[0]
        self.assertEqual((row["award_id"], row["edition"]), ("", ""))


class ReviewApiTest(FakeStages, Collected):
    def setUp(self):
        super().setUp()
        self.install_stages()
        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY
        self.api_ = self.api()

    def test_start_reviewed_after_preview_collection_keeps_every_association(self):
        ids = self.gather()
        preview = self.api_.preview_collection(ids)
        self.assertNotIn("error", preview)
        self.assertEqual(preview["file_name"], "Demo Awards: Year 2024, Year 2025")
        self.assertEqual(preview["source"], {"awards": [{"award_id": "demo", "award": "Demo Awards", "editions": [
            {"label": "Year 2024", "state": "complete", "sites": 2, "failed_pages": 0, "ids": [ids[0]]},
            {"label": "Year 2025", "state": "complete", "sites": 2, "failed_pages": 0, "ids": [ids[1]]}]}]})
        self.assertEqual((preview["total"], preview["counts"]["new"], preview["repeated"]), (3, 3, 1))
        self.assertEqual(preview["estimate"]["sites"], 3)
        reply = self.api_.start_reviewed(preview["token"], "none")
        self.api_._run.join(10)
        run_id = reply["run_id"]
        self.assertEqual(db.get_run(run_id)["file_name"], preview["file_name"])
        rows = self.q("SELECT url, award_id, edition, source_url FROM run_sources WHERE run_id = ? ORDER BY url, position", run_id)
        self.assertEqual([(r["url"], r["award_id"], r["edition"]) for r in rows if r["url"] == JANE],
                         [(JANE, "demo", "2024"), (JANE, "demo", "2025")])
        self.assertEqual({r["award_id"] for r in rows}, {"demo"})
        self.assertEqual(len(self.q("SELECT * FROM run_sites WHERE run_id = ?", run_id)), 3)
        self.assertEqual(self.api_.cancel_preview(), {})

    def test_a_failed_collection_cannot_be_previewed(self):
        self.fetcher.pages[f"{SITE}/2025"] = "<p>nothing</p>"
        ids = self.gather()
        self.assertIn("failed", self.api_.preview_collection([ids[1]])["error"])
        self.assertIn("error", self.api_.preview_collection(["x"]))
        self.assertIn("error", self.api_.preview_collection([]))

    def test_preview_collection_replaces_the_one_preview_slot(self):
        ids = self.gather()
        first = self.api_.preview_collection(ids[:1])
        second = self.api_.preview_collection(ids[1:])
        self.assertEqual(self.api_.start_reviewed(first["token"], "none"), {"error": "Choose the list again."})
        self.assertIn("run_id", self.api_.start_reviewed(second["token"], "none"))
        self.api_._run.join(10)

    def test_list_collections_and_list_awards_show_the_collection(self):
        self.gather()
        got = self.api_.list_collections("demo")["collections"]
        self.assertEqual(len(got), 1)
        self.assertEqual([e["state"] for e in got[0]["editions"]], ["complete", "complete"])
        demo = {a["id"]: a for a in self.api_.list_awards()["awards"]}["demo"]
        self.assertEqual(demo["last_collection"]["sites"], 3)
        self.assertEqual(demo["last_collection"]["ids"], got[0]["reviewable"])
        self.assertEqual(demo["last_yield"], 2)
        self.assertIsNone({a["id"]: a for a in self.api_.list_awards()["awards"]}["bookfest"]["last_collection"])

    def test_a_sample_is_not_offered_for_review_again(self):
        self.gather(sample=True)
        demo = {a["id"]: a for a in self.api_.list_awards()["awards"]}["demo"]
        self.assertIsNone(demo["last_collection"])


class BusyTest(Collected):
    def test_a_run_and_a_collection_refuse_each_other(self):
        api = self.api()
        api._ready_to_run  # the browser is ready: install is a no-op
        with patch.object(type(api._run), "busy", new_callable=PropertyMock, return_value=True):
            refused = api.collect("demo", ["2024"])
            self.assertEqual(refused["error"], "A run is in progress. Stop it or wait for it to finish before collecting.")
        self.fetcher = Hang(pages(), hang_on=f"{SITE}/2024")
        self.assertEqual(api.collect("demo", ["2024"]), {"started": True})
        self.assertTrue(self.fetcher.reached.wait(10))
        self.assertTrue(api.get_collection()["busy"])
        (self.tmp / "list.csv").write_text("url\nhttps://a.example.com\n")
        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY
        self.assertIn("collection is in progress", api.start(str(self.tmp / "list.csv"))["error"])
        self.assertIn("already in progress", api.collect("demo", ["2025"])["error"])
        self.assertTrue(api._is_busy())
        self.assertEqual(api.stop_collection()["state"], "stopping")
        self.assertTrue(api._shutdown(10))
        self.assertEqual(api.get_collection()["state"], "stopped")

    def test_a_browser_recipe_waits_for_the_apps_browser(self):
        self.save_award(make_award(fetcher="browser", award_id="shiny"))
        import threading
        gate = threading.Event()
        api = self.api(ready=False, install=lambda progress: gate.wait(5))
        api._startup()
        self.addCleanup(gate.set)
        self.assertIn("getting ready", api.collect("shiny", ["2024"])["error"])
        self.assertFalse(api.get_collection()["busy"])
        self.assertEqual(api.collect("demo", ["2024"]), {"started": True})   # a requests recipe needs no browser
        api._collector.join(10)
        gate.set()
        api._setup_thread.join(5)
        self.assertEqual(api.collect("shiny", ["2024"]), {"started": True})
        api._collector.join(10)

    def test_collecting_needs_no_api_key(self):
        api = self.api()
        self.assertFalse(api.get_key()["set"])
        self.assertEqual(api.collect("demo", ["2024"]), {"started": True})
        api._collector.join(10)
        self.assertEqual(api.get_collection()["state"], "finished")

    def test_bad_requests_are_plain_errors(self):
        api = self.api()
        self.assertIn("no longer in the library", api.collect("nope", ["2024"])["error"])
        self.assertIn("no edition", api.collect("demo", ["zzz"])["error"])
        self.assertIn("error", api.collect("demo", "2024"))
        self.assertIn("Line 1", api.add_start_pages("ibpa", "https://evil.test/")["error"])

    def test_add_start_pages_through_the_api_lists_them_as_editions(self):
        api = self.api()
        reply = api.add_start_pages("ibpa", "https://ibpabookaward.org/a")
        self.assertEqual(reply["award"]["origin"], "local copy")
        self.assertEqual([e["label"] for e in reply["award"]["editions"]], ["ibpabookaward.org/a"])
        self.assertFalse(reply["award"]["needs_start_pages"])


class EstimateTest(Collected):
    def review(self, **counts):
        base = dict.fromkeys(planning.KINDS, 0) | counts
        sites = [planning.ReviewSite(f"https://o{i}.test/", f"o{i}.test", "outdated", 400) for i in range(base["outdated"])]
        return planning.Review(sites=sites, counts=base)

    def snapshots(self, n, scale=1000):
        with db.get_conn() as conn:
            for i in range(1, n + 1):
                conn.execute("INSERT INTO site_results (url, input_tokens, output_tokens) VALUES (?, ?, 0)",
                             (f"https://s{i}.test/", i * scale))

    def test_fewer_than_twenty_snapshots_give_no_estimate(self):
        self.snapshots(19)
        got = planning.estimate(self.review(new=3), "none")
        self.assertEqual(got, {"sites": 3, "low": None, "high": None, "per_site": None, "low_each": None, "high_each": None})

    def test_snapshots_without_tokens_do_not_count(self):
        self.snapshots(19)
        with db.get_conn() as conn:
            conn.execute("INSERT INTO site_results (url) VALUES ('https://x.test/')")
        self.assertIsNone(planning.estimate(self.review(new=1), "none")["per_site"])

    def test_percentiles_on_a_fixture(self):
        self.snapshots(25)       # costs i * 1000 * 0.10 / 1e6 = i * 1e-4
        got = planning.estimate(self.review(new=2, retry=2, reuse=7), "none")
        self.assertEqual(got["sites"], 4)                      # reused sites cost nothing
        self.assertAlmostEqual(got["per_site"], 13e-4)         # the median of 1..25
        self.assertAlmostEqual(got["low"], 4 * 7e-4)           # 25th percentile: the 7th
        self.assertAlmostEqual(got["high"], 4 * 19e-4)         # 75th percentile: the 19th
        self.assertAlmostEqual(got["low_each"], 7e-4)

    def test_a_refresh_choice_changes_the_count(self):
        self.snapshots(20)
        review = self.review(new=1, outdated=3)
        self.assertEqual(planning.estimate(review, "none")["sites"], 1)
        self.assertEqual(planning.estimate(review, "all")["sites"], 4)
        self.assertEqual(planning.estimate(review, ["https://o0.test/", "https://o2.test/", "https://gone.test/"])["sites"], 3)

    def test_only_the_latest_500_are_used(self):
        self.snapshots(20, scale=1_000_000)
        self.snapshots(500, scale=1)       # the newest 500: tiny
        self.assertLess(planning.estimate(self.review(new=1), "none")["per_site"], 1e-3)

    def test_preview_list_carries_the_estimate_too(self):
        api = self.api()
        path = self.tmp / "list.csv"
        path.write_text("url\nhttps://a.example.com\n")
        self.assertEqual(api.preview_list(str(path))["estimate"]["per_site"], None)
        self.snapshots(20)
        got = api.preview_list(str(path))["estimate"]
        self.assertEqual(got["sites"], 1)
        self.assertGreater(got["per_site"], 0)


class ExportWebsiteUrlsTest(Collected):
    def setUp(self):
        super().setUp()
        self.api_ = self.api()
        self.dest = self.tmp / "desk" / "sites.csv"

    def preview(self):
        return self.api_.preview_collection(self.gather())

    def test_round_trip_through_read_list(self):
        preview = self.preview()
        reply = self.api_.export_website_urls(preview["token"], str(self.dest))
        self.assertEqual(reply, {"saved": True, "path": str(self.dest), "written": 4})
        again = read_list(self.dest)
        want = plan_from_collections([1, 2])
        self.assertEqual([(s.url, [p[0] for p in s.sources]) for s in again.sites],
                         [(s.url, [p[0] for p in s.sources]) for s in want.sites])
        self.assertEqual(self.read(self.dest)[0], ["author_website_url", "source_url", "source_award"])

    def test_a_spreadsheet_review_exports_too_and_a_site_without_source_gets_empty_cells(self):
        path = self.tmp / "list.csv"
        path.write_text(f"url,source_url\n{JANE},{SITE}/p1\n{SAM},\n")
        preview = self.api_.preview_list(str(path))
        self.api_.export_website_urls(preview["token"], str(self.dest))
        self.assertEqual(self.read(self.dest)[1:], [[JANE, f"{SITE}/p1", "awards.example.com"], [SAM, "", ""]])

    def test_every_cell_is_scrubbed_of_listed_addresses(self):
        path = self.tmp / "list.csv"
        path.write_text(f"url,source_url\n{JANE},https://src.test/p?contact=blocked.person@example.com\n")
        (self.tmp / "do_not_email.csv").write_text("blocked.person@example.com\n")
        preview = self.api_.preview_list(str(path))
        self.api_.export_website_urls(preview["token"], str(self.dest))
        text = self.dest.read_text(encoding="utf-8")
        self.assertNotIn("blocked.person", text)
        self.assertIn("[removed]", text)

    def test_an_unreadable_do_not_email_list_writes_nothing(self):
        preview = self.preview()
        (self.tmp / "do_not_email.csv").write_bytes(b"\xff\xfe\xfa\x00")
        reply = self.api_.export_website_urls(preview["token"], str(self.dest))
        self.assertIn("Nothing was exported", reply["error"])
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.dest.parent.exists())

    def test_one_file_with_mode_0644_and_no_history(self):
        preview = self.preview()
        self.api_.export_website_urls(preview["token"], str(self.dest))
        self.assertEqual([p.name for p in self.dest.parent.iterdir()], ["sites.csv"])
        self.assertEqual(stat.S_IMODE(os.stat(self.dest).st_mode), 0o644)
        for table in ("exported", "export_events", "export_recipients"):
            self.assertEqual(self.q(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"], 0)
        again = self.api_.export_website_urls(preview["token"], str(self.dest))   # the preview stays
        self.assertTrue(again["saved"])

    def test_refuses_the_apps_own_folder_a_stale_token_and_a_cancelled_dialog(self):
        preview = self.preview()
        own = self.tmp / "outputs" / "runs"
        with patch.object(window_api, "OUTPUTS_DIR", self.tmp / "outputs"):
            self.assertIn("outside the app's own data",
                          self.api_.export_website_urls(preview["token"], str(own / "x.csv"))["error"])
        self.assertEqual(self.api_.export_website_urls("stale", str(self.dest)), {"error": "Choose the list again."})
        self.assertEqual(self.api_.export_website_urls(preview["token"]), {"saved": False})
