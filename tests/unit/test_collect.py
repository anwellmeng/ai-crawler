"""Collecting from an award: the collector, input awards, history. Offline: a FakeFetcher serves the site."""

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import awards, collect, db
from author_crawler.awards import load_award
from author_crawler.collect import CollectError, Collector, add_start_pages
from author_crawler.scrapers import engine
from author_crawler.scrapers.fetch import FetchError
from author_crawler.scrapers.recipe import load_recipe
from tests.fakes import FakeFetcher

SITE = "https://awards.example.com"
JANE, SAM, LIN = "https://jane-doe-books.test/", "https://sam-roe.test/", "https://lin-park.test/"


def pages():
    """Three editions. Jane is on 2024/p1 and 2025/p3: one author, two pages."""
    def listing(*slugs):
        return "".join(f'<a href="/{s}">x</a>' for s in slugs)

    def detail(url):
        return f'<a href="{url}">website</a>'
    return {
        f"{SITE}/2024": listing("p1", "p2"), f"{SITE}/p1": detail(JANE), f"{SITE}/p2": detail(SAM),
        f"{SITE}/2025": listing("p3", "p4"), f"{SITE}/p3": detail(JANE), f"{SITE}/p4": detail(LIN),
        f"{SITE}/2026": listing("p5"), f"{SITE}/p5": detail("https://ed-sparrow-books.test/"),
    }


def make_award(fetcher="requests", keys=("2024", "2025"), award_id="demo"):
    data = {"format": "author-crawler-award", "version": 1, "id": award_id, "name": "Demo Awards", "site": SITE,
            "editions": [{"key": k, "label": f"Year {k}", "urls": [f"{SITE}/{k}"]} for k in keys],
            "recipe": {"name": "demo", "site": SITE, "fetcher": fetcher, "concurrency": 1,
                       "seeds": {"urls": [f"{SITE}/{k}" for k in keys]},
                       "layers": [{"follow": {"type": "url", "url_regex": "/p\\d"}}],
                       "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "website"}}}}
    return load_award(data)


class Hang(FakeFetcher):
    """A fetcher that never answers for one URL, and says when it was asked."""

    def __init__(self, pages, hang_on):
        super().__init__(pages)
        self.hang_on = hang_on
        self.reached = threading.Event()

    async def fetch(self, url):
        if url == self.hang_on:
            self.reached.set()
            await asyncio.Event().wait()
        return await super().fetch(url)


class DbCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        p = patch.object(db, "DB_PATH", self.tmp / "x.db")
        p.start()
        self.addCleanup(p.stop)
        db.init_db()
        self.fetcher = FakeFetcher(pages())
        for patcher in (patch.object(engine, "make_fetcher", side_effect=lambda *a: self.fetcher),
                        patch.object(awards, "local_dir", lambda: self.tmp / "awards")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def collect(self, award, keys, sample=False):
        collector = Collector()
        collector.start(award, keys, sample=sample)
        collector.join(10)
        self.assertFalse(collector.busy)
        return collector.snapshot()

    def states(self):
        return [(r["edition_key"], r["state"], r["sites"], r["sample"])
                for r in self.q("SELECT * FROM collections ORDER BY id")]


class EngineTest(unittest.TestCase):
    def run_engine(self, extra=None):
        fetcher = FakeFetcher(pages() | (extra or {}))
        return asyncio.run(engine.run_recipe(make_award().recipe, fetcher, progress=lambda line: None))

    def test_one_author_on_two_pages_is_one_row_and_two_pairs(self):
        result = self.run_engine()
        self.assertEqual([r for r in result.rows if r[0] == JANE], [(JANE, f"{SITE}/p1")])
        self.assertEqual([p for p in result.pairs if p[0] == JANE], [(JANE, f"{SITE}/p1"), (JANE, f"{SITE}/p3")])
        self.assertEqual(len(result.rows), 3)    # jane, sam, lin
        self.assertEqual(len(result.pairs), 4)   # jane twice

    def test_pairs_are_deduplicated_by_page_key_in_extract_order(self):
        extra = {f"{SITE}/2024": '<a href="/p1">x</a><a href="/p1/">x</a><a href="/p2">x</a>'}
        result = self.run_engine(extra)
        self.assertEqual(len(result.pairs), len(set((a.rstrip("/"), s.rstrip("/")) for a, s in result.pairs)))

    def test_publisher_links_dropped_by_the_engine_are_not_pairs(self):
        data = {"name": "pub", "site": SITE, "concurrency": 1, "seeds": {"urls": [f"{SITE}/books"]},
                "layers": [{"follow": {"type": "url", "url_regex": "/b\\d"}}],
                "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "website"},
                            "skip_publishers": {"authors": "a.by"}}}
        books = [("Jane Doe", "https://janedoe.test/"), ("Sam Roe", "https://bigpublisher.test/sam"),
                 ("Ann Poe", "https://bigpublisher.test/ann")]
        site = {f"{SITE}/books": "".join(f'<a href="/b{i}">x</a>' for i in range(3))}
        for i, (name, link) in enumerate(books):
            site[f"{SITE}/b{i}"] = f'<a class="by" href="/x">{name}</a><a href="{link}">Website</a>'
        result = asyncio.run(engine.run_recipe(load_recipe(data), FakeFetcher(site), progress=lambda line: None))
        self.assertEqual(len(result.publishers), 2)
        self.assertEqual(result.pairs, [("https://janedoe.test/", f"{SITE}/b0")])
        self.assertEqual(result.rows, result.pairs)


class CollectorTest(DbCase):
    def test_two_editions_both_complete(self):
        snap = self.collect(make_award(), ["2024", "2025"])
        self.assertEqual(snap["state"], "finished")
        self.assertEqual(self.states(), [("2024", "complete", 2, 0), ("2025", "complete", 2, 0)])
        self.assertEqual([(e["key"], e["state"], e["sites"]) for e in snap["editions"]],
                         [("2024", "complete", 2), ("2025", "complete", 2)])
        rows = self.q("SELECT c.edition_key AS e, s.url, s.source_url, s.position FROM collection_sites s "
                      "JOIN collections c ON c.id = s.collection_id ORDER BY c.id, s.position")
        self.assertEqual([(r["e"], r["url"], r["source_url"]) for r in rows], [
            ("2024", JANE, f"{SITE}/p1"), ("2024", SAM, f"{SITE}/p2"),
            ("2025", JANE, f"{SITE}/p3"), ("2025", LIN, f"{SITE}/p4")])
        self.assertTrue(all(r["finished_at"] and r["started_at"] for r in self.q("SELECT * FROM collections")))
        self.assertEqual(len({r["job"] for r in self.q("SELECT job FROM collections")}), 1)

    def test_an_edition_with_a_failed_page_is_partial(self):
        del self.fetcher.pages[f"{SITE}/p2"]
        snap = self.collect(make_award(), ["2024", "2025"])
        self.assertEqual(self.states(), [("2024", "partial", 1, 0), ("2025", "complete", 2, 0)])
        self.assertEqual(snap["editions"][0]["failed_pages"], 1)
        self.assertIn("1 page could not be read", self.q("SELECT error FROM collections")[0]["error"])

    def test_an_empty_edition_is_failed_not_complete(self):
        self.fetcher.pages[f"{SITE}/2025"] = "<p>nothing yet</p>"
        self.collect(make_award(), ["2024", "2025"])
        self.assertEqual(self.states(), [("2024", "complete", 2, 0), ("2025", "failed", 0, 0)])
        self.assertEqual(self.q("SELECT error FROM collections WHERE edition_key = '2025'")[0]["error"], collect.NO_SITES)
        self.assertEqual(awards.history(["demo"])["demo"].keys(), {"2024"})   # a failure is never "collected"

    def test_an_exception_fails_that_edition_and_the_next_still_runs(self):
        self.fetcher.errors[f"{SITE}/2024"] = FetchError("boom")
        self.fetcher.pages.pop(f"{SITE}/2024")
        self.collect(make_award(), ["2024", "2025"])
        self.assertEqual(self.states(), [("2024", "failed", 0, 0), ("2025", "complete", 2, 0)])

    def test_stop_mid_edition_keeps_earlier_ones_and_starts_no_later_one(self):
        self.fetcher = Hang(pages(), hang_on=f"{SITE}/2025")
        collector = Collector()
        collector.start(make_award(keys=("2024", "2025", "2026")), ["2024", "2025", "2026"])
        self.assertTrue(self.fetcher.reached.wait(10))
        self.assertEqual(collector.snapshot()["current"], "2025")
        collector.stop()
        collector.join(10)
        self.assertFalse(collector.busy)
        self.assertEqual(self.states(), [("2024", "complete", 2, 0), ("2025", "stopped", 0, 0)])
        snap = collector.snapshot()
        self.assertEqual(snap["state"], "stopped")
        self.assertEqual([e["state"] for e in snap["editions"]], ["complete", "stopped", "waiting"])
        self.assertEqual(self.q("SELECT COUNT(*) AS n FROM collections WHERE state = 'running'")[0]["n"], 0)

    def test_a_sample_is_marked_and_history_never_counts_it(self):
        snap = self.collect(make_award(), ["2025", "2024"], sample=True)
        self.assertEqual(self.states(), [("2025", "complete", 2, 1)])   # the first chosen, only
        self.assertEqual(awards.history(["demo"]), {})
        self.assertEqual({p["url"] for p in snap["pairs"]}, {JANE, LIN})
        self.collect(make_award(), ["2025"])
        self.assertEqual(list(awards.history(["demo"])["demo"]), ["2025"])

    def test_the_recipe_runs_with_the_editions_pages_as_its_seeds(self):
        self.collect(make_award(), ["2025"])
        self.assertNotIn(f"{SITE}/2024", self.fetcher.fetched)
        self.assertIn(f"{SITE}/2025", self.fetcher.fetched)

    def test_refusals(self):
        collector = Collector()
        with self.assertRaisesRegex(CollectError, "at least one edition"):
            collector.start(make_award(), [])
        with self.assertRaisesRegex(CollectError, "no edition 'nope'"):
            collector.start(make_award(), ["nope"])
        builtin = {a.id: a for a in awards.library().awards}["ibpa"]
        with self.assertRaisesRegex(CollectError, "start pages"):
            collector.start(builtin, ["x"])

    def test_one_collection_at_a_time(self):
        self.fetcher = Hang(pages(), hang_on=f"{SITE}/2024")
        collector = Collector()
        collector.start(make_award(), ["2024"])
        self.assertTrue(self.fetcher.reached.wait(10))
        with self.assertRaisesRegex(CollectError, "already in progress"):
            collector.start(make_award(), ["2025"])
        collector.stop()
        collector.join(10)

    def test_a_collection_that_breaks_reports_a_problem_never_a_top_level_error(self):
        with patch.object(Collector, "_begin", side_effect=RuntimeError("disk full")):
            snap = self.collect(make_award(), ["2024"])
        self.assertEqual((snap["state"], snap["problem"]), ("failed", collect.BROKEN))
        self.assertNotIn("error", snap)        # the page reads a top-level "error" as "the call failed"

    def test_orphaned_running_collections_become_stopped(self):
        with db.get_conn() as conn:
            conn.execute("INSERT INTO collections (award_id, edition_key, started_at, state) "
                         "VALUES ('demo', '2024', '2026-01-01T00:00:00', 'running')")
            conn.execute("INSERT INTO collections (award_id, edition_key, state) VALUES ('demo', '2025', 'complete')")
        self.assertEqual(db.stop_orphaned_collections(), 1)
        self.assertEqual([r["state"] for r in self.q("SELECT state FROM collections ORDER BY id")], ["stopped", "complete"])
        self.assertTrue(self.q("SELECT finished_at FROM collections WHERE id = 1")[0]["finished_at"])

    def test_past_collections_group_by_one_click(self):
        self.collect(make_award(), ["2024", "2025"])
        self.collect(make_award(), ["2025"], sample=True)
        groups = collect.past_collections("demo")
        self.assertEqual([(g["sample"], len(g["editions"])) for g in groups], [(True, 1), (False, 2)])
        self.assertEqual(groups[1]["sites"], 3)           # jane counted once
        self.assertEqual(len(groups[1]["reviewable"]), 2)
        self.assertEqual(groups[0]["reviewable"], [])     # a sample is never reviewable
        self.assertEqual(groups[1]["editions"][0]["label"], "2024")   # not in the library: the key


class InputAwardTest(DbCase):
    def award(self):
        return {a.id: a for a in awards.library().awards}["ibpa"]

    def test_pages_off_the_site_are_refused_with_the_line_number_and_nothing_is_saved(self):
        text = "https://ibpabookaward.org/a\n\nhttps://evil.test/b\n"
        with self.assertRaisesRegex(CollectError, r"^Line 3: .*not on the award's site"):
            add_start_pages(self.award(), text)
        with self.assertRaisesRegex(CollectError, r"^Line 2: not a web address"):
            add_start_pages(self.award(), "https://ibpabookaward.org/a\nibpabookaward.org/b")
        self.assertFalse((self.tmp / "awards").exists())
        with self.assertRaisesRegex(CollectError, "at least one"):
            add_start_pages(self.award(), " \n")

    def test_accepted_pages_become_a_local_copy_with_stable_keys_and_merge(self):
        built_in = self.award()
        first = add_start_pages(self.award(), "https://ibpabookaward.org/a\nhttps://www.ibpabookaward.org/a/\n"
                                              "https://ibpabookaward.org/b")
        self.assertEqual(len(first.editions), 2)     # the repeat (by page_key) is dropped
        self.assertEqual(first.editions[0].label, "ibpabookaward.org/a")
        self.assertRegex(first.editions[0].key, r"^p[0-9a-f]{10}$")
        listed = {a.id: a for a in awards.library().awards}["ibpa"]
        self.assertEqual((listed.origin, [e.key for e in listed.editions]), ("local copy", [e.key for e in first.editions]))
        self.assertFalse(listed.needs_start_pages)
        self.assertEqual(listed.based_on, awards.fingerprint(built_in))
        self.assertFalse(listed.built_in_changed)
        second = add_start_pages(listed, "https://ibpabookaward.org/b\nhttps://ibpabookaward.org/c")
        self.assertEqual([e.key for e in second.editions[:2]], [e.key for e in first.editions])
        self.assertEqual(len(second.editions), 3)
        self.assertEqual(len(list((self.tmp / "awards").iterdir())), 1)

    def test_a_collection_runs_on_a_saved_start_page(self):
        data = awards.award_to_dict(make_award(award_id="typed"))
        del data["editions"]
        data["recipe"]["seeds"] = {"input": True}
        page = f"{SITE}/2024"
        saved = add_start_pages(load_award(data), page)
        award = {a.id: a for a in awards.library().awards}["typed"]
        self.assertEqual(award.origin, "yours")
        snap = self.collect(award, [saved.editions[0].key])
        self.assertEqual(snap["state"], "finished")
        self.assertEqual(self.states()[0][1], "complete")

    def test_only_an_input_award_takes_start_pages(self):
        with self.assertRaisesRegex(CollectError, "has its own pages"):
            add_start_pages(make_award(), f"{SITE}/x")
