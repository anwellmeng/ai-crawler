import argparse
import csv
import logging
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from author_crawler import analyze
from author_crawler import crawl as crawl_mod
from author_crawler import db
from author_crawler import export
from author_crawler import ingest as ingest_mod
from author_crawler import pipeline
from tests.fakes import create_of, fake_anthropic


class TestBuildParser(unittest.TestCase):
    def setUp(self):
        self.parser = pipeline._build_parser()

    def test_all_commands_registered(self):
        for cmd in ("ingest", "crawl", "analyze", "export", "run", "status", "dump-md",
                    "retry", "reset"):
            args = self.parser.parse_args([cmd])
            self.assertEqual(args.command, cmd)

    def test_dump_md_url_is_optional(self):
        args = self.parser.parse_args(["dump-md"])
        self.assertIsNone(args.url)

    def test_dump_md_url_is_captured(self):
        args = self.parser.parse_args(["dump-md", "https://example.com/"])
        self.assertEqual(args.url, "https://example.com/")

    def test_no_command_exits(self):
        with self.assertRaises(SystemExit):
            self.parser.parse_args([])

    # --input / -i on ingest
    def test_ingest_input_long_flag(self):
        args = self.parser.parse_args(["ingest", "--input", "some/file.csv"])
        self.assertEqual(args.input, "some/file.csv")

    def test_ingest_input_short_flag(self):
        args = self.parser.parse_args(["ingest", "-i", "some/file.csv"])
        self.assertEqual(args.input, "some/file.csv")

    def test_ingest_input_default_is_none(self):
        args = self.parser.parse_args(["ingest"])
        self.assertIsNone(args.input)

    # --input / -i on run
    def test_run_input_long_flag(self):
        args = self.parser.parse_args(["run", "--input", "data/inputs/custom.csv"])
        self.assertEqual(args.input, "data/inputs/custom.csv")

    def test_run_input_short_flag(self):
        args = self.parser.parse_args(["run", "-i", "data/inputs/custom.csv"])
        self.assertEqual(args.input, "data/inputs/custom.csv")

    def test_run_input_default_is_none(self):
        args = self.parser.parse_args(["run"])
        self.assertIsNone(args.input)

    # crawl/analyze/export have no --input flag
    def test_crawl_has_no_input_flag(self):
        with self.assertRaises(SystemExit):
            self.parser.parse_args(["crawl", "--input", "x.csv"])

    # --all / -a on export and run
    def test_export_all_long_flag(self):
        args = self.parser.parse_args(["export", "--all"])
        self.assertTrue(args.all)

    def test_export_all_short_flag(self):
        args = self.parser.parse_args(["export", "-a"])
        self.assertTrue(args.all)

    def test_export_all_default_is_false(self):
        args = self.parser.parse_args(["export"])
        self.assertFalse(args.all)

    def test_run_all_flag(self):
        args = self.parser.parse_args(["run", "-a"])
        self.assertTrue(args.all)

    def test_run_all_default_is_false(self):
        args = self.parser.parse_args(["run"])
        self.assertFalse(args.all)


class TestCmdIngestInputRouting(unittest.TestCase):
    """cmd_ingest must forward args.input to ingest()."""

    def _run(self, input_val):
        args = argparse.Namespace(input=input_val)
        mock = MagicMock(return_value=0)
        with patch.object(ingest_mod, "ingest", mock):
            pipeline.cmd_ingest(args)
        return mock

    def test_forwards_custom_path(self):
        mock = self._run("data/inputs/custom.csv")
        mock.assert_called_once_with("data/inputs/custom.csv")

    def test_forwards_none_when_no_flag(self):
        mock = self._run(None)
        mock.assert_called_once_with(None)


class TestCmdExportAllRouting(unittest.TestCase):
    """cmd_export must forward args.all to export(all_batches=...)."""

    def _run(self, all_val):
        args = argparse.Namespace(all=all_val)
        mock = MagicMock(return_value=0)
        with patch.object(export, "export", mock):
            pipeline.cmd_export(args)
        return mock

    def test_forwards_all_true(self):
        self._run(True).assert_called_once_with(all_batches=True)

    def test_forwards_all_false(self):
        self._run(False).assert_called_once_with(all_batches=False)


class TestCmdRunInputRouting(unittest.TestCase):
    """cmd_run must pass args.input to the ingest stage."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "test.db"
        self.csv_path = self.tmp / "custom.csv"
        with self.csv_path.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["https://example.com"])

    def tearDown(self):
        self._tmp.cleanup()

    def _run_with_fakes(self, input_val):
        captured = []

        def fake_ingest(csv_path=None):
            captured.append(csv_path)
            return 0

        async def fake_crawl(concurrency=None):
            return 0

        async def fake_analyze(concurrency=None):
            return 0

        async def fake_rescan(concurrency=None):
            return 0

        def fake_export(all_batches=False):
            return 0

        args = argparse.Namespace(input=input_val, all=False, concurrency=None)
        # cmd_run does local imports ("from ingest import ingest"), so patch
        # the function on the already-loaded module object.
        from author_crawler import crawl as crawl_mod
        from author_crawler import analyze as analyze_mod
        from author_crawler import export as export_mod
        with patch.object(ingest_mod, "ingest", fake_ingest), \
             patch.object(crawl_mod, "crawl", fake_crawl), \
             patch.object(crawl_mod, "rescan", fake_rescan), \
             patch.object(analyze_mod, "analyze", fake_analyze), \
             patch.object(export_mod, "export", fake_export), \
             patch.object(pipeline, "_preflight", return_value=True):
            pipeline.cmd_run(args)

        return captured

    def test_run_passes_custom_path_to_ingest(self):
        captured = self._run_with_fakes(str(self.csv_path))
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0], str(self.csv_path))

    def test_run_passes_none_when_no_flag(self):
        captured = self._run_with_fakes(None)
        self.assertEqual(captured[0], None)


class TestCmdStatus(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        with patch.object(db, "DB_PATH", self.db_path):
            db.init_db()

    def tearDown(self):
        self._tmp.cleanup()

    def _insert_row(self, url, crawl_status="pending", analyze_status="pending"):
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                conn.execute(
                    "INSERT INTO authors (url, crawl_status, analyze_status) VALUES (?, ?, ?)",
                    (url, crawl_status, analyze_status),
                )

    def _run_status(self):
        with patch.object(db, "DB_PATH", self.db_path):
            return pipeline.cmd_status(argparse.Namespace())

    def _captured_status(self):
        buf = StringIO()
        with patch("builtins.print", side_effect=lambda *a: buf.write(" ".join(str(x) for x in a) + "\n")):
            self._run_status()
        return buf.getvalue()

    def test_returns_zero(self):
        self.assertEqual(self._run_status(), 0)

    def test_shows_total_author_count(self):
        self._insert_row("https://a.com/")
        self._insert_row("https://b.com/")
        self.assertIn("2", self._captured_status())

    def test_shows_crawl_statuses(self):
        self._insert_row("https://a.com/", crawl_status="pending")
        self._insert_row("https://b.com/", crawl_status="crawled", analyze_status="done")
        self._insert_row("https://c.com/", crawl_status="failed")
        text = self._captured_status()
        self.assertIn("pending", text)
        self.assertIn("crawled", text)
        self.assertIn("failed", text)

    def test_shows_analyze_status_for_crawled_rows(self):
        self._insert_row("https://b.com/", crawl_status="crawled", analyze_status="done")
        text = self._captured_status()
        self.assertIn("done", text)

    def test_empty_db_shows_none_crawled(self):
        self.assertIn("none crawled yet", self._captured_status())


class TestCmdDumpMd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "test.db"
        self.outputs_dir = self.tmp / "outputs"
        with patch.object(db, "DB_PATH", self.db_path):
            db.init_db()

    def tearDown(self):
        self._tmp.cleanup()

    def _insert_row(self, url, markdown="# test"):
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                conn.execute(
                    "INSERT INTO authors (url, markdown) VALUES (?, ?)",
                    (url, markdown),
                )

    def test_passes_url_arg_through(self):
        url = "https://example.com/"
        self._insert_row(url)
        args = argparse.Namespace(url=url)
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(export, "OUTPUTS_DIR", self.outputs_dir):
            result = pipeline.cmd_dump_md(args)
        self.assertEqual(result, 0)
        files = list((self.outputs_dir / "md_dumps").iterdir())
        self.assertEqual(len(files), 1)

    def test_none_url_dumps_all(self):
        self._insert_row("https://a.com/", markdown="# A")
        self._insert_row("https://b.com/", markdown="# B")
        args = argparse.Namespace(url=None)
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(export, "OUTPUTS_DIR", self.outputs_dir):
            result = pipeline.cmd_dump_md(args)
        self.assertEqual(result, 0)
        files = list((self.outputs_dir / "md_dumps").iterdir())
        self.assertEqual(len(files), 2)


class _TempDbCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "test.db"
        patcher = patch.object(db, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)
        db.init_db()

    def _insert(self, url, crawl_status="crawled", analyze_status="done"):
        with db.get_conn() as conn:
            conn.execute(
                """INSERT INTO authors (url, crawl_status, analyze_status, markdown, author_emails)
                   VALUES (?, ?, ?, 'page', 'a@b.com')""",
                (url, crawl_status, analyze_status),
            )

    def _rows(self):
        with db.get_conn() as conn:
            return {r["url"]: dict(r) for r in conn.execute("SELECT * FROM authors")}

    def _main(self, *argv, tty=True, answer="n"):
        out = StringIO()
        with patch.object(pipeline, "_configure_logging"), \
             patch("sys.stdin.isatty", return_value=tty), \
             patch("builtins.input", return_value=answer), \
             redirect_stdout(out):
            code = pipeline.main(list(argv))
        return code, out.getvalue()


class TestReset(_TempDbCase):
    def test_declining_changes_nothing(self):
        self._insert("https://a.com/")
        code, _ = self._main("reset")
        self.assertEqual(code, 1)
        self.assertEqual(self._rows()["https://a.com/"]["markdown"], "page")

    def test_yes_flag_resets(self):
        self._insert("https://a.com/")
        code, _ = self._main("reset", "--yes")
        self.assertEqual(code, 0)
        row = self._rows()["https://a.com/"]
        self.assertIsNone(row["markdown"])
        self.assertIsNone(row["author_emails"])

    def test_refuses_without_terminal_or_yes(self):
        self._insert("https://a.com/")
        code, _ = self._main("reset", "--hard", tty=False)
        self.assertEqual(code, 2)
        self.assertTrue(self.db_path.exists())

    def test_hard_backs_up_then_removes_all_db_files(self):
        self._insert("https://a.com/")
        for suffix in ("-wal", "-shm"):
            Path(f"{self.db_path}{suffix}").touch()
        code, _ = self._main("reset", "--hard", "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(list(self.tmp.glob("test.db*")), [])
        (backup,) = (self.tmp / "backups").glob("*.db")
        with patch.object(db, "DB_PATH", backup):
            self.assertIn("https://a.com/", self._rows())


class TestRetry(_TempDbCase):
    def setUp(self):
        super().setUp()
        self._insert("https://crawl-failed.com/", "failed", "pending")
        self._insert("https://llm-failed.com/", "crawled", "failed")
        self._insert("https://skipped.com/", "crawled", "skipped")
        self._insert("https://done.com/")

    def test_retries_both_stages(self):
        code, _ = self._main("retry")
        rows = self._rows()
        self.assertEqual(code, 0)
        self.assertEqual(rows["https://crawl-failed.com/"]["crawl_status"], "pending")
        self.assertEqual(rows["https://llm-failed.com/"]["analyze_status"], "pending")
        self.assertEqual(rows["https://skipped.com/"]["analyze_status"], "pending")
        # Earlier results stay until new ones replace them.
        for url in ("https://done.com/", "https://llm-failed.com/"):
            self.assertEqual(rows[url]["author_emails"], "a@b.com")

    def test_crawl_also_takes_sites_whose_contact_page_failed(self):
        with db.get_conn() as conn:
            conn.execute("UPDATE authors SET crawl_error = 'blocked: x' WHERE url = 'https://done.com/'")
            conn.execute("""INSERT INTO authors (url, crawl_status, analyze_status, crawl_error, markdown, contact_links)
                            VALUES ('https://blocked-contact.com/', 'crawled', 'done', 'blocked: x', 'page', 'l')""")
        self._main("retry", "--crawl")
        rows = self._rows()
        self.assertEqual(rows["https://blocked-contact.com/"]["crawl_status"], "pending")
        self.assertEqual(rows["https://blocked-contact.com/"]["contact_links"], "l")
        # Has an email already, so it isn't worth another crawl.
        self.assertEqual(rows["https://done.com/"]["crawl_status"], "crawled")

    def test_analyze_only(self):
        self._main("retry", "--analyze")
        self.assertEqual(self._rows()["https://crawl-failed.com/"]["crawl_status"], "failed")


class TestRunOrder(_TempDbCase):
    """What cmd_run does with each stage's result."""

    def _run(self, ingest=0, crawl=0, analyze_codes=(0, 0), rescan=0):
        calls, codes = [], list(analyze_codes)

        def stage(name, result):
            def record(*_a, **_k):
                calls.append(name)
                if isinstance(result, BaseException):
                    raise result
                return result
            return record

        def analyze_stage(*_a, **_k):
            calls.append("analyze")
            return codes.pop(0)

        with patch.object(pipeline, "_preflight", return_value=True), \
             patch.object(ingest_mod, "ingest", stage("ingest", ingest)), \
             patch.object(crawl_mod, "crawl", AsyncMock(side_effect=stage("crawl", crawl))), \
             patch.object(crawl_mod, "rescan", AsyncMock(side_effect=stage("rescan", rescan))), \
             patch.object(analyze, "analyze", AsyncMock(side_effect=analyze_stage)), \
             patch.object(export, "export", stage("export", 0)):
            code, _ = self._main("run")
        return code, calls

    def test_second_analysis_only_after_a_rescan_found_something(self):
        self.assertEqual(self._run(), (0, ["ingest", "crawl", "analyze", "rescan", "export"]))
        self.assertEqual(self._run(rescan=2),
                         (0, ["ingest", "crawl", "analyze", "rescan", "analyze", "export"]))

    def test_exports_the_reasons_when_every_site_failed(self):
        for failed in ({"crawl": 1}, {"analyze_codes": (1, 0)}):
            code, calls = self._run(**failed)
            self.assertEqual((code, calls[-1]), (1, "export"))

    def test_bad_key_midway_stops_before_export(self):
        for kwargs in ({"analyze_codes": (analyze.ABORTED,)},
                       {"analyze_codes": (0, analyze.ABORTED), "rescan": 1}):
            code, calls = self._run(**kwargs)
            self.assertEqual(code, 1)
            self.assertNotIn("export", calls)

    def test_failed_ingest_stops_the_run(self):
        self.assertEqual(self._run(ingest=1), (1, ["ingest"]))

    def test_failed_rescan_does_not_stop_the_run(self):
        code, calls = self._run(rescan=RuntimeError("browser died"))
        self.assertEqual((code, calls[-1]), (0, "export"))


class TestDebugAnalyze(_TempDbCase):
    def test_sends_the_same_request_as_analyze(self):
        self._insert("https://a.com/")
        fake = fake_anthropic("raw reply")
        with patch.object(analyze, "AsyncAnthropic", fake):
            code, out = self._main("debug-analyze", "https://a.com/")
        self.assertEqual(code, 0)
        self.assertIn("raw reply", out)
        create_of(fake).assert_awaited_once_with(**analyze.build_request("page"))


class TestLogging(unittest.TestCase):
    def test_one_line_per_request_stays_out_of_the_log(self):
        names = ("httpx", "httpx2", "httpcore")
        before = {n: logging.getLogger(n).level for n in names}
        self.addCleanup(lambda: [logging.getLogger(n).setLevel(v) for n, v in before.items()])
        with tempfile.TemporaryDirectory() as tmp, patch.object(pipeline, "LOGS_DIR", Path(tmp)), \
             patch.object(pipeline.logging, "basicConfig"), patch.object(pipeline.logging, "FileHandler"):
            pipeline._configure_logging()
        for name in names:
            self.assertFalse(logging.getLogger(name).isEnabledFor(logging.INFO), name)


class TestMain(_TempDbCase):
    def test_help_creates_no_files(self):
        with patch.object(db, "DB_PATH", self.tmp / "none.db"), \
             patch.object(pipeline, "_configure_logging") as logging_setup, \
             redirect_stdout(StringIO()), self.assertRaises(SystemExit):
            pipeline.main(["--help"])
        logging_setup.assert_not_called()
        self.assertFalse((self.tmp / "none.db").exists())

    def test_ctrl_c_returns_130(self):
        with patch.dict(pipeline._COMMANDS, {"status": MagicMock(side_effect=KeyboardInterrupt)}):
            code, out = self._main("status")
        self.assertEqual(code, 130)
        self.assertIn("re-run", out)

    def test_run_stops_at_failed_preflight(self):
        with patch.object(pipeline, "_preflight", return_value=False), \
             patch.object(ingest_mod, "ingest") as ingest_stage:
            code, _ = self._main("run")
        self.assertEqual(code, 1)
        ingest_stage.assert_not_called()

    def test_concurrency_must_be_positive(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            pipeline._build_parser().parse_args(["analyze", "--concurrency", "0"])


if __name__ == "__main__":
    unittest.main()
