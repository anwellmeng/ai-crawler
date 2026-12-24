import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import anthropic

from author_crawler import analyze, db, pipeline
from author_crawler.scrapers import discover as dsc
from author_crawler.scrapers.discover import Discovery, Finding
from author_crawler.scrapers.engine import RunResult
from author_crawler.scrapers.recipe import load_recipe
from tests import sites
from tests.fakes import FakeFetcher, create_of, fake_anthropic, message, status_error

SITE = sites.paged_site()


class DiscoverCliCase(unittest.TestCase):
    pages = SITE.pages

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.recipes = self.tmp / "recipes"
        self.made: dict[str, FakeFetcher] = {}
        self.shell = False   # requests gets a JS shell instead of the site
        for patcher in (
            patch.object(pipeline, "RECIPES_DIR", self.recipes),
            patch.object(pipeline, "_configure_logging"),
            patch.object(db, "DB_PATH", self.tmp / "pipeline.db"),
            patch.object(dsc, "make_fetcher", side_effect=self.make_fetcher),
            patch.object(analyze, "AsyncAnthropic", fake_anthropic(raises=AssertionError("no test may call the API unasked"))),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_fetcher(self, kind, concurrency, delay):
        pages = {SITE.start: sites.js_shell()} if (kind == "requests" and self.shell) else self.pages
        self.made[kind] = FakeFetcher(pages)
        return self.made[kind]

    def main(self, *argv):
        out = StringIO()
        with redirect_stdout(out):
            code = pipeline.main(["discover", *argv])
        return code, out.getvalue()


class TestDiscoverCommand(DiscoverCliCase):
    def test_registered_and_needs_no_database(self):
        self.assertIn("discover", pipeline._COMMANDS)
        self.assertIn("discover", pipeline._NO_DB_COMMANDS)
        args = pipeline._build_parser().parse_args(
            ["discover", SITE.start, "--name", "x", "-o", "p.json", "--report-only", "--force", "--samples", "3", "--no-browser", "--no-llm"])
        self.assertEqual((args.name, args.output, args.report_only, args.force, args.samples, args.no_browser, args.no_llm),
                         ("x", "p.json", True, True, 3, True, True))
        self.assertEqual(pipeline._build_parser().parse_args(["discover", "https://x.test/"]).samples, 5)

    def test_library_is_reserved_even_with_force_and_even_as_a_derived_name(self):
        self.recipes.mkdir()
        manifest = self.recipes / "library.json"
        manifest.write_text("MANIFEST", encoding="utf-8")
        for argv in (["--name", "library"], ["--name", "library", "--force"],
                     ["--output", str(manifest), "--force"]):
            code, out = self.main(SITE.start, *argv)
            self.assertEqual(code, 1, out)
            self.assertIn("'library' is reserved: recipes/library.json is the list of built-in awards.", out)
        with patch.object(dsc, "derive_name", return_value="library"):
            code, out = self.main(SITE.start, "--force")
        self.assertEqual((code, manifest.read_text(encoding="utf-8")), (1, "MANIFEST"))
        self.assertIn("'library' is reserved: recipes/library.json is the list of built-in awards.", out)
        code, out = self.main(SITE.start, "--name", "library", "--output", str(self.tmp / "elsewhere.json"))
        self.assertEqual(code, 1)   # the name itself is reserved too

    def test_writes_the_recipe_and_says_how_to_run_it(self):
        code, out = self.main(SITE.start)
        self.assertEqual(code, 0, out)
        path = self.recipes / "award.json"
        recipe = load_recipe(path)
        self.assertEqual(recipe.name, "award")
        self.assertEqual(recipe.discovery["llm_used"], False)
        self.assertEqual(recipe.discovery["seed_url"], SITE.start)
        self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["discovery"]["findings"])
        self.assertIn("[high] extract:", out)
        self.assertIn("author's website", out)
        self.assertIn(f"Wrote recipe to {path}", out)
        self.assertIn("python3 -m author_crawler scrape award", out)
        self.assertIn("Sample: 4 author URLs", out)
        self.assertIn("https://jane-doe-books.test/\thttps://award.test/book/jane-doe/", out)

    def test_the_written_recipe_runs_with_scrape(self):
        self.main(SITE.start)
        from author_crawler.scrapers import engine
        with patch.object(engine, "make_fetcher", side_effect=lambda *a: FakeFetcher(SITE.pages)):
            out = StringIO()
            with redirect_stdout(out):
                code = pipeline.main(["scrape", "award", "--output", str(self.tmp / "out.csv")])
        self.assertEqual(code, 0, out.getvalue())
        rows = (self.tmp / "out.csv").read_text(encoding="utf-8").splitlines()[1:]
        self.assertEqual({r.split(",")[0] for r in rows}, SITE.authors)

    def test_name_and_output_options(self):
        target = self.tmp / "elsewhere" / "mine.json"
        code, out = self.main(SITE.start, "--name", "mine", "--output", str(target))
        self.assertEqual(code, 0, out)
        self.assertEqual(load_recipe(target).name, "mine")
        self.assertFalse(self.recipes.exists())
        self.assertIn(f"scrape {target}", out)

    def test_refuses_to_overwrite_without_force(self):
        self.recipes.mkdir()
        existing = self.recipes / "award.json"
        existing.write_text("old", encoding="utf-8")
        code, out = self.main(SITE.start)
        self.assertEqual(code, 1)
        self.assertIn("already exists", out)
        self.assertIn("--force", out)
        self.assertEqual(existing.read_text(encoding="utf-8"), "old")
        self.assertEqual(self.made, {})   # refused before any page was fetched
        code, _ = self.main(SITE.start, "--force")
        self.assertEqual(code, 0)
        self.assertEqual(load_recipe(existing).name, "award")

    def test_report_only_writes_nothing_even_over_an_existing_file(self):
        self.recipes.mkdir()
        existing = self.recipes / "award.json"
        existing.write_text("old", encoding="utf-8")
        code, out = self.main(SITE.start, "--report-only")
        self.assertEqual(code, 0, out)
        self.assertEqual(existing.read_text(encoding="utf-8"), "old")
        self.assertIn("Findings:", out)
        self.assertIn("would write", out)
        code, _ = self.main(SITE.start, "--report-only", "--name", "fresh")
        self.assertEqual(code, 0)
        self.assertEqual([p.name for p in self.recipes.iterdir()], ["award.json"])

    def test_unsettled_prints_the_question_and_writes_nothing(self):
        site = sites.byline_site()
        self.pages = site.pages
        code, out = self.main(site.start, "--no-llm")
        self.assertEqual(code, 1)
        self.assertIn("Unsettled (extract): Which link on these pages is the author's own website?", out)
        self.assertIn("Jane Doe -> https://jane-doe-books.test/", out)
        self.assertIn("nothing written", out)
        self.assertFalse(self.recipes.exists())

    def test_structure_unsettled_prints_the_candidate_groups(self):
        site = sites.plain_home_site()
        self.pages = site.pages
        code, out = self.main(site.start, "--no-llm")
        self.assertEqual(code, 1)
        self.assertIn("Unsettled (structure)", out)
        self.assertIn("links like /*", out)

    def test_a_sample_without_rows_is_a_failure_and_nothing_is_written(self):
        recipe = {"name": "award", "site": "https://award.test"}
        empty = Discovery(recipe, [Finding("verify", "the sample run found no author URLs", "x", "low")], [], RunResult())
        with patch.object(dsc, "discover", return_value=empty) as fake:
            async def result(*a, **k):
                return empty
            fake.side_effect = result
            code, out = self.main(SITE.start)
        self.assertEqual(code, 1)
        self.assertIn("found no author URLs", out)
        self.assertFalse(self.recipes.exists())

    def test_bad_url_exits_1_without_fetching(self):
        code, out = self.main("not a url")
        self.assertEqual(code, 1)
        self.assertIn("not an http(s) URL", out)
        self.assertEqual(self.made, {})

    def test_samples_option_is_passed_on(self):
        code, out = self.main(SITE.start, "--samples", "3", "--report-only")
        self.assertEqual(code, 0)
        self.assertIn("Sample: 3 author URLs", out)

    def test_no_database_is_created_and_no_api_key_is_needed(self):
        with patch.object(pipeline, "init_db") as init_db, patch.dict("os.environ", {}, clear=False) as env:
            env.pop("ANTHROPIC_API_KEY", None)
            self.main(SITE.start)
        init_db.assert_not_called()
        self.assertFalse((self.tmp / "pipeline.db").exists())


class TestBrowserModes(DiscoverCliCase):
    def test_default_never_starts_the_browser_for_a_normal_site(self):
        self.main(SITE.start, "--report-only")
        self.assertEqual(set(self.made), {"requests"})
        self.assertTrue(self.made["requests"].closed)

    def test_default_starts_the_browser_for_a_js_shell_and_closes_it(self):
        self.shell = True
        code, out = self.main(SITE.start)
        self.assertEqual(code, 0, out)
        self.assertEqual(set(self.made), {"requests", "browser"})
        self.assertTrue(self.made["browser"].closed)
        self.assertEqual(load_recipe(self.recipes / "award.json").fetcher, "browser")

    def test_no_browser_never_makes_one(self):
        self.shell = True
        code, _ = self.main(SITE.start, "--no-browser", "--no-llm")
        self.assertEqual(set(self.made), {"requests"})
        self.assertEqual(code, 1)

    def test_browser_forces_the_browser_for_everything(self):
        code, out = self.main(SITE.start, "--browser")
        self.assertEqual(code, 0, out)
        self.assertEqual(set(self.made), {"browser"})
        self.assertEqual(self.made["browser"].fetched[0], SITE.start)
        self.assertEqual(load_recipe(self.recipes / "award.json").fetcher, "browser")

    def test_browser_and_no_browser_exclude_each_other(self):
        with self.assertRaises(SystemExit), redirect_stdout(StringIO()), patch("sys.stderr", StringIO()):
            pipeline._build_parser().parse_args(["discover", SITE.start, "--browser", "--no-browser"])


if __name__ == "__main__":
    unittest.main()


class TestClaudeInTheCommand(DiscoverCliCase):
    """Claude is asked only for an Unsettled extract/structure point, and only with a key and without --no-llm."""

    def setUp(self):
        super().setUp()
        self.site = sites.byline_site()
        self.pages = self.site.pages
        patcher = patch("asyncio.sleep", AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)

    def answers(self):
        def reply(**request):
            content = request["messages"][0]["content"]
            evidence = json.loads(content[content.index("{"):])
            picks = [{"page_url": p["page_url"], "author_link": next(c["index"] for c in p["candidates"] if "-books.test" in c["url"])}
                     for p in evidence["pages"]]
            return message(json.dumps({"pages": picks, "reason": "the byline"}))
        return fake_anthropic(side_effect=reply)

    def run_with(self, cls, *argv, key="test-key"):
        env = {"ANTHROPIC_API_KEY": key}
        with patch.object(analyze, "AsyncAnthropic", cls), patch.dict("os.environ", env):
            return self.main(self.site.start, *argv)

    def test_default_asks_claude_writes_the_recipe_and_reports_the_call(self):
        cls = self.answers()
        code, out = self.run_with(cls)
        self.assertEqual(code, 0, out)
        self.assertEqual(create_of(cls).await_count, 1)
        self.assertIn("[medium] claude: the author link is selected by the CSS selector", out)
        self.assertIn("Claude (claude-sonnet-5-5) was asked 1 question:", out)
        self.assertIn("extract: used: the CSS selector", out)
        self.assertIn("Claude: the byline", out)
        self.assertNotIn("ANTHROPIC_API_KEY", out)
        self.assertNotIn("Low-confidence", out)   # a labelled css rule is medium
        recipe = load_recipe(self.recipes / "award.json")
        self.assertIs(recipe.discovery["llm_used"], True)
        self.assertEqual(recipe.discovery["llm_model"], "claude-sonnet-5-5")
        cls.return_value.close.assert_awaited()   # the client is closed

    def test_no_llm_makes_no_call_and_says_nothing_about_the_key(self):
        cls = self.answers()
        code, out = self.run_with(cls, "--no-llm")
        self.assertEqual(code, 1)
        cls.assert_not_called()
        self.assertIn("Unsettled (extract)", out)
        self.assertNotIn("ANTHROPIC_API_KEY", out)
        self.assertNotIn("Claude (", out)

    def test_without_a_key_nothing_is_called_and_the_report_says_how_to_set_one(self):
        cls = self.answers()
        code, out = self.run_with(cls, key="")
        self.assertEqual(code, 1)
        cls.assert_not_called()
        self.assertIn("set ANTHROPIC_API_KEY", out)
        self.assertIn("Unsettled (extract)", out)
        self.assertFalse(self.recipes.exists())

    def test_a_key_is_not_mentioned_when_the_dom_settled_everything(self):
        self.site, self.pages = SITE, SITE.pages
        code, out = self.run_with(self.answers(), key="")
        self.assertEqual(code, 0, out)
        self.assertNotIn("ANTHROPIC_API_KEY", out)

    def test_a_rejected_key_is_reported_without_a_traceback_and_nothing_is_written(self):
        cls = fake_anthropic(side_effect=status_error(401))
        code, out = self.run_with(cls)
        self.assertEqual(code, 1)
        self.assertIn("Claude could not be asked: HTTP 401", out)
        self.assertIn("No recipe", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(create_of(cls).await_count, 1)
        self.assertFalse(self.recipes.exists())
        cls.return_value.close.assert_awaited()

    def test_no_credit_and_spend_limits_are_reported_too(self):
        for exc in (status_error(402), status_error(429, cls=anthropic.EnforcedSpendLimitReachedError)):
            with self.subTest(type(exc).__name__):
                code, out = self.run_with(fake_anthropic(side_effect=exc))
                self.assertEqual(code, 1)
                self.assertIn("Claude could not be asked: HTTP", out)

    def test_an_unusable_answer_is_reported_and_exits_1(self):
        code, out = self.run_with(fake_anthropic("not json"))
        self.assertEqual(code, 1)
        self.assertIn("extract: no usable answer", out)
        self.assertIn("No recipe", out)

    def test_report_only_still_asks_and_still_writes_nothing(self):
        cls = self.answers()
        code, out = self.run_with(cls, "--report-only")
        self.assertEqual(code, 0, out)
        self.assertEqual(create_of(cls).await_count, 1)
        self.assertFalse(self.recipes.exists())

    def test_a_low_confidence_finding_gets_a_caution_line(self):
        self.site = sites.single_link_site(
            lambda i: f'<p class="imprint"><a href="{sites.author_site(i)}">{sites.NAMES[i]}</a></p>', authors=True)
        self.pages = self.site.pages
        code, out = self.run_with(self.answers())
        self.assertEqual(code, 0, out)
        self.assertIn("[low] claude:", out)
        self.assertIn("Low-confidence step(s): check the sample rows above before running the full scrape.", out)
