"""Correcting a discovered sample through the Discoverer and the Api. Offline; Claude is never asked."""

import json
import threading
import unittest
from unittest.mock import patch

from author_crawler import analyze, awards, db, discovering
from author_crawler.discovering import DiscoverError, Discoverer
from author_crawler.scrapers import discover as dsc
from tests import sites
from tests.fakes import FakeFetcher, create_of, fake_anthropic
from tests.unit.test_discovering import BYLINE, Case, Hang, right_picks, wait_for
from tests.unit.test_discovering_api import DiscoveryApi
from tests.unit.test_relabel import SHARED, book_site, book_url, BOOKS


class Corrected(Case):
    """A discovery of the byline site that the user answered, leaving a result that can be corrected."""

    def setUp(self):
        super().setUp()
        self.site = BYLINE
        self.start()
        q = self.question()
        self.job.answer(q["id"], {"picks": right_picks(q)})
        self.snap = self.finish()
        self.assertTrue(self.snap["result"]["recipe_ready"])
        self.token = self.snap["token"]

    def pages(self):
        return {p["page"]: p for p in self.snap["result"]["pages"]}

    def current_labels(self):
        return {page: p["current"] for page, p in self.pages().items() if p["current"]}

    def check(self, labels, token=None):
        self.job.check(token or self.snap["token"], labels)
        self.snap = self.finish()
        return self.snap

    def candidate(self, page, text_has=None, books=True):
        links = self.pages()[page]["links"]
        return next(l["url"] for l in links if ("-books.test" in l["url"]) == books)


class TestThePagesAndTheSessionLabels(Corrected):
    def test_the_result_carries_the_sample_pages_with_their_candidates(self):
        result = self.snap["result"]
        self.assertEqual(result["per_page"], "one")
        self.assertTrue(result["pages"])
        for entry in result["pages"]:
            self.assertEqual(set(entry), {"page", "title", "current", "links"})
            self.assertEqual(entry["current"], self.candidate(entry["page"]))
            self.assertTrue(any(l["url"] == entry["current"] for l in entry["links"]))
            self.assertTrue(len(entry["links"]) >= 2)
        self.assertLessEqual(len(result["pages"]), 30)
        self.assertEqual({r["page"] for r in result["sample"]["rows"]}, set(self.pages()))
        self.assertTrue(self.snap["token"])

    def test_the_users_answers_to_the_extract_question_are_session_labels(self):
        labels = self.job._labels
        self.assertEqual(len(labels), len(self.snap["result"]["pages"]) if len(self.pages()) <= 5 else len(labels))
        self.assertTrue(all(v["value"] and "-books.test" in v["value"] for v in labels.values()))
        self.assertEqual(self.snap["result"]["labels_used"], len(labels))
        self.assertEqual(self.claude_calls(), 0)


class TestChecking(Corrected):
    def test_unchanged_rows_check_ready_with_a_new_token_and_no_changes(self):
        snap = self.check(self.current_labels())
        result = snap["result"]
        self.assertTrue(result["recipe_ready"], snap["check"])
        self.assertNotEqual(snap["token"], self.token)
        self.assertEqual({c["status"] for c in result["changes"]}, {"unchanged"})
        self.assertEqual(result["rule"], self.snap["result"]["rule"])
        self.assertEqual(result["findings"][-1]["step"], "Your corrections")
        n = len(self.job._labels)
        self.assertEqual(result["findings"][-1]["evidence"],
                         f"checked on {n} labelled pages ({n} with the author's website, 0 with none)")
        self.assertEqual(self.claude_calls(), 0)
        self.assertIn("Trying the corrected rule on a sample ...", snap["progress"])

    def test_the_old_token_is_refused_after_a_check_and_the_new_one_works(self):
        old = self.token
        self.check(self.current_labels())
        with self.assertRaisesRegex(DiscoverError, "no longer current"):
            self.job.check(old, self.current_labels())
        with self.assertRaisesRegex(DiscoverError, "nothing to save"):
            discovering.save_discovered(self.job.pending, old)

    def test_a_none_label_is_a_label(self):
        page = next(iter(self.pages()))
        labels = {**self.current_labels(), page: None}
        snap = self.check(labels)
        # the rule that takes the author's link elsewhere would also take it here, so no rule fits and the page is named
        self.assertEqual([c["page"] for c in snap["check"]["conflicts"]], [page])
        self.assertEqual(snap["token"], self.token)                      # the previous result stays
        self.assertEqual(self.job.snapshot()["result"]["rule"], self.snap["result"]["rule"])
        self.assertEqual(self.job._labels[dsc.page_key(page)]["value"], None)   # and the label is kept for next time

    def test_a_correction_to_the_publisher_stops_and_names_the_page(self):
        page = next(iter(self.pages()))
        labels = {**self.current_labels(), page: self.candidate(page, books=False)}
        snap = self.check(labels)
        self.assertEqual(snap["check"]["conflicts"][0]["page"], page)
        self.assertIn("doesn't fit your other choices", snap["check"]["conflicts"][0]["problem"])
        self.assertEqual(snap["token"], self.token)
        self.assertEqual(snap["check"]["labels_used"], len(self.job._labels))

    def test_only_the_corrections_are_enough_because_unchanged_rows_count_too(self):
        page = next(iter(self.pages()))
        publisher = self.candidate(page, books=False)
        snap = self.check({page: publisher})          # nothing else sent: the others are still approved
        self.assertIsNotNone(snap["check"], "unchanged rows must be labels even when the caller sends only the correction")
        self.assertEqual(snap["check"]["conflicts"][0]["page"], page)
        merged = self.job._validated(self.job.pending, {page: publisher}, {})
        self.assertEqual(len(merged), len(self.pages()))

    def test_labels_accumulate_across_rounds(self):
        first = next(iter(self.pages()))
        self.check({first: self.candidate(first)})
        keys_after_first = set(self.job._labels)
        second = list(self.pages())[1]
        snap = self.check({second: self.candidate(second)})
        self.assertTrue(keys_after_first <= set(self.job._labels))
        self.assertTrue(snap["result"]["recipe_ready"])
        self.assertGreaterEqual(snap["result"]["labels_used"], len(keys_after_first))

    def test_every_check_asks_claude_nothing(self):
        self.check(self.current_labels())
        self.assertEqual(self.claude_calls(), 0)


class TestValidation(Corrected):
    def test_a_link_that_is_not_a_candidate_is_refused_and_nothing_starts(self):
        page = next(iter(self.pages()))
        before = dict(self.job._labels)
        for bad in ("https://not-offered.test/", 5, "", {"x": 1}):
            with self.assertRaises(DiscoverError, msg=bad):
                self.job.check(self.token, {**self.current_labels(), page: bad})
        self.assertFalse(self.job.busy)
        self.assertEqual(self.job._labels, before)
        self.assertEqual(create_of(self.client).await_count, 0)

    def test_a_page_that_is_not_in_the_session_is_refused(self):
        with self.assertRaisesRegex(DiscoverError, "not part of this result"):
            self.job.check(self.token, {"https://award.test/elsewhere/": None})
        with self.assertRaises(DiscoverError):
            self.job.check(self.token, {})
        with self.assertRaises(DiscoverError):
            self.job.check(self.token, None)

    def test_one_bad_label_refuses_the_whole_call(self):
        pages = list(self.pages())
        labels = {pages[0]: None, pages[1]: "https://not-offered.test/"}
        with self.assertRaises(DiscoverError):
            self.job.check(self.token, labels)
        self.assertNotIn(dsc.page_key(pages[0]), {k for k, v in self.job._labels.items() if v["value"] is None})

    def test_links_match_by_page_key(self):
        page = next(iter(self.pages()))
        url = self.candidate(page)
        merged = self.job._validated(self.job.pending, {page: url.replace("https://", "http://").rstrip("/") }, {})
        self.assertEqual(merged[dsc.page_key(page)]["value"], url)

    def test_a_stale_token_is_refused(self):
        with self.assertRaisesRegex(DiscoverError, "no longer current"):
            self.job.check("stale", self.current_labels())


class TestStopAndTheOneJobSlot(Corrected):
    def test_stop_keeps_the_previous_result_token_and_labels(self):
        page = next(iter(self.pages()))
        before_labels = {k: dict(v) for k, v in self.job._labels.items()}
        self.fetcher = Hang(self.site.pages, hang_on=page)
        self.job.check(self.token, {**self.current_labels(), page: self.candidate(page)})
        self.assertTrue(self.fetcher.reached.wait(10))
        self.job.stop()
        snap = self.finish()
        self.assertEqual((snap["state"], snap["token"]), ("finished", self.token))
        self.assertEqual(snap["result"]["rule"], self.snap["result"]["rule"])
        self.assertIn("earlier result is kept", snap["notice"])
        self.assertEqual(self.job._labels, before_labels)
        self.assertIsNone(snap["check"])
        self.assertTrue(self.fetcher.closed)

    def test_one_job_at_a_time(self):
        page = next(iter(self.pages()))
        self.fetcher = Hang(self.site.pages, hang_on=page)
        self.job.check(self.token, self.current_labels())
        self.assertTrue(self.fetcher.reached.wait(10))
        with self.assertRaisesRegex(DiscoverError, "running already"):
            self.job.check(self.token, self.current_labels())
        with self.assertRaises(DiscoverError):
            self.start()
        self.job.stop()
        self.finish()

    def test_approve_after_a_check_saves_the_corrected_rule_and_no_labels(self):
        snap = self.check(self.current_labels())
        award = discovering.save_discovered(self.job.pending, snap["token"])
        text = (self.tmp / "awards" / f"{award.id}.award.json").read_text()
        data = json.loads(text)
        self.assertEqual(data["recipe"]["extract"]["rule"], snap_rule(self.job.pending))
        for word in ("label", "labels", "discovery"):
            self.assertNotIn(f'"{word}"', text)
        self.assertNotIn("not-offered", text)


def snap_rule(pending):
    return pending["recipe"]["extract"]["rule"]


class TestApiRefusals(DiscoveryApi):
    def test_a_malformed_address_in_labels_is_a_refusal_and_nothing_starts(self):
        self.site = BYLINE
        self.api_.start_discovery("Demo", self.site.start)
        from tests.unit.test_discovering import right_picks as picks
        q = wait_for(lambda: self.api_.get_discovery()["question"], "question")
        self.api_.answer_discovery(q["id"], {"picks": picks(q)})
        snap = self.finish()
        page = snap["result"]["pages"][0]["page"]
        for labels in ({"http://[bad": None}, {page: "http://[bad"}):
            reply = self.api_.correct_discovery(snap["token"], labels)
            self.assertIn("error", reply)
            self.assertNotIn("bridge", reply)
            self.assertFalse(self.api_.get_discovery()["busy"])
        self.assertEqual(self.api_.get_discovery()["token"], snap["token"])


class TestApi(DiscoveryApi):
    def setUp(self):
        super().setUp()
        self.site = BYLINE
        self.api_.start_discovery("Demo", self.site.start)
        q = wait_for(lambda: self.api_.get_discovery()["question"], "question")
        self.api_.answer_discovery(q["id"], {"picks": right_picks(q)})
        self.snap = self.finish()
        self.token = self.snap["token"]
        self.pages = {p["page"]: p for p in self.snap["result"]["pages"]}

    def current(self):
        return {page: p["current"] for page, p in self.pages.items()}

    def test_correct_discovery_runs_a_check_and_gives_a_new_token(self):
        self.assertEqual(self.api_.correct_discovery(self.token, self.current()), {"started": True})
        self.api_._discoverer.join(15)
        snap = self.api_.get_discovery()
        self.assertNotEqual(snap["token"], self.token)
        self.assertTrue(snap["result"]["recipe_ready"])
        self.assertEqual(self.api_.correct_discovery(self.token, self.current())["error"],
                         "That result is no longer current. Start the correction from the latest result.")
        self.assertEqual(create_of(self.client).await_count, 0)
        self.assertEqual(self.api_.save_discovered(snap["token"])["saved"], True)

    def test_a_bad_label_is_a_plain_error_and_starts_nothing(self):
        page = next(iter(self.pages))
        reply = self.api_.correct_discovery(self.token, {page: "https://not-offered.test/"})
        self.assertIn("not one of the links offered", reply["error"])
        self.assertFalse(self.api_.get_discovery()["busy"])
        self.assertIn("not part of this result", self.api_.correct_discovery(self.token, {"https://x.test/": None})["error"])

    def test_it_is_a_job_that_waits_for_the_browser_and_an_idle_app(self):
        gate = threading.Event()
        api = self.api(ready=False, install=lambda progress: gate.wait(5))
        api._startup()
        self.addCleanup(gate.set)
        self.assertIn("getting ready", api.correct_discovery("x", {})["error"])
        from unittest.mock import PropertyMock
        with patch.object(type(self.api_._run), "busy", new_callable=PropertyMock, return_value=True):
            self.assertIn("run is in progress", self.api_.correct_discovery(self.token, self.current())["error"])
        self.fetcher = Hang(self.site.pages, hang_on=next(iter(self.pages)))
        self.assertTrue(self.api_.correct_discovery(self.token, self.current())["started"])
        self.assertTrue(self.fetcher.reached.wait(10))
        (self.tmp / "list.csv").write_text("url\nhttps://a.example.com\n")
        self.assertIn("An award is being added", self.api_.start(str(self.tmp / "list.csv"))["error"])
        self.assertIn("error", self.api_.save_discovered(self.token))
        self.assertEqual(self.api_.stop_discovery()["state"], "stopping")
        self.api_._discoverer.join(10)


class TestChanges(unittest.TestCase):
    def test_each_page_is_new_changed_removed_or_unchanged(self):
        before = [("https://a.test/", "https://p.test/1"), ("https://b.test/", "https://p.test/2"), ("https://c.test/", "https://p.test/3")]
        after = [("https://a.test/", "https://p.test/1"), ("https://z.test/", "https://p.test/2"), ("https://d.test/", "https://p.test/4")]
        got = {(c["page"], c["status"]): (c["old"], c["new"]) for c in discovering.compute_changes(before, after, False)}
        self.assertEqual(got, {
            ("https://p.test/1", "unchanged"): ("https://a.test/", "https://a.test/"),
            ("https://p.test/2", "changed"): ("https://b.test/", "https://z.test/"),
            ("https://p.test/4", "new"): (None, "https://d.test/"),
            ("https://p.test/3", "removed"): ("https://c.test/", None)})

    def test_for_listings_a_row_is_a_page_and_author_pair(self):
        before = [("https://a.test/", "https://p.test/"), ("https://b.test/", "https://p.test/")]
        after = [("https://a.test/", "https://p.test/"), ("https://c.test/", "https://p.test/")]
        statuses = sorted((c["status"], c["old"] or c["new"]) for c in discovering.compute_changes(before, after, True))
        self.assertEqual(statuses, [("new", "https://c.test/"), ("removed", "https://b.test/"), ("unchanged", "https://a.test/")])


def pending_of(pages, per_page="one"):
    return {"pages": pages, "per_page": per_page}


def entry(page, links, current=None):
    return {"page": page, "title": "T", "current": current, "links": [{"url": u, "text": "", "label": "", "context": ""} for u in links]}


class TestShapes(unittest.TestCase):
    A, B = "https://award.test/book/a/", "https://award.test/book/b/"

    def test_a_session_label_of_the_wrong_shape_is_ignored_then_overwritten_never_a_crash(self):
        many = pending_of([entry(self.A, ["https://x.test/", "https://y.test/"])], "many")
        for bad in ("https://x.test/", None):
            session = {dsc.page_key(self.A): {"page": self.A, "value": bad}}
            merged = Discoverer._validated(many, {self.A: {"https://x.test/": False}}, session)
            self.assertEqual(merged[dsc.page_key(self.A)]["value"], {"https://x.test/": False, "https://y.test/": True})
            # and when the caller sends nothing for that page: the old shape is gone, the rows count as approved
            merged = Discoverer._validated(pending_of([entry(self.A, ["https://x.test/"]), entry(self.B, ["https://y.test/"])], "many"),
                                           {self.B: {"https://y.test/": True}}, session)
            self.assertEqual(merged[dsc.page_key(self.A)]["value"], {"https://x.test/": True})
        one = pending_of([entry(self.A, ["https://x.test/", "https://y.test/"], "https://x.test/")])
        session = {dsc.page_key(self.A): {"page": self.A, "value": {"https://x.test/": True}}}
        merged = Discoverer._validated(one, {self.A: "https://y.test/"}, session)
        self.assertEqual(merged[dsc.page_key(self.A)]["value"], "https://y.test/")
        merged = Discoverer._validated(one, {self.A: None}, session)
        self.assertIsNone(merged[dsc.page_key(self.A)]["value"])
        unlabelled = Discoverer._validated(pending_of([entry(self.A, ["https://x.test/"], "https://x.test/"), entry(self.B, ["https://x.test/"])]),
                                           {self.B: None}, session)
        self.assertEqual(unlabelled[dsc.page_key(self.A)]["value"], "https://x.test/")

    def test_a_malformed_address_is_a_refusal_not_a_crash(self):
        one = pending_of([entry(self.A, ["https://x.test/"], "https://x.test/")])
        for labels in ({"http://[bad": None}, {self.A: "http://[bad"}):
            with self.assertRaises(DiscoverError):
                Discoverer._validated(one, labels, {})
        many = pending_of([entry(self.A, ["https://x.test/"])], "many")
        with self.assertRaises(DiscoverError):
            Discoverer._validated(many, {self.A: {"http://[bad": True}}, {})


class TestAnAuthorOnEveryPage(Case):
    """The same author on every sampled detail page: chrome by the sample-wide rule, yet each row can be sent back."""

    def test_unchanged_rows_plus_a_correction_elsewhere_are_accepted_and_checked(self):
        from author_crawler.scrapers.engine import run_recipe
        from author_crawler.scrapers.recipe import load_recipe
        from tests.unit.test_relabel import SHARED as TEXT, recipe_dict
        import asyncio
        shared = "https://series-author.test/"
        pages = sites.static_pages()
        pages[BOOKS] = sites.page("Books", "<h1>Books</h1>" + sites.cards([sites.NAMES[i] for i in range(5)]))
        for i in range(5):
            pages[book_url(i)] = sites.page(sites.title_of(i), (
                f'<div class="entry"><h1>{sites.title_of(i)}</h1><p class="byline"><a href="{shared}">{TEXT}</a></p>'
                f'<p class="imprint"><a href="{sites.publisher_site(i)}">Publisher</a></p></div>'))
        self.site = sites.Site(pages, BOOKS, {shared})
        cache = dsc.CachingFetcher(FakeFetcher(pages), dsc.FetchBudget(100))
        recipe = recipe_dict({"type": "link_text", "text": TEXT.lower()})
        result = asyncio.run(run_recipe(load_recipe(recipe), cache, sample=5, progress=lambda l: None))
        entries = asyncio.run(dsc.sample_pages(recipe, result, cache, "award.test"))
        self.assertEqual(len(entries), 5)
        self.job._pending = {"token": "t", "recipe": recipe, "pages": entries, "per_page": "one", "findings": [],
                             "pairs": list(result.pairs), "award_id": "series", "name": "S", "url": BOOKS, "ready": True,
                             "tokens": (0, 0), "usd": 0.0}
        self.job._state.update(state="finished", result={}, token="t")
        labels = {e["page"]: e["current"] for e in entries}                       # every row unchanged ...
        one = entries[0]
        labels[one["page"]] = next(l["url"] for l in one["links"] if l["url"] != shared)   # ... and one correction
        self.job.check("t", labels)                       # accepted: not refused for a link the page never offered
        snap = self.finish()
        self.assertEqual(snap["state"], "finished")
        self.assertTrue(snap["check"] or snap["result"])
        self.assertEqual(self.claude_calls(), 0)
