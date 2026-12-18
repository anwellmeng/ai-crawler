"""Combined awards, new editions only, retrying a partial edition. Offline; never compares a fixed date with the clock."""

import unittest
from unittest.mock import PropertyMock, patch

from author_crawler import awards, collect, db, ingest
from author_crawler.awards import AwardError, select_editions
from author_crawler.collect import CollectError, Collector
from author_crawler.ingest import ListError, plan_from_collections
from author_crawler.scrapers.fetch import FetchError
from tests.fakes import FakeFetcher
from tests.unit.test_collect import JANE, LIN, SAM, SITE, DbCase, Hang, make_award, pages
from tests.unit.test_collect_review import Collected


def other(award_id="other", keys=("2025",)):
    return make_award(award_id=award_id, keys=keys)


class Rows:
    """Collections written directly, so a state, a sample or an order is exactly as a test needs it."""

    def row(self, award, edition, state, sample=0, sites=1, error=None, urls=(), start=0):
        with db.get_conn() as conn:
            cid = conn.execute(
                "INSERT INTO collections (award_id, edition_key, started_at, finished_at, state, sample, sites, error) "
                "VALUES (?, ?, '2026-01-01T00:00:00', '2026-01-01T00:10:00', ?, ?, ?, ?)",
                (award, edition, state, sample, sites, error)).lastrowid
            for i, url in enumerate(urls):
                conn.execute("INSERT INTO collection_sites VALUES (?, ?, ?, ?)", (cid, url, f"{SITE}/p{start + i}", i))
        return cid


class SelectEditionsTest(DbCase, Rows):
    def setUp(self):
        super().setUp()
        self.award = make_award(keys=("2024", "2025", "2026"))

    def test_all_and_custom_keep_the_awards_order(self):
        self.assertEqual(select_editions(self.award, "all"), ["2024", "2025", "2026"])
        self.assertEqual(select_editions(self.award, "custom", ["2026", "2024"]), ["2024", "2026"])
        self.assertEqual(select_editions(self.award, "custom", ["2025", "2025"]), ["2025"])

    def test_custom_refuses_an_unknown_key_and_an_empty_choice(self):
        with self.assertRaisesRegex(AwardError, "no edition 'nope'"):
            select_editions(self.award, "custom", ["2024", "nope"])
        for empty in ([], None):
            with self.assertRaisesRegex(AwardError, "Choose at least one edition."):
                select_editions(self.award, "custom", empty)
        with self.assertRaises(AwardError):
            select_editions(self.award, "sideways")

    def test_new_includes_everything_but_complete_editions(self):
        self.row("demo", "2024", "complete")
        self.row("demo", "2025", "partial")
        self.assertEqual(select_editions(self.award, "new"), ["2025", "2026"])
        self.row("demo", "2026", "failed")
        self.assertEqual(select_editions(self.award, "new"), ["2025", "2026"])
        self.row("demo", "2026", "stopped")
        self.assertEqual(select_editions(self.award, "new"), ["2025", "2026"])
        self.row("demo", "2025", "complete", sample=1)                      # a sample never completes an edition
        self.assertEqual(select_editions(self.award, "new"), ["2025", "2026"])
        self.row("demo", "2025", "complete")
        self.assertEqual(select_editions(self.award, "new"), ["2026"])

    def test_a_later_partial_does_not_uncomplete_an_edition(self):
        self.row("demo", "2024", "complete")
        self.row("demo", "2024", "partial")
        self.assertNotIn("2024", select_editions(self.award, "new"))        # complete once is enough, as the spec says

    def test_new_with_everything_collected_is_empty_and_has_a_sentence(self):
        for key in ("2024", "2025", "2026"):
            self.row("demo", key, "complete")
        self.assertEqual(select_editions(self.award, "new"), [])
        self.assertEqual(awards.all_collected_message(self.award),
                         "Every edition of Demo Awards has been collected. Choose editions to collect one again.")

    def test_an_award_with_one_edition_all(self):
        one = make_award(award_id="solo", keys=("all",))
        self.assertEqual(select_editions(one, "new"), ["all"])
        self.row("solo", "all", "partial")
        self.assertEqual(select_editions(one, "new"), ["all"])
        self.row("solo", "all", "complete")
        self.assertEqual(select_editions(one, "new"), [])

    def test_input_awards_use_their_saved_start_pages_in_all_three_modes(self):
        builtin = {a.id: a for a in awards.library().awards}["ibpa"]
        for mode in ("all", "new"):
            with self.assertRaisesRegex(AwardError, "start pages"):
                select_editions(builtin, mode)
        saved = collect.add_start_pages(builtin, "https://ibpabookaward.org/a\nhttps://ibpabookaward.org/b")
        keys = [e.key for e in saved.editions]
        self.assertEqual(select_editions(saved, "all"), keys)
        self.assertEqual(select_editions(saved, "custom", keys[::-1]), keys)
        self.row("ibpa", keys[0], "complete")
        self.assertEqual(select_editions(saved, "new"), keys[1:])


class StartManyTest(DbCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = make_award(keys=("2024", "2025", "2026")), other()

    def test_two_awards_in_order_with_one_job(self):
        job = Collector()
        job.start_many([(self.a, ["2024", "2025"]), (self.b, ["2025"])])
        job.join(10)
        snap = job.snapshot()
        self.assertEqual(snap["state"], "finished")
        rows = self.q("SELECT award_id, edition_key, state, job FROM collections ORDER BY id")
        self.assertEqual([(r["award_id"], r["edition_key"], r["state"]) for r in rows],
                         [("demo", "2024", "complete"), ("demo", "2025", "complete"), ("other", "2025", "complete")])
        self.assertEqual({r["job"] for r in rows}, {snap["job"]})
        self.assertEqual([(x["award_id"], x["state"], [e["state"] for e in x["editions"]]) for x in snap["awards"]],
                         [("demo", "done", ["complete", "complete"]), ("other", "done", ["complete"])])

    def test_the_snapshot_shows_each_awards_state_while_it_runs(self):
        self.fetcher = Hang(pages(), hang_on=f"{SITE}/2025")
        job = Collector()
        job.start_many([(self.a, ["2024"]), (self.b, ["2025"])])
        self.assertTrue(self.fetcher.reached.wait(10))
        snap = job.snapshot()
        self.assertEqual([(x["award_id"], x["state"]) for x in snap["awards"]], [("demo", "done"), ("other", "running")])
        self.assertEqual((snap["award_id"], snap["current"]), ("other", "2025"))
        self.assertEqual([e["key"] for e in snap["editions"]], ["2025"])
        job.stop()
        job.join(10)

    def test_one_edition_that_raises_does_not_stop_the_others(self):
        self.fetcher.errors[f"{SITE}/2024"] = FetchError("boom")
        del self.fetcher.pages[f"{SITE}/2024"]
        job = Collector()
        job.start_many([(self.a, ["2024", "2025"]), (self.b, ["2025"])])
        job.join(10)
        self.assertEqual([(r["award_id"], r["edition_key"], r["state"]) for r in self.q("SELECT * FROM collections ORDER BY id")],
                         [("demo", "2024", "failed"), ("demo", "2025", "complete"), ("other", "2025", "complete")])
        self.assertEqual(job.snapshot()["state"], "finished")

    def test_an_unexpected_error_in_one_edition_marks_it_failed_and_the_others_go_on(self):
        # Not a page that fails to load (the engine handles those): an error the engine lets through, so the
        # collector's own handling decides. That edition fails; later editions and awards are still collected.
        self.fetcher.errors[f"{SITE}/2024"] = RuntimeError("unexpected")
        del self.fetcher.pages[f"{SITE}/2024"]
        job = Collector()
        job.start_many([(self.a, ["2024", "2025"]), (self.b, ["2025"])])
        job.join(10)
        self.assertEqual([(r["award_id"], r["edition_key"], r["state"]) for r in self.q("SELECT * FROM collections ORDER BY id")],
                         [("demo", "2024", "failed"), ("demo", "2025", "complete"), ("other", "2025", "complete")])
        snap = job.snapshot()
        self.assertEqual((snap["state"], snap["problem"]), ("finished", None))
        self.assertEqual([a["state"] for a in snap["awards"]], ["done", "done"])

    def test_stop_during_the_second_award_keeps_the_first_and_records_no_later_row(self):
        third = other("third", ("2026",))
        self.fetcher = Hang(pages(), hang_on=f"{SITE}/2025")
        job = Collector()
        job.start_many([(self.a, ["2024"]), (other(keys=("2025", "2026")), ["2025", "2026"]), (third, ["2026"])])
        self.assertTrue(self.fetcher.reached.wait(10))
        job.stop()
        job.join(10)
        self.assertEqual([(r["award_id"], r["edition_key"], r["state"]) for r in self.q("SELECT * FROM collections ORDER BY id")],
                         [("demo", "2024", "complete"), ("other", "2025", "stopped")])
        snap = job.snapshot()
        self.assertEqual(snap["state"], "stopped")
        self.assertEqual([x["state"] for x in snap["awards"]], ["done", "stopped", "stopped"])

    def test_checks_refuse_before_anything_is_recorded(self):
        job = Collector()
        solo = make_award(award_id="x", keys=("2024",))
        ibpa = {a.id: a for a in awards.library().awards}["ibpa"]
        many = [(make_award(award_id=f"a{i}", keys=("2024",)), ["2024"]) for i in range(21)]
        cases = [
            ([], "at least one award"), ([(self.a, [])], "at least one edition"),
            ([(self.a, ["2024"]), (self.a, ["2025"])], "twice"), ([(ibpa, ["x"])], "start pages"),
            ([(self.a, ["2024"]), (solo, ["nope"])], "no edition 'nope'"), (many, "At most 20 awards"),
            ([(self.a, ["2024"]), (solo, [])], "at least one edition of"),
        ]
        for requests, text in cases:
            with self.subTest(text=text):
                with self.assertRaisesRegex(CollectError, text):
                    job.start_many(requests)
        self.assertEqual(self.q("SELECT COUNT(*) AS n FROM collections")[0]["n"], 0)
        self.assertFalse(job.busy)
        job.start_many(many[:20])        # twenty is allowed
        job.join(20)
        self.assertEqual(self.q("SELECT COUNT(*) AS n FROM collections")[0]["n"], 20)

    def test_start_many_takes_no_sample_and_a_sample_stays_one_award_and_one_edition(self):
        with self.assertRaises(TypeError):
            Collector().start_many([(self.a, ["2024"])], sample=True)
        job = Collector()
        job.start(self.a, ["2025", "2024"], sample=True)
        job.join(10)
        self.assertEqual([(r["edition_key"], r["sample"]) for r in self.q("SELECT * FROM collections")], [("2025", 1)])

    def test_only_one_job_at_a_time(self):
        self.fetcher = Hang(pages(), hang_on=f"{SITE}/2024")
        job = Collector()
        job.start_many([(self.a, ["2024"])])
        self.assertTrue(self.fetcher.reached.wait(10))
        with self.assertRaisesRegex(CollectError, "already in progress"):
            job.start_many([(self.b, ["2025"])])
        job.stop()
        job.join(10)


class AttemptsTest(Collected, Rows):
    def listed(self, award="demo"):
        return {e["key"]: e for e in {a["id"]: a for a in self.api().list_awards()["awards"]}[award]["editions"]}

    def test_a_complete_then_a_partial_shows_retry_and_keeps_the_complete(self):
        self.row("demo", "2024", "complete", sites=4)
        self.row("demo", "2024", "partial", sites=2, error="12 pages could not be read.")
        edition = self.listed()["2024"]
        self.assertTrue(edition["retry"])
        self.assertEqual(edition["complete"], {"date": "2026-01-01T00:10:00", "sites": 4})
        self.assertEqual((edition["collected_at"], edition["sites"]), ("2026-01-01T00:10:00", 4))   # the 3.1 keys stay
        self.assertEqual((edition["attempt"]["state"], edition["attempt"]["failed_pages"], edition["attempt"]["sites"]), ("partial", 12, 2))
        self.assertEqual(edition["attempt"]["error"], "12 pages could not be read.")

    def test_a_partial_then_a_complete_has_no_retry(self):
        self.row("demo", "2024", "partial", error="1 page could not be read.")
        self.assertTrue(self.listed()["2024"]["retry"])
        self.row("demo", "2024", "complete")
        edition = self.listed()["2024"]
        self.assertFalse(edition["retry"])
        self.assertEqual(edition["attempt"]["state"], "complete")

    def test_failed_and_stopped_attempts_can_be_retried_and_a_never_collected_edition_has_neither(self):
        self.row("demo", "2024", "failed", sites=0)
        self.row("demo", "2025", "stopped", sites=0)
        got = self.listed()
        self.assertTrue(got["2024"]["retry"] and got["2025"]["retry"])
        self.assertIsNone(got["2024"]["complete"])
        self.assertEqual((got["2025"]["complete"], got["2025"]["attempt"]["state"]), (None, "stopped"))
        nothing = self.api().list_awards()["awards"][0]["editions"][0]
        self.assertEqual((nothing["complete"], nothing["attempt"], nothing["retry"]), (None, None, False))

    def test_samples_and_running_collections_never_show(self):
        api = self.api()                    # starting the app marks collections left running as stopped, so this is first
        self.row("demo", "2024", "complete", sample=1)
        self.row("demo", "2025", "partial", sample=1)
        self.row("demo", "2024", "running")
        got = {e["key"]: e for e in {a["id"]: a for a in api.list_awards()["awards"]}["demo"]["editions"]}
        self.assertEqual((got["2024"]["attempt"], got["2024"]["retry"], got["2025"]["attempt"]), (None, False, None))
        self.row("demo", "2024", "complete")
        self.row("demo", "2024", "failed", sample=1)      # a later sample doesn't replace the attempt either
        later = {e["key"]: e for e in {a["id"]: a for a in api.list_awards()["awards"]}["demo"]["editions"]}["2024"]
        self.assertEqual(later["attempt"]["state"], "complete")
        self.assertFalse(later["retry"])


class ReviewIdsTest(DbCase, Rows):
    def test_the_newest_complete_plus_the_partials_after_it(self):
        old = self.row("demo", "2024", "complete")
        mid = self.row("demo", "2024", "partial")             # older than the newest complete: not used
        new = self.row("demo", "2024", "complete")
        later = self.row("demo", "2024", "partial")
        later2 = self.row("demo", "2024", "partial")
        self.assertEqual(awards.review_ids("demo", "2024"), [new, later, later2])
        self.assertNotIn(old, awards.review_ids("demo", "2024"))
        self.assertNotIn(mid, awards.review_ids("demo", "2024"))

    def test_with_no_complete_collection_every_partial_is_used(self):
        a = self.row("demo", "2025", "partial")
        self.row("demo", "2025", "failed")
        b = self.row("demo", "2025", "partial")
        self.assertEqual(awards.review_ids("demo", "2025"), [a, b])

    def test_failed_stopped_running_and_sample_collections_are_not_used(self):
        for state in ("failed", "stopped", "running"):
            self.row("demo", "2026", state)
        self.row("demo", "2026", "complete", sample=1)
        self.assertEqual(awards.review_ids("demo", "2026"), [])
        done = self.row("demo", "2026", "complete")
        self.row("demo", "2026", "failed")
        self.row("demo", "2026", "stopped")
        self.assertEqual(awards.review_ids("demo", "2026"), [done])

    def test_other_editions_and_awards_are_not_mixed_in(self):
        mine = self.row("demo", "2024", "complete")
        self.row("demo", "2025", "complete")
        self.row("other", "2024", "complete")
        self.assertEqual(awards.review_ids("demo", "2024"), [mine])

    def test_a_retry_that_finds_fewer_sites_never_hides_the_ones_found_before(self):
        first = self.row("demo", "2024", "partial", urls=[JANE, SAM, LIN], error="2 pages could not be read.")
        retry = self.row("demo", "2024", "partial", urls=[JANE], error="3 pages could not be read.", start=5)
        ids = awards.review_ids("demo", "2024")
        self.assertEqual(ids, [first, retry])
        plan = plan_from_collections(ids)
        self.assertEqual({s.url for s in plan.sites}, {JANE, SAM, LIN})
        self.assertEqual([s.url for s in plan.sites if len(s.sources) == 2], [JANE])   # found twice: both pages kept


class MultiAwardPlanTest(Collected, Rows):
    def two_awards(self):
        self.save_award(other())
        job = Collector()
        job.start_many([(make_award(keys=("2024", "2025")), ["2024", "2025"]), (other(), ["2025"])])
        job.join(10)
        return [r["id"] for r in self.q("SELECT id FROM collections ORDER BY id")]

    def test_a_site_found_by_two_awards_is_one_site_with_both_sources(self):
        ids = self.two_awards()
        plan = plan_from_collections(ids)
        jane = next(s for s in plan.sites if s.url == JANE)
        self.assertEqual(len([s for s in plan.sites if s.url == JANE]), 1)
        self.assertEqual(jane.awards, [("demo", "2024", f"{SITE}/p1"), ("demo", "2025", f"{SITE}/p3"), ("other", "2025", f"{SITE}/p3")])
        self.assertEqual(jane.sources, [(f"{SITE}/p1", "awards.example.com"), (f"{SITE}/p3", "awards.example.com")])
        run_id = db.create_run(plan.file_name)
        ingest.store_list(plan, run_id)
        rows = self.q("SELECT award_id, edition, source_url FROM run_sources WHERE run_id = ? AND url = ? ORDER BY position",
                      run_id, JANE)
        self.assertEqual([(r["award_id"], r["edition"], r["source_url"]) for r in rows],
                         [("demo", "2024", f"{SITE}/p1"), ("demo", "2025", f"{SITE}/p3"), ("other", "2025", f"{SITE}/p3")])

    def test_the_file_name_joins_the_awards_and_is_cut_with_an_ellipsis(self):
        ids = self.two_awards()
        self.assertEqual(plan_from_collections(ids).file_name, "Demo Awards: Year 2024, Year 2025 + Demo Awards: Year 2025")
        long = make_award(award_id="long", keys=tuple(f"{n}" * 12 for n in range(1, 10)))
        self.save_award(long)
        self.fetcher.pages.update({f"{SITE}/{k}": '<a href="/p1">x</a>' for k in (e.key for e in long.editions)})
        job = Collector()
        job.start_many([(long, [e.key for e in long.editions])])
        job.join(10)
        ids = [r["id"] for r in self.q("SELECT id FROM collections WHERE award_id = 'long' ORDER BY id")]
        cut = plan_from_collections(ids).file_name
        self.assertEqual((len(cut), cut[-1]), (120, "\u2026"))

    def test_a_sample_among_the_ids_is_still_refused(self):
        ids = self.two_awards()
        sample = self.row("demo", "2024", "complete", sample=1, urls=[JANE])
        with self.assertRaisesRegex(ListError, "sample"):
            plan_from_collections(ids + [sample])

    def test_every_other_refusal_stays(self):
        failed = self.row("other", "2025", "failed")
        with self.assertRaisesRegex(ListError, "failed"):
            plan_from_collections([failed])


class ReviewEditionsApiTest(Collected, Rows):
    def test_an_uncollected_edition_is_refused_by_name_and_nothing_is_previewed(self):
        self.row("demo", "2024", "complete", urls=[JANE])
        api = self.api()
        reply = api.review_editions([{"award_id": "demo", "editions": ["2024", "2025"]}])
        self.assertEqual(reply, {"error": "Demo Awards Year 2025 hasn't been collected yet."})
        self.assertIsNone(api._preview)

    def test_two_awards_are_one_review_with_a_source_per_award(self):
        job = Collector()
        self.save_award(other())
        job.start_many([(make_award(keys=("2024", "2025")), ["2024"]), (other(), ["2025"])])
        job.join(10)
        api = self.api()
        preview = api.review_editions([{"award_id": "demo", "editions": ["2024"]}, {"award_id": "other", "editions": ["2025"]}])
        self.assertNotIn("error", preview)
        self.assertEqual([b["award_id"] for b in preview["source"]["awards"]], ["demo", "other"])
        self.assertEqual(preview["total"], 3)
        reply = api.review_editions([{"award_id": "nope", "editions": ["x"]}])
        self.assertIn("error", reply)
        self.assertIn("error", api.review_editions([]))
        self.assertIn("no edition", api.review_editions([{"award_id": "demo", "editions": ["zzz"]}])["error"])

    def test_a_partial_retry_adds_to_the_review(self):
        first = self.row("demo", "2024", "partial", urls=[JANE, SAM], error="1 page could not be read.")
        retry = self.row("demo", "2024", "partial", urls=[JANE], error="2 pages could not be read.")
        preview = self.api().review_editions([{"award_id": "demo", "editions": ["2024"]}])
        self.assertEqual(preview["total"], 2)
        edition = preview["source"]["awards"][0]["editions"][0]
        self.assertEqual((edition["ids"], edition["sites"], edition["state"]), ([first, retry], 2, "partial"))


class CollectManyApiTest(Collected, Rows):
    def test_modes_new_all_and_custom_through_the_api(self):
        api = self.api()
        self.row("demo", "2024", "complete")
        self.save_award(make_award(keys=("2024", "2025", "2026")))
        self.assertEqual(api.collect_many([{"award_id": "demo", "mode": "new"}])["awards"],
                         [{"award_id": "demo", "editions": ["2025", "2026"]}])
        api._collector.join(10)
        self.assertEqual(api.collect_many([{"award_id": "demo", "mode": "custom", "editions": ["2024"]}])["awards"][0]["editions"], ["2024"])
        api._collector.join(10)

    def test_everything_collected_is_refused_with_the_sentence(self):
        for key in ("2024", "2025"):
            self.row("demo", key, "complete")
        reply = self.api().collect_many([{"award_id": "demo", "mode": "new"}])
        self.assertEqual(reply, {"error": "Every edition of Demo Awards has been collected. Choose editions to collect one again."})

    def test_bad_requests_and_the_one_job_slot(self):
        api = self.api()
        self.assertIn("error", api.collect_many([]))
        self.assertIn("no longer in the library", api.collect_many([{"award_id": "nope", "mode": "all"}])["error"])
        self.assertIn("error", api.collect_many([{"award_id": "demo", "mode": "custom", "editions": "2024"}]))
        self.assertIn("error", api.collect_many([{"award_id": "demo", "mode": "custom", "editions": ["zz"]}]))
        self.assertIn("twice", api.collect_many([{"award_id": "demo", "mode": "all"}, {"award_id": "demo", "mode": "all"}])["error"])
        with patch.object(type(api._run), "busy", new_callable=PropertyMock, return_value=True):
            self.assertIn("run is in progress", api.collect_many([{"award_id": "demo", "mode": "all"}])["error"])
        with patch.object(type(api._discoverer), "busy", new_callable=PropertyMock, return_value=True):
            self.assertIn("An award is being added", api.collect_many([{"award_id": "demo", "mode": "all"}])["error"])
        self.fetcher = Hang(pages(), hang_on=f"{SITE}/2024")
        self.assertTrue(api.collect_many([{"award_id": "demo", "mode": "all"}])["started"])
        self.assertTrue(self.fetcher.reached.wait(10))
        self.assertIn("already in progress", api.collect_many([{"award_id": "demo", "mode": "all"}])["error"])
        api._collector.stop()
        api._collector.join(10)
