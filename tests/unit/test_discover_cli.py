import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from author_crawler import db, pipeline
from author_crawler.scrapers import discover as dsc
from author_crawler.scrapers.discover import Discovery, Finding
from author_crawler.scrapers.engine import RunResult
from author_crawler.scrapers.recipe import load_recipe
from tests import sites
from tests.fakes import FakeFetcher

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
            ["discover", SITE.start, "--name", "x", "-o", "p.json", "--report-only", "--force", "--samples", "3", "--no-browser"])
        self.assertEqual((args.name, args.output, args.report_only, args.force, args.samples, args.no_browser),
                         ("x", "p.json", True, True, 3, True))
        self.assertEqual(pipeline._build_parser().parse_args(["discover", "https://x.test/"]).samples, 5)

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
        code, out = self.main(site.start)
        self.assertEqual(code, 1)
        self.assertIn("Unsettled (extract): Which link on these pages is the author's own website?", out)
        self.assertIn("Jane Doe -> https://jane-doe-books.test/", out)
        self.assertIn("nothing written", out)
        self.assertFalse(self.recipes.exists())

    def test_structure_unsettled_prints_the_candidate_groups(self):
        site = sites.plain_home_site()
        self.pages = site.pages
        code, out = self.main(site.start)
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
        code, _ = self.main(SITE.start, "--no-browser")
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
