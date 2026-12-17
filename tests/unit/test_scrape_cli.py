import csv
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from author_crawler import db, pipeline
from author_crawler.scrapers import engine
from tests.fakes import FakeFetcher

START = "https://award.test/start"
PAGES = {
    START: '<a href="/p1">one</a><a href="/p2">two</a>',
    "https://award.test/p1": '<a href="https://jane-doe-books.test/">website</a>',
    "https://award.test/p2": '<a href="https://sam-roe.test/">website</a>',
}
RECIPE = {
    "name": "demo", "site": "https://award.test", "concurrency": 1,
    "seeds": {"urls": [START]},
    "layers": [{"follow": {"type": "url", "url_regex": "/p\\d"}}],
    "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "website"}},
}
INPUT_RECIPE = RECIPE | {"name": "fromfile", "seeds": {"input": True}, "layers": []}


class TestScrapeCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.recipes = self.tmp / "recipes"
        self.recipes.mkdir()
        self.inputs = self.tmp / "inputs"
        self.fetcher = FakeFetcher(PAGES)
        for patcher in (
            patch.object(pipeline, "RECIPES_DIR", self.recipes),
            patch.object(pipeline, "INPUTS_DIR", self.inputs),
            patch.object(pipeline, "_configure_logging"),
            patch.object(db, "DB_PATH", self.tmp / "pipeline.db"),
            patch.object(engine, "make_fetcher", side_effect=lambda *a: self.fetcher),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.write_recipe("demo", RECIPE)
        self.write_recipe("fromfile", INPUT_RECIPE)

    def write_recipe(self, name, data):
        (self.recipes / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")

    def main(self, *argv):
        out = StringIO()
        with redirect_stdout(out):
            code = pipeline.main(["scrape", *argv])
        return code, out.getvalue()

    def test_library_is_reserved_and_never_run_as_a_recipe(self):
        (self.recipes / "library.json").write_text("{}", encoding="utf-8")
        for name in ("library", str(self.recipes / "library.json")):
            code, out = self.main(name)
            self.assertEqual(code, 1, out)
            self.assertIn("'library' is reserved: recipes/library.json is the list of built-in awards.", out)

    def test_registered(self):
        self.assertIn("scrape", pipeline._COMMANDS)
        args = pipeline._build_parser().parse_args(["scrape", "demo", "--sample", "3", "--start-year", "2020", "--end-year", "2021"])
        self.assertEqual((args.recipe, args.sample, args.start_year, args.end_year), ("demo", 3, 2020, 2021))

    def test_bare_name_resolves_and_writes_default_output(self):
        code, out = self.main("demo")
        self.assertEqual(code, 0, out)
        path = self.inputs / "demo_authors.csv"
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows, [
            ["author_website_url", "source_url"],
            ["https://jane-doe-books.test/", "https://award.test/p1"],
            ["https://sam-roe.test/", "https://award.test/p2"],
        ])
        self.assertIn(f"Wrote 2 rows to {path}", out)
        self.assertIn("Layer 1:", out)

    def test_path_to_a_recipe_file_works(self):
        other = self.tmp / "elsewhere" / "mine.json"
        other.parent.mkdir()
        other.write_text(json.dumps(RECIPE | {"name": "mine"}), encoding="utf-8")
        code, _ = self.main(str(other), "--output", str(self.tmp / "o.csv"))
        self.assertEqual(code, 0)
        self.assertTrue((self.tmp / "o.csv").exists())

    def test_output_flag(self):
        code, _ = self.main("demo", "--output", str(self.tmp / "sub" / "x.csv"))
        self.assertEqual(code, 0)
        self.assertTrue((self.tmp / "sub" / "x.csv").exists())
        self.assertFalse(self.inputs.exists())

    def test_sample_prints_rows_and_writes_nothing(self):
        code, out = self.main("demo", "--sample", "1")
        self.assertEqual(code, 0, out)
        self.assertIn("https://jane-doe-books.test/\thttps://award.test/p1", out)
        self.assertNotIn("sam-roe", out)
        self.assertFalse(self.inputs.exists())

    def test_sample_with_output_writes(self):
        code, _ = self.main("demo", "--sample", "1", "--output", str(self.tmp / "s.csv"))
        self.assertEqual(code, 0)
        self.assertTrue((self.tmp / "s.csv").exists())

    def test_fetcher_is_made_from_the_recipe_and_closed(self):
        self.main("demo")
        engine.make_fetcher.assert_called_once_with("requests", 1, 0.0)
        self.assertTrue(self.fetcher.closed)

    def test_invalid_recipe_prints_the_field_and_exits_1_without_traceback(self):
        self.write_recipe("bad", RECIPE | {"layers": [{"follow": {"type": "nope"}}]})
        code, out = self.main("bad")
        self.assertEqual(code, 1)
        self.assertIn("layers[0].follow.type", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(self.fetcher.fetched, [])

    def test_unknown_recipe_name(self):
        code, out = self.main("nonesuch")
        self.assertEqual(code, 1)
        self.assertIn("nonesuch.json", out)
        self.assertNotIn("Traceback", out)

    def test_malformed_json(self):
        (self.recipes / "broken.json").write_text("{", encoding="utf-8")
        code, out = self.main("broken")
        self.assertEqual(code, 1)
        self.assertIn("not valid JSON", out)

    def test_zero_rows_exits_1_and_writes_nothing(self):
        self.fetcher.pages = {START: '<a href="/p1">one</a>', "https://award.test/p1": "<p>nothing</p>"}
        code, out = self.main("demo")
        self.assertEqual(code, 1)
        self.assertIn("No author URLs found", out)
        self.assertFalse(self.inputs.exists())

    def test_no_database_is_created_or_initialised(self):
        with patch.object(pipeline, "init_db") as init_db:
            self.main("demo")
            self.main("nonesuch")
        init_db.assert_not_called()
        self.assertFalse((self.tmp / "pipeline.db").exists())

    def test_needs_no_api_key(self):
        with patch.dict("os.environ", {}, clear=True):
            code, _ = self.main("demo")
        self.assertEqual(code, 0)

    def test_other_commands_still_initialise_the_database(self):
        with patch.object(pipeline, "init_db") as init_db, \
                patch.dict(pipeline._COMMANDS, {"status": lambda args: 0}):
            pipeline.main(["status"])
        init_db.assert_called_once()

    def test_input_recipe_reads_the_file(self):
        urls = self.tmp / "urls.csv"
        urls.write_text("url\nhttps://award.test/p1\nhttps://award.test/p2\n", encoding="utf-8")
        code, out = self.main("fromfile", "--input", str(urls), "--sample", "5")
        self.assertEqual(code, 0, out)
        self.assertIn("jane-doe-books.test", out)

    def test_input_recipe_without_input_is_an_error(self):
        code, out = self.main("fromfile")
        self.assertEqual(code, 1)
        self.assertIn("--input", out)
        self.assertNotIn("Traceback", out)

    def test_input_error_comes_before_any_fetcher_is_made(self):
        self.main("fromfile")
        engine.make_fetcher.assert_not_called()

    def test_browser_start_failure_is_a_message_not_a_traceback(self):
        from author_crawler.scrapers.fetch import FetchError

        class Broken:
            async def __aenter__(self):
                raise FetchError("could not start the browser (x); run crawl4ai-setup")

            async def __aexit__(self, *exc):
                return None
        with patch.object(engine, "make_fetcher", side_effect=lambda *a: Broken()):
            code, out = self.main("demo")
        self.assertEqual(code, 1)
        self.assertIn("crawl4ai-setup", out)
        self.assertNotIn("Traceback", out)

    def test_input_file_with_no_urls_is_an_error(self):
        empty = self.tmp / "empty.csv"
        empty.write_text("url\n", encoding="utf-8")
        code, out = self.main("fromfile", "--input", str(empty))
        self.assertEqual(code, 1)
        self.assertIn("--input", out)

    def test_missing_input_file(self):
        code, out = self.main("fromfile", "--input", str(self.tmp / "nope.csv"))
        self.assertEqual(code, 1)
        self.assertIn("scrape:", out)

    def test_input_flag_on_a_recipe_that_does_not_read_files(self):
        urls = self.tmp / "urls.csv"
        urls.write_text("https://award.test/p1\n", encoding="utf-8")
        code, out = self.main("demo", "--input", str(urls))
        self.assertEqual(code, 1)
        self.assertIn("drop --input", out)

    def test_ctrl_c_exits_130_through_main(self):
        with patch.object(engine, "scrape", side_effect=KeyboardInterrupt):
            code, out = self.main("demo")
        self.assertEqual(code, 130)
        self.assertIn("Interrupted", out)

    def test_years_must_come_together(self):
        code, out = self.main("demo", "--start-year", "2020")
        self.assertEqual(code, 1)
        self.assertIn("go together", out)

    def test_year_override_without_year_variable_is_an_error(self):
        code, out = self.main("demo", "--start-year", "2020", "--end-year", "2021")
        self.assertEqual(code, 1)
        self.assertIn("'year' variable", out)

    def test_year_override_applies(self):
        self.write_recipe("yearly", RECIPE | {"seeds": {"template": "https://award.test/{year}/", "vars": {"year": {"range": [2020, 2020]}}}, "layers": []})
        self.fetcher.pages = {"https://award.test/2022/": '<a href="https://jane-doe-books.test/">website</a>'}
        code, out = self.main("yearly", "--start-year", "2022", "--end-year", "2022", "--output", str(self.tmp / "y.csv"))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fetcher.fetched, ["https://award.test/2022/"])

    def test_report_lists_failed_pages(self):
        del self.fetcher.pages["https://award.test/p2"]
        code, out = self.main("demo", "--output", str(self.tmp / "o.csv"))
        self.assertEqual(code, 0)
        self.assertIn("failed: https://award.test/p2 (HTTP 404)", out)


if __name__ == "__main__":
    unittest.main()
