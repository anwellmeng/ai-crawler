"""The desktop app shell: its folders, the browser download and the self-check."""

import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from author_crawler import analyze, app, crawl, db
from tests.fakes import create_of, fake_anthropic, reply

PAGE = "<!-- page: https://janedoe.com/ -->\n" + "Jane Doe writes novels. " * 20 + "jane@janedoe.com"


class TestEnvironment(unittest.TestCase):
    def test_everything_goes_under_the_app_folder(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            shell = {
                "AUTHOR_CRAWLER_HOME": f"{tmp}/home",
                "PLAYWRIGHT_BROWSERS_PATH": "/from/the/shell",
            }
            with patch.dict(os.environ, shell):
                home = app.setup_environment()
                self.assertTrue(home.is_dir())
                for name in ("PLAYWRIGHT_BROWSERS_PATH", "CRAWL4_AI_BASE_DIRECTORY", "TIKTOKEN_CACHE_DIR"):
                    self.assertTrue(os.environ[name].startswith(str(home)), name)

    def test_setup_tells_config_where_data_and_logs_go(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AUTHOR_CRAWLER_HOME": ""}):
            with patch.object(app, "app_home", return_value=Path(tmp) / "h"):
                home = app.setup_environment()
            self.assertEqual(os.environ["AUTHOR_CRAWLER_HOME"], str(home))

    def test_config_folders_follow_the_variable_when_it_is_not_empty(self):
        code = "from author_crawler import config as c; print(c.DATA_DIR, c.LOGS_DIR, c.DB_PATH, sep='|')"
        src = Path(app.__file__).resolve().parents[1]
        root = src.parent

        def folders(value):
            env = {**os.environ, "PYTHONPATH": str(src)}
            env.pop("AUTHOR_CRAWLER_HOME", None)
            if value is not None:
                env["AUTHOR_CRAWLER_HOME"] = value
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
            return out.stdout.strip().split("|")

        self.assertEqual(folders("/somewhere/else"),
                         ["/somewhere/else/data", "/somewhere/else/logs", "/somewhere/else/data/pipeline.db"])
        for unset in (None, "", "  "):
            self.assertEqual(folders(unset)[:2], [str(root / "data"), str(root / "logs")])

    def test_default_folder_per_system(self):
        env = {"HOME": "/Users/jane", "LOCALAPPDATA": "/local"}
        with patch.dict(os.environ, env, clear=True):
            with patch.object(app.sys, "platform", "darwin"):
                self.assertEqual(
                    app.app_home(), Path("/Users/jane/Library/Application Support/Author Crawler"))
            with patch.object(app.sys, "platform", "win32"):
                self.assertEqual(app.app_home(), Path("/local/Author Crawler"))

    def test_importing_app_loads_none_of_the_libraries_it_configures(self):
        """They read their folders when imported, so setup_environment must come first."""
        code = (
            "import sys; import author_crawler.app; "
            "print([m for m in ('crawl4ai', 'playwright', 'tiktoken', 'author_crawler.analyze') "
            "if m in sys.modules])"
        )
        src = Path(app.__file__).resolve().parents[1]
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True,
            env={**os.environ, "PYTHONPATH": str(src)},
        )
        self.assertEqual(out.stdout.strip(), "[]", out.stderr)


def _popen(lines, code):
    return lambda *args, **kwargs: SimpleNamespace(stdout=iter(lines), wait=lambda: code)


class TestInstallBrowser(unittest.TestCase):
    def test_installs_full_chromium_only(self):
        """crawl4ai launches full Chromium; the headless shell would be a wasted download."""
        seen = []

        def popen(args, **kwargs):
            seen.extend(args)
            return SimpleNamespace(stdout=iter(["Downloading Chromium\n", "\n"]), wait=lambda: 0)

        progress = []
        with patch.object(app.subprocess, "Popen", popen):
            app.install_browser(progress.append)
        self.assertEqual(seen[2:], ["install", "--no-shell", "chromium"])
        self.assertEqual(progress, ["Downloading Chromium"])

    def test_failure_gives_the_reason_not_the_stack_trace(self):
        lines = ["Downloading Chromium\n", "Error: connect ECONNREFUSED\n"] + ["    at node:events\n"] * 9
        with patch.object(app.subprocess, "Popen", _popen(lines, 1)):
            with self.assertRaises(RuntimeError) as caught:
                app.install_browser()
        self.assertIn("connect ECONNREFUSED", str(caught.exception))
        self.assertNotIn("node:events", str(caught.exception))

    def test_failure_without_an_error_line_shows_the_last_output(self):
        with patch.object(app.subprocess, "Popen", _popen(["No space left on device\n"], 1)):
            with self.assertRaisesRegex(RuntimeError, "No space left"):
                app.install_browser()


class TestSelfCheck(unittest.TestCase):
    def run_check(self, *, page=(PAGE, None), client=None, install=None):
        async def run_browser(items, worker, handle, concurrency, browser_config=None):
            if isinstance(page, Exception):
                raise page
            handle((items[0], *page))

        client = client or fake_anthropic(reply(emails=[
            ("jane@janedoe.com", "author"), ("made.up@janedoe.com", "author"),
        ]))
        with patch.object(app, "install_browser", install or (lambda progress: None)), \
                patch.object(crawl, "_run_browser", run_browser), \
                patch.object(analyze, "AsyncAnthropic", client), \
                patch.object(db.sqlite3, "connect", side_effect=AssertionError("opened the database")):
            return app.self_check("https://janedoe.com/"), client

    def test_all_steps_pass(self):
        result, client = self.run_check()
        self.assertTrue(result["ok"], result)
        self.assertEqual([s["ok"] for s in result["steps"].values()], [True, True, True])
        self.assertIn("jane@janedoe.com", result["emails"])
        self.assertEqual(result["page_chars"], len(PAGE))
        client.return_value.close.assert_awaited_once()

    def test_no_browser_stops_there(self):
        def fail(progress):
            raise RuntimeError("Could not download the browser: no network")

        result, client = self.run_check(install=fail)
        self.assertFalse(result["ok"])
        self.assertEqual(list(result["steps"]), ["browser"])
        self.assertIn("no network", result["steps"]["browser"]["error"])
        create_of(client).assert_not_called()

    def test_unreadable_page_is_not_sent_to_claude(self):
        result, client = self.run_check(page=(None, "unreachable: net::ERR_NAME_NOT_RESOLVED"))
        self.assertFalse(result["ok"])
        self.assertFalse(result["steps"]["crawl"]["ok"])
        self.assertIn("ERR_NAME_NOT_RESOLVED", result["steps"]["crawl"]["error"])
        create_of(client).assert_not_called()

    def test_browser_crash_is_reported_not_raised(self):
        result, _ = self.run_check(page=RuntimeError("Executable\ndoesn't exist"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["steps"]["crawl"]["error"], "RuntimeError: Executable doesn't exist")

    def test_missing_key(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            result, _ = self.run_check()
        self.assertFalse(result["ok"])
        self.assertIn("ANTHROPIC_API_KEY is not set", result["steps"]["claude"]["error"])

    def test_unreadable_reply_fails_the_check(self):
        result, _ = self.run_check(client=fake_anthropic("not json"))
        self.assertFalse(result["ok"])
        self.assertFalse(result["steps"]["claude"]["ok"])


class TestMain(unittest.TestCase):
    def run_main(self, argv, result=None):
        with patch.object(app, "setup_environment"), \
                patch.object(app, "self_check", return_value=result) as check, \
                patch.object(app, "_window") as window, \
                patch("builtins.print") as out:
            code = app.main(argv)
        return code, check, window, out

    def test_self_check_prints_json_and_sets_the_exit_code(self):
        for ok, expected in ((True, 0), (False, 1)):
            with self.subTest(ok=ok):
                code, _, window, out = self.run_main(["--self-check", "https://janedoe.com"], {"ok": ok})
                self.assertEqual(code, expected)
                self.assertEqual(json.loads(out.call_args.args[0]), {"ok": ok})
                window.assert_not_called()

    def test_no_arguments_opens_the_window(self):
        code, check, window, _ = self.run_main([])
        self.assertEqual(code, 0)
        window.assert_called_once()
        check.assert_not_called()

    def test_unknown_argument_does_neither(self):
        code, check, window, _ = self.run_main(["--self-check"])
        self.assertEqual(code, 2)
        window.assert_not_called()
        check.assert_not_called()


class TestQuit(unittest.TestCase):
    """The close handler must not ask on the window's own thread (it would deadlock)."""

    def closing(self, busy, answers):
        log, asked, done = [], [], threading.Semaphore(0)

        def confirm(title, message):
            asked.append(threading.current_thread())
            answer = answers.pop(0)
            if not answer:
                done.release()
            return answer

        window = SimpleNamespace(create_confirmation_dialog=confirm,
                                 destroy=lambda: (log.append("destroy"), done.release()))
        api = SimpleNamespace(_is_busy=lambda: busy, _shutdown=lambda: log.append("shutdown"))
        return app._closing(api, window), log, asked, done

    def test_without_a_run_the_window_just_closes(self):
        handler, log, asked, _ = self.closing(busy=False, answers=[])
        self.assertIsNone(handler())
        self.assertEqual((log, asked), ([], []))

    def test_during_a_run_it_asks_elsewhere_and_quits_only_on_yes(self):
        handler, log, asked, done = self.closing(busy=True, answers=[False, True])
        self.assertIs(handler(), False)
        self.assertTrue(done.acquire(timeout=5))
        asked[0].join(5)
        self.assertEqual(log, [])
        self.assertIsNot(asked[0], threading.current_thread())
        self.assertIs(handler(), False)  # asks again after "keep running"
        self.assertTrue(done.acquire(timeout=5))
        self.assertEqual(log, ["shutdown", "destroy"])


class TestPage(unittest.TestCase):
    def test_page_ships_with_a_policy_and_never_writes_html(self):
        page = app.UI.read_text(encoding="utf-8")
        self.assertIn("default-src 'none'", page)
        self.assertNotIn("unsafe-inline", page)
        self.assertNotIn("://", page)
        script = app.UI.with_name("app.js").read_text(encoding="utf-8")
        for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "href"):
            self.assertNotIn(unsafe, script)
