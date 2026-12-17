"""The window's calls for adding an award, and how the three jobs share the one slot. Offline."""

import threading
from unittest.mock import PropertyMock, patch

from author_crawler import analyze, awards, db, discovering
from author_crawler.scrapers import discover as dsc
from tests import sites
from tests.fakes import FakeFetcher, create_of, fake_anthropic
from tests.unit.test_collect import SITE as COLLECT_SITE, make_award, pages as collect_pages
from tests.unit.test_discovering import BYLINE, PAGED, Hang, right_picks, wait_for
from tests.unit.test_window_api import KEY, Base


class DiscoveryApi(Base):
    def setUp(self):
        super().setUp()
        db.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        db.init_db()
        self.site = PAGED
        self.fetcher = None
        self.client = fake_anthropic(raises=AssertionError("Claude must not be asked here"))
        for p in (patch.object(awards, "local_dir", lambda: self.tmp / "awards"),
                  patch.object(dsc, "make_fetcher", side_effect=lambda *a: self.fetcher or FakeFetcher(self.site.pages)),
                  patch.object(analyze, "AsyncAnthropic", self.client)):
            p.start()
            self.addCleanup(p.stop)
        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY
        self.api_ = self.api()
        self.addCleanup(self.api_._discoverer.stop)

    def finish(self):
        self.api_._discoverer.join(15)
        return self.api_.get_discovery()


class TestOptionsAndStart(DiscoveryApi):
    def test_options_say_whether_a_key_is_set_and_what_a_question_costs(self):
        got = self.api_.get_discovery_options()
        self.assertTrue(got["key_set"])
        self.assertEqual(got["questions"], 2)
        self.assertAlmostEqual(got["per_question"], discovering.question_cost())
        self.keyring.stored.clear()
        self.assertFalse(self.api().get_discovery_options()["key_set"])

    def test_the_browser_must_be_ready(self):
        gate = threading.Event()
        api = self.api(ready=False, install=lambda progress: gate.wait(5))
        api._startup()
        self.addCleanup(gate.set)
        self.assertIn("getting ready", api.start_discovery("Demo", self.site.start)["error"])
        self.assertFalse(api.get_discovery()["busy"])

    def test_claude_needs_a_key_but_the_user_alone_does_not(self):
        self.keyring.stored.clear()
        api = self.api()
        self.assertIn("No API key", api.start_discovery("Demo", self.site.start, True)["error"])
        self.assertFalse(api.get_discovery()["busy"])
        self.assertEqual(api.start_discovery("Demo", self.site.start, False)["award_id"], "award")
        api._discoverer.join(15)
        self.assertEqual(create_of(self.client).await_count, 0)

    def test_bad_input_is_a_plain_error(self):
        self.assertIn("web address", self.api_.start_discovery("Demo", "nope")["error"])
        self.assertIn("name", self.api_.start_discovery("", self.site.start)["error"])


class TestApproveAndDiscard(DiscoveryApi):
    def test_approve_saves_and_resets_and_list_awards_shows_the_new_award_with_its_origin_and_cost(self):
        self.api_.start_discovery("Demo Awards", self.site.start)
        snap = self.finish()
        self.assertTrue(snap["result"]["recipe_ready"])
        self.assertEqual(self.api_.save_discovered("wrong")["error"], "There is nothing to save. Run the search again.")
        self.assertEqual(self.api_.save_discovered(snap["token"]), {"saved": True, "award_id": "award"})
        self.assertEqual(self.api_.get_discovery()["state"], "idle")
        listed = {a["id"]: a for a in self.api_.list_awards()["awards"]}["award"]
        self.assertEqual((listed["origin"], listed["name"], listed["discovered_from"]), ("yours", "Demo Awards", self.site.start))
        self.assertEqual(listed["discovery_cost"], 0.0)
        self.assertTrue(listed["editions"])
        self.assertIsNone({a["id"]: a for a in self.api_.list_awards()["awards"]}["bookfest"]["discovered_from"])
        self.assertEqual(self.api_.save_discovered(snap["token"])["error"], "There is nothing to save. Run the search again.")

    def test_discard_saves_nothing(self):
        self.api_.start_discovery("Demo Awards", self.site.start)
        self.finish()
        self.assertEqual(self.api_.discard_discovery(), {})
        self.assertEqual(self.api_.get_discovery()["state"], "idle")
        self.assertFalse((self.tmp / "awards").exists())
        self.assertEqual(self.api_.list_awards()["awards"][-1]["id"], "pageturner")

    def test_a_result_with_no_recipe_cannot_be_approved(self):
        self.site = BYLINE
        self.api_.start_discovery("Demo", self.site.start)
        q = wait_for(lambda: self.api_.get_discovery()["question"], "question")
        self.assertEqual(self.api_.answer_discovery("stale", {"picks": right_picks(q)})["error"], "That question is no longer open.")
        self.assertEqual(self.api_.answer_discovery(q["id"], {"picks": {p["page"]: -1 for p in q["pages"]}}), {})
        snap = self.finish()
        self.assertFalse(snap["result"]["recipe_ready"])
        self.assertIsNone(snap["token"])
        self.assertIn("error", self.api_.save_discovered(snap["token"] or ""))

    def test_the_questions_answer_through_the_api(self):
        self.site = BYLINE
        self.api_.start_discovery("Demo", self.site.start)
        q = wait_for(lambda: self.api_.get_discovery()["question"], "question")
        self.assertIn("error", self.api_.answer_discovery(q["id"], {"picks": {"x": 1}}))
        self.api_.answer_discovery(q["id"], {"picks": right_picks(q)})
        self.assertTrue(self.finish()["result"]["recipe_ready"])


class TestOneJobAtATime(DiscoveryApi):
    def test_discovery_refuses_while_a_run_or_a_collection_goes_and_they_refuse_it(self):
        api = self.api_
        with patch.object(type(api._run), "busy", new_callable=PropertyMock, return_value=True):
            self.assertIn("run is in progress", api.start_discovery("Demo", self.site.start)["error"])
        self.fetcher = Hang(self.site.pages, hang_on=self.site.start)
        self.assertTrue(api.start_discovery("Demo", self.site.start)["started"])
        self.assertTrue(self.fetcher.reached.wait(10))
        self.assertTrue(api.get_discovery()["busy"])
        self.assertTrue(api._is_busy())
        # a run, a collection and a second discovery all refuse
        (self.tmp / "list.csv").write_text("url\nhttps://a.example.com\n")
        self.assertIn("An award is being added", api.start(str(self.tmp / "list.csv"))["error"])
        awards.save_award(make_award(), self.tmp / "awards" / "demo.award.json")
        self.assertIn("An award is being added", api.collect("demo", ["2024"])["error"])
        self.assertIn("already", api.start_discovery("Again", self.site.start)["error"])
        self.assertIn("error", api.save_discovered("x"))
        self.assertEqual(api.stop_discovery()["state"], "stopping")
        self.assertTrue(api._shutdown(10))
        self.assertEqual(api.get_discovery()["state"], "stopped")

    def test_discovery_refuses_while_a_collection_goes(self):
        api = self.api_
        awards.save_award(make_award(), self.tmp / "awards" / "demo.award.json")
        hang = Hang(collect_pages(), hang_on=f"{COLLECT_SITE}/2024")
        with patch("author_crawler.scrapers.engine.make_fetcher", side_effect=lambda *a: hang):
            self.assertTrue(api.collect("demo", ["2024"])["started"])
            self.assertTrue(hang.reached.wait(10))
            self.assertIn("collection is in progress", api.start_discovery("Demo", self.site.start)["error"])
            api.stop_collection()
            api._collector.join(10)
