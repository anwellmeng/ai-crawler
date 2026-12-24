"""Adding an award from the window: the job, who labels, the cost, saving. Offline: fake award sites and a fake Claude."""

import asyncio
import json
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from author_crawler import analyze, awards, config, db, discovering
from author_crawler.awards import load_award
from author_crawler.discovering import DiscoverError, Discoverer
from author_crawler.scrapers import discover as dsc
from author_crawler.scrapers import discover_llm
from tests import sites
from tests.fakes import FakeFetcher, create_of, fake_anthropic, status_error
from tests.unit.test_discover_llm import choose_link, label_authors

PAGED = sites.paged_site()
BYLINE = sites.byline_site()
HOME = f"{sites.HOST}/"


def home_site():
    pages = dict(PAGED.pages)
    pages[HOME] = sites.page("Award", '<h1>The Award</h1><p>Welcome. <a href="/books/">Browse the books</a></p>')
    return sites.Site(pages, HOME, PAGED.authors)


def right_picks(question):
    """The index of the author's own link on every page of an extract question."""
    return {p["page"]: next(i for i, l in enumerate(p["links"]) if "-books.test" in l["url"]) for p in question["pages"]}


def wait_for(check, what="", timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        got = check()
        if got:
            return got
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


class Hang(FakeFetcher):
    def __init__(self, pages, hang_on):
        super().__init__(pages)
        self.hang_on = hang_on
        self.reached = threading.Event()

    async def fetch(self, url):
        if url == self.hang_on:
            self.reached.set()
            await asyncio.Event().wait()
        return await super().fetch(url)


def counted(handler):
    """A fake Claude reply with token usage attached."""
    def reply(**request):
        out = handler(**request)
        out.usage = SimpleNamespace(input_tokens=1000, output_tokens=200)
        return out
    return reply


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for p in (patch.object(db, "DB_PATH", self.tmp / "x.db"),
                  patch.object(awards, "local_dir", lambda: self.tmp / "awards"),
                  patch.object(discover_llm.asyncio, "sleep", lambda *_: asyncio.sleep(0))):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        self.site = PAGED
        self.fetcher = None
        self.client = fake_anthropic(raises=AssertionError("Claude must not be asked here"))
        patcher = patch.object(dsc, "make_fetcher", side_effect=lambda *a: self.fetcher or FakeFetcher(self.site.pages))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.job = Discoverer()
        self.addCleanup(self.job.stop)

    def claude_calls(self):
        return create_of(self.client).await_count

    @contextmanager
    def fake_client(self, cls):
        self.client = cls
        with patch.object(analyze, "AsyncAnthropic", cls):
            yield

    def start(self, url=None, name="Demo Awards", claude=False, factory=None):
        return self.job.start(url or self.site.start, name, claude,
                              claude_factory=factory or discover_llm.make_asker)

    def finish(self):
        self.job.join(15)
        self.assertFalse(self.job.busy)
        return self.job.snapshot()

    def question(self):
        return wait_for(lambda: self.job.snapshot()["question"], "a question")

    def saved_files(self):
        folder = self.tmp / "awards"
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


class AskAgainTest(Case):
    """The page the user chose has no list either: ask again with that page's links."""

    def setUp(self):
        super().setUp()
        self.site = sites.overview_site()

    def choose(self, ending):
        q = self.question()
        self.assertEqual(q["kind"], "structure")
        index = next((i for i, l in enumerate(q["links"]) if l["url"].endswith(ending)), None)
        self.assertIsNotNone(index, [l["url"] for l in q["links"]])
        self.job.answer(q["id"], {"index": index})
        wait_for(lambda: (self.job.snapshot()["question"] or {}).get("id") != q["id"], "the question to close")
        return q

    def test_an_overview_page_leads_to_a_second_question_and_a_recipe(self):
        self.start()
        self.choose("/annual-contest/")
        second = self.choose("/2nd-annual-winners/")
        self.assertEqual(second["page"], f"{sites.HOST}/annual-contest/")
        self.assertNotIn(HOME, [l["url"] for l in second["links"]])        # no way back to a page already tried
        self.assertTrue(second["links"][0]["url"].endswith("/2nd-annual-winners/"))   # the page's own links first
        snap = self.finish()
        self.assertTrue(snap["result"]["recipe_ready"], snap["result"]["unsettled"])
        self.assertEqual(snap["result"]["unsettled"], [])
        self.assertEqual(self.claude_calls(), 0)

    def test_none_of_these_ends_it(self):
        self.start()
        self.choose("/annual-contest/")
        q = self.question()
        self.job.answer(q["id"], {"index": -1})
        snap = self.finish()
        self.assertFalse(snap["result"]["recipe_ready"])
        self.assertTrue(snap["result"]["unsettled"])

    def test_at_most_three_questions(self):
        pages = {f"{sites.HOST}/s{n}/": sites.page(f"S{n}", f'<h1>S{n}</h1><p><a href="/s{max(n - 1, 0)}/">Back</a> <a href="/s{n + 1}/">On to {n + 1}</a></p>') for n in range(8)}
        self.site = sites.Site(pages, f"{sites.HOST}/s0/")
        self.start()
        for n in (1, 2, 3):
            q = self.choose(f"/s{n}/")
            self.assertNotIn(f"{sites.HOST}/s{n - 2}/", [l["url"] for l in q["links"]])   # already tried
        self.assertFalse(self.finish()["result"]["recipe_ready"])

    def test_claude_is_asked_for_the_list_only_once(self):
        with self.fake_client(fake_anthropic(side_effect=counted(choose_link("2nd Annual")))):
            self.start(claude=True)
            first = self.choose("/annual-contest/")
            second = self.choose("/2nd-annual-winners/")
            self.assertTrue(self.finish()["result"]["recipe_ready"])
        self.assertIsNotNone(first["proposal"])
        self.assertIsNone(second["proposal"])
        self.assertEqual(self.claude_calls(), 1)


class WhoAnsweredTest(Case):
    def test_an_answer_that_is_not_enough_is_said_to_be_yours_not_claudes(self):
        self.site = BYLINE
        self.start()
        q = self.question()
        picks = dict.fromkeys((p["page"] for p in q["pages"]), -1)
        first = q["pages"][0]["page"]
        picks[first] = right_picks(q)[first]
        self.job.answer(q["id"], {"picks": picks})
        outcome = self.finish()["result"]["answers"][0]["outcome"]
        self.assertIn("only 1 of 5 pages", outcome)
        self.assertNotIn("Claude", outcome)

    def test_a_used_answer_is_said_to_be_yours(self):
        self.site = BYLINE
        self.start()
        q = self.question()
        self.job.answer(q["id"], {"picks": right_picks(q)})
        self.assertNotIn("Claude", json.dumps(self.finish()["result"]["findings"]))

    def test_a_chosen_list_is_said_to_be_yours(self):
        self.site = home_site()
        self.start()
        q = self.question()
        self.job.answer(q["id"], {"index": next(i for i, l in enumerate(q["links"]) if l["url"].endswith("/books/"))})
        self.assertNotIn("Claude", json.dumps(self.finish()["result"]["findings"]))


class JobTest(Case):
    def test_a_settled_site_gives_a_recipe_ready_to_approve_and_asks_nothing(self):
        award_id = self.start()
        snap = self.finish()
        self.assertEqual((snap["state"], award_id), ("finished", "award"))
        self.assertTrue(snap["result"]["recipe_ready"])
        self.assertTrue(snap["token"])
        self.assertEqual(self.claude_calls(), 0)
        self.assertIsNone(snap["question"])
        sample = snap["result"]["sample"]
        self.assertTrue(0 < len(sample["rows"]) <= 20)
        self.assertTrue(all(set(r) == {"page", "website"} for r in sample["rows"]))
        self.assertTrue({r["website"] for r in sample["rows"]} <= PAGED.authors)
        self.assertTrue(snap["progress"])
        self.assertNotIn("recipe", snap)                  # the page never gets the recipe, only a token for Approve
        self.assertNotIn("recipe", snap["result"])

    def test_findings_are_in_plain_words_and_unknown_steps_stay_as_they_are(self):
        self.start()
        steps = {f["step"] for f in self.finish()["result"]["findings"]}
        self.assertIn("A trial run on a sample", steps)
        self.assertFalse(steps & set(discovering.STEP_WORDS))
        shown = discovering.summarize(SimpleNamespace(
            findings=[dsc.Finding("odd_step", "c", "e", "low")], sample=None, unsettled=[], llm=[], llm_error="", recipe=None))
        self.assertEqual(shown["findings"][0]["step"], "odd_step")
        self.assertFalse(shown["recipe_ready"])

    def test_approve_writes_a_valid_award_that_the_library_lists_as_yours_with_its_cost(self):
        self.start()
        snap = self.finish()
        award = discovering.save_discovered(self.job.pending, snap["token"])
        self.assertEqual(self.saved_files(), ["award.award.json"])
        listed = {a.id: a for a in awards.library().awards}["award"]
        self.assertEqual((listed.origin, listed.name, listed.id), ("yours", "Demo Awards", "award"))
        self.assertEqual(load_award(self.tmp / "awards" / "award.award.json"), award)
        data = json.loads((self.tmp / "awards" / "award.award.json").read_text())
        self.assertNotIn("discovery", data["recipe"])
        self.assertNotIn("cost", json.dumps(data))
        self.assertTrue(listed.editions)
        meta = discovering.award_meta(["award", "bookfest"])
        self.assertEqual(meta, {"award": {"discovered_from": self.site.start, "discovery_cost": 0.0}})

    def test_an_id_clash_gets_a_number_and_library_is_never_an_id(self):
        self.start()
        token = self.finish()["token"]
        discovering.save_discovered(self.job.pending, token)
        self.assertEqual(self.start(), "award_2")
        self.finish()
        self.assertEqual(discovering.new_award_id("https://library.example.test/x", set()), "library_2")
        self.assertEqual(discovering.new_award_id("https://www.library.org/x", {"library_2"}), "library_3")
        self.assertEqual(discovering.new_award_id("https://bookfest.example.test/", {"bookfest"}), "bookfest_2")

    def test_approve_refuses_what_is_not_ready_or_taken(self):
        self.start()
        snap = self.finish()
        pending = dict(self.job.pending)
        with self.assertRaisesRegex(DiscoverError, "nothing to save"):
            discovering.save_discovered(None, "x")
        with self.assertRaisesRegex(DiscoverError, "nothing to save"):
            discovering.save_discovered(pending, "stale")
        with self.assertRaisesRegex(DiscoverError, "nothing to save"):
            discovering.save_discovered(dict(pending, ready=False), snap["token"])   # recipe, but no rows in its sample
        for bad in ("library", "bookfest"):
            with self.assertRaisesRegex(DiscoverError, "exists already"):
                discovering.save_discovered(dict(pending, award_id=bad), snap["token"])
        self.assertEqual(self.saved_files(), [])
        (self.tmp / "awards").mkdir()
        (self.tmp / "awards" / "award.award.json").write_text("{}")      # a file appeared meanwhile
        with self.assertRaisesRegex(DiscoverError, "exists already|A file for"):
            discovering.save_discovered(pending, snap["token"])
        self.assertEqual((self.tmp / "awards" / "award.award.json").read_text(), "{}")

    def test_names_and_addresses_are_checked(self):
        for url, name in (("ftp://x.test/", "A"), ("not a url", "A"), (self.site.start, ""), (self.site.start, "x" * 81),
                          (self.site.start, "   ")):
            with self.assertRaises(DiscoverError):
                self.job.start(url, name, False)
        self.assertEqual(self.job.snapshot()["state"], "idle")

    def test_stop_saves_nothing(self):
        self.fetcher = Hang(self.site.pages, hang_on=self.site.start)
        self.start()
        self.assertTrue(self.fetcher.reached.wait(10))
        self.job.stop()
        snap = self.finish()
        self.assertEqual(snap["state"], "stopped")
        self.assertNotIn("error", snap)        # the page reads a top-level "error" as "the call failed"
        self.assertEqual(snap["problem"], discovering.STOPPED)
        self.assertIsNone(self.job.pending)
        self.assertIsNone(snap["result"])
        self.assertEqual(self.saved_files(), [])
        self.assertTrue(self.fetcher.closed)

    def test_one_job_at_a_time(self):
        self.fetcher = Hang(self.site.pages, hang_on=self.site.start)
        self.start()
        self.assertTrue(self.fetcher.reached.wait(10))
        with self.assertRaisesRegex(DiscoverError, "already"):
            self.start()
        self.job.stop()
        self.finish()

    def test_a_start_page_that_cannot_be_read_is_explained_and_nothing_can_be_saved(self):
        self.start(url="https://nowhere.test/winners")
        snap = self.finish()
        self.assertFalse(snap["result"]["recipe_ready"])
        self.assertIsNone(snap["token"])
        self.assertIn("start page could not be read", snap["result"]["unsettled"][0]["message"])


class WindowAskerTest(Case):
    def setUp(self):
        super().setUp()
        self.site = BYLINE

    def test_an_unsettled_extract_publishes_a_question_and_the_right_labels_give_a_recipe(self):
        self.start()
        q = self.question()
        self.assertEqual(q["kind"], "extract")
        self.assertIsNone(q["proposal"])
        self.assertTrue(len(q["pages"]) >= 3)
        self.assertTrue(all(len(p["links"]) >= 2 for p in q["pages"]))
        self.assertEqual(self.job.snapshot()["state"], "running")
        self.job.answer(q["id"], {"picks": right_picks(q)})
        snap = self.finish()
        self.assertTrue(snap["result"]["recipe_ready"], snap["result"]["unsettled"])
        self.assertEqual({r["website"] for r in snap["result"]["sample"]["rows"]} - BYLINE.authors, set())
        self.assertEqual(self.claude_calls(), 0)

    def test_none_of_these_everywhere_gives_no_recipe_and_an_explanation(self):
        self.start()
        q = self.question()
        self.job.answer(q["id"], {"picks": {p["page"]: -1 for p in q["pages"]}})
        snap = self.finish()
        self.assertFalse(snap["result"]["recipe_ready"])
        self.assertIsNone(snap["token"])
        self.assertIsNone(self.job.pending)
        self.assertIn("which link", snap["result"]["unsettled"][0]["message"])
        self.assertTrue(any("not used" in a["outcome"] for a in snap["result"]["answers"]))

    def test_a_stale_question_id_is_refused_and_so_is_a_second_answer(self):
        self.start()
        q = self.question()
        with self.assertRaisesRegex(DiscoverError, "no longer open"):
            self.job.answer("stale", {"picks": right_picks(q)})
        self.assertEqual(self.job.snapshot()["question"]["id"], q["id"])     # still open
        self.job.answer(q["id"], {"picks": right_picks(q)})
        with self.assertRaisesRegex(DiscoverError, "no longer open"):
            self.job.answer(q["id"], {"picks": right_picks(q)})
        self.finish()
        with self.assertRaisesRegex(DiscoverError, "no longer open"):
            self.job.answer(q["id"], {"picks": {}})

    def test_answers_that_do_not_fit_are_refused_and_the_question_stays_open(self):
        self.start()
        q = self.question()
        page = q["pages"][0]["page"]
        for bad in (None, {}, {"picks": "x"}, {"picks": {page: 99}}, {"picks": {page: True}},
                    {"picks": {"https://elsewhere.test/": 0}}, {"index": 0}):
            with self.assertRaises(DiscoverError, msg=bad):
                self.job.answer(q["id"], bad)
        self.assertEqual(self.job.snapshot()["question"]["id"], q["id"])
        self.job.stop()
        self.finish()

    def test_stop_while_waiting_ends_the_job_and_saves_nothing(self):
        self.start()
        self.question()
        self.job.stop()
        snap = self.finish()
        self.assertEqual(snap["state"], "stopped")
        self.assertIsNone(snap["question"])
        self.assertIsNone(self.job.pending)
        self.assertEqual(self.saved_files(), [])

    def test_a_structure_question_takes_a_link_index(self):
        self.site = home_site()
        self.start()
        q = self.question()
        self.assertEqual(q["kind"], "structure")
        index = next(i for i, l in enumerate(q["links"]) if l["text"] == "Browse the books")
        with self.assertRaises(DiscoverError):
            self.job.answer(q["id"], {"index": len(q["links"])})
        self.job.answer(q["id"], {"index": index})
        snap = self.finish()
        self.assertTrue(snap["result"]["recipe_ready"])

    def test_none_of_these_for_the_structure_question_gives_no_recipe(self):
        self.site = home_site()
        self.start()
        q = self.question()
        self.job.answer(q["id"], {"index": -1})
        snap = self.finish()
        self.assertFalse(snap["result"]["recipe_ready"])
        self.assertIn("which links", snap["result"]["unsettled"][0]["message"])


class ChainAskerTest(Case):
    def setUp(self):
        super().setUp()
        self.site = BYLINE

    def run_with(self, cls, claude=True, factory=None):
        with self.fake_client(cls):
            self.start(claude=claude, factory=factory)
            q = self.question()
            return q

    def test_claudes_usable_answer_is_only_a_proposal_and_the_users_change_wins(self):
        q = self.run_with(fake_anthropic(side_effect=counted(label_authors())))
        self.assertEqual(self.job.snapshot()["state"], "running")     # it did not go on without the user
        self.assertEqual(q["proposal"]["picks"], right_picks(q))
        self.assertIn("byline", q["proposal"]["reason"])
        self.assertEqual(self.claude_calls(), 1)
        self.job.answer(q["id"], {"picks": {p["page"]: -1 for p in q["pages"]}})    # the user says none
        snap = self.finish()
        self.assertFalse(snap["result"]["recipe_ready"])             # the user's answer, not Claude's, counted
        self.assertIsNone(self.job.pending)

    def test_confirming_claudes_proposal_gives_a_recipe(self):
        q = self.run_with(fake_anthropic(side_effect=counted(label_authors())))
        self.job.answer(q["id"], {"picks": q["proposal"]["picks"]})
        self.assertTrue(self.finish()["result"]["recipe_ready"])

    def test_an_unusable_answer_falls_through_to_the_user(self):
        q = self.run_with(fake_anthropic("this is not json"))
        self.assertIsNone(q["proposal"])
        self.assertIn("Claude had no usable answer", q["note"])
        self.job.answer(q["id"], {"picks": right_picks(q)})
        self.assertTrue(self.finish()["result"]["recipe_ready"])

    def test_a_claude_that_cannot_be_asked_is_shown_once_and_then_the_user_is_asked(self):
        q = self.run_with(fake_anthropic(side_effect=status_error(401)))
        snap = self.job.snapshot()
        self.assertIn("Claude can't be asked", snap["notice"])
        self.assertIsNone(q["proposal"])
        self.assertEqual(q["note"], "")
        self.job.answer(q["id"], {"picks": right_picks(q)})
        self.assertTrue(self.finish()["result"]["recipe_ready"])
        self.assertEqual(self.claude_calls(), 1)

    def test_after_it_is_down_claude_is_not_asked_again(self):
        self.site = home_site()       # a structure question first, then an extract question is not needed
        q = self.run_with(fake_anthropic(side_effect=status_error(402)))
        self.assertEqual(q["kind"], "structure")
        self.assertEqual(self.claude_calls(), 1)
        self.job.stop()
        self.finish()

    def test_once_claude_cannot_be_asked_the_next_question_goes_to_the_user_only(self):
        from author_crawler.scrapers.discover import AskAborted, ExtractAnswer, StructureAnswer, Unsettled

        class Claude:
            model = "claude-test"
            calls = []

            async def author_links(self, unsettled):
                self.calls.append("extract")
                raise AskAborted("HTTP 402: no credit")

            async def listing_link(self, unsettled):
                self.calls.append("structure")
                return StructureAnswer("https://example.com/list", 0, "a guess")

        class Window:
            model = "you"
            proposals = []

            async def author_links(self, unsettled, proposal=None, note=""):
                self.proposals.append(proposal)
                return ExtractAnswer({}, "Labelled by you.")

            async def listing_link(self, unsettled, proposal=None, note=""):
                self.proposals.append(proposal)
                return StructureAnswer(None, -1, "You found no link to a list.")

        notices = []
        claude, window = Claude(), Window()
        chain = discovering.ChainAsker(window, claude, notices.append)
        question = Unsettled("extract", "Which link?", [], [])

        async def both():
            await chain.author_links(question)
            await chain.listing_link(Unsettled("structure", "Which page?", [], []))

        asyncio.run(both())
        self.assertEqual(claude.calls, ["extract"])           # no second request after the first was refused
        self.assertEqual(len(notices), 1)                     # said once
        self.assertEqual(window.proposals, [None, None])      # the user was asked both times, with no proposal

    def test_usage_is_recorded_per_reply_and_priced_even_when_the_answer_is_not_used(self):
        q = self.run_with(fake_anthropic(side_effect=counted(label_authors())))
        self.job.answer(q["id"], {"picks": {p["page"]: -1 for p in q["pages"]}})
        snap = self.finish()
        self.assertEqual((snap["cost"]["input_tokens"], snap["cost"]["output_tokens"]), (1000, 200))
        expected = (1000 * config.DISCOVER_LLM_PRICE_INPUT + 200 * config.DISCOVER_LLM_PRICE_OUTPUT) / 1_000_000
        self.assertAlmostEqual(snap["cost"]["usd"], expected)
        self.assertGreater(snap["cost"]["usd"], 0)

    def test_cost_is_stored_with_the_award_not_in_its_file(self):
        q = self.run_with(fake_anthropic(side_effect=counted(label_authors())))
        self.job.answer(q["id"], {"picks": q["proposal"]["picks"]})
        snap = self.finish()
        discovering.save_discovered(self.job.pending, snap["token"])
        with db.get_conn() as conn:
            row = dict(conn.execute("SELECT * FROM award_meta").fetchone())
        self.assertEqual((row["discovery_tokens_in"], row["discovery_tokens_out"]), (1000, 200))
        self.assertAlmostEqual(row["discovery_cost"], snap["cost"]["usd"])
        self.assertNotIn("1000", (self.tmp / "awards" / f"{row['award_id']}.award.json").read_text())

    def test_without_permission_or_without_a_key_claude_is_never_asked(self):
        with self.fake_client(fake_anthropic(side_effect=counted(label_authors()))):
            self.start(claude=False)                       # a key is set (conftest), but Claude is not allowed
            q = self.question()
            self.assertIsNone(q["proposal"])
            self.job.answer(q["id"], {"picks": right_picks(q)})
            self.finish()
            self.assertEqual(self.claude_calls(), 0)
            self.start(claude=True, factory=lambda: None)   # allowed, but no key: the factory has nothing to give
            q = self.question()
            self.assertIn("no API key", self.job.snapshot()["notice"])
            self.assertIsNone(q["proposal"])
            self.job.stop()
            self.finish()
            self.assertEqual(self.claude_calls(), 0)

    def test_the_prices_are_positive_numbers(self):
        for value in (config.DISCOVER_LLM_PRICE_INPUT, config.DISCOVER_LLM_PRICE_OUTPUT):
            self.assertIsInstance(value, (int, float))
            self.assertGreater(value, 0)
        self.assertGreater(discovering.question_cost(), 0)
        self.assertAlmostEqual(discovering.question_cost(), (20000 * config.DISCOVER_LLM_PRICE_INPUT + 4000 * config.DISCOVER_LLM_PRICE_OUTPUT) / 1e6)


class SchemaV5Test(Case):
    def test_a_v4_database_gets_award_meta_without_a_backup_and_init_twice_is_harmless(self):
        with db.get_conn() as conn:
            conn.execute("DROP TABLE award_meta")
            conn.execute("INSERT INTO collections (award_id, edition_key, state) VALUES ('a', 'k', 'complete')")
            conn.execute("PRAGMA user_version = 4")
        db.init_db()
        db.init_db()
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0], 1)
            conn.execute("INSERT INTO award_meta (award_id) VALUES ('x')")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM award_meta").fetchone()[0], 1)
        self.assertFalse((self.tmp / "backups").exists())
