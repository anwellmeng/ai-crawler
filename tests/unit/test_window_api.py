import json
import os
import sys
import tempfile
import threading
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from author_crawler import analyze, awake, crawl, db, keychain, pipeline, runner, suppress, window_api

KEY = "sk-ant-made-up-0000000000-WXYZ"


class FakeKeyring(types.ModuleType):
    def __init__(self):
        super().__init__("keyring")
        self.stored = {}
        self.broken = False

    def _check(self):
        if self.broken:
            raise RuntimeError(f"backend exploded near {KEY}")

    def get_password(self, service, user):
        self._check()
        return self.stored.get((service, user))

    def set_password(self, service, user, password):
        self._check()
        self.stored[service, user] = password

    def delete_password(self, service, user):
        self._check()
        del self.stored[service, user]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.keyring = FakeKeyring()
        for p in (patch.dict(sys.modules, {"keyring": self.keyring}),
                  patch.dict(os.environ, {}),
                  patch.object(keychain, "_applied", False),
                  patch.object(db, "DB_PATH", self.tmp / "data" / "x.db"),
                  patch.object(runner, "OUTPUTS_DIR", self.tmp / "outputs"),
                  patch.object(suppress, "DO_NOT_EMAIL", self.tmp / "do_not_email.csv"),
                  patch.object(pipeline, "_configure_logging", lambda: None)):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop(keychain.ENV_VAR, None)
        self.awake_log = []
        self.released = threading.Event()

    @contextmanager
    def awake(self):
        self.awake_log.append("on")
        try:
            yield
        finally:
            self.awake_log.append("off")
            self.released.set()

    def api(self, ready=True, **kwargs):
        kwargs.setdefault("install", lambda progress: None)
        api = window_api.Api(awake=self.awake, **kwargs)
        if ready:
            api._startup()
            api._setup_thread.join(5)
        return api


class TestKey(Base):
    def test_only_the_end_of_the_key_reaches_the_page(self):
        api = self.api()
        reply = api.save_key(f"  {KEY}\n")
        self.assertEqual(reply, {"set": True, "last4": "WXYZ", "source": "keychain"})
        self.assertNotIn(KEY, json.dumps([reply, api.get_key(), api.get_state()]))
        self.assertEqual(self.keyring.stored["Author Crawler", "anthropic-api-key"], KEY)

    def test_keychain_wins_and_delete_removes_it_from_the_environment(self):
        os.environ[keychain.ENV_VAR] = "older-value-from-the-shell"
        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY
        api = self.api()
        self.assertTrue(keychain.apply_key())
        self.assertEqual(os.environ[keychain.ENV_VAR], KEY)
        self.assertFalse(api.delete_key()["set"])
        self.assertNotIn(keychain.ENV_VAR, os.environ)
        self.assertEqual(self.keyring.stored, {})

    def test_keychain_failure_is_a_plain_sentence_and_the_key_is_not_logged(self):
        api = self.api()
        self.keyring.broken = True
        with self.assertLogs("author_crawler", "ERROR") as logs:
            reply = api.save_key(KEY)
        self.assertIn("keychain", reply["error"])
        self.assertNotIn(KEY, reply["error"] + "\n".join(logs.output))

    def test_text_that_is_not_a_key_is_refused(self):
        self.assertIn("error", self.api().save_key("abc"))
        self.assertEqual(self.keyring.stored, {})


class TestStartup(Base):
    def test_creates_the_database_and_marks_orphaned_runs_stopped(self):
        api = self.api()
        run_id = db.create_run("list.csv")
        api._startup()
        api._setup_thread.join(5)
        self.assertEqual(db.get_run(run_id)["state"], "stopped")
        self.assertTrue(api.get_state()["ready"])

    def test_start_is_refused_while_the_browser_installs(self):
        gate = threading.Event()
        api = self.api(ready=False, install=lambda progress: (progress("| 40% of 100 MiB"), gate.wait(5)))
        api._startup()
        self.addCleanup(gate.set)
        (self.tmp / "list.csv").write_text("url\nhttps://a.example.com\n")
        self.assertIn("getting ready", api.start(str(self.tmp / "list.csv"))["error"])
        self.assertFalse(api.get_state()["ready"])

    def test_failed_install_is_explained_and_can_be_retried(self):
        outcomes = [RuntimeError("Could not download the browser: Error: getaddrinfo ENOTFOUND cdn"), None]

        def install(progress):
            error = outcomes.pop(0)
            if error:
                raise error

        with self.assertLogs("author_crawler", "ERROR"):
            api = self.api(install=install)
        state = api.get_state()
        self.assertEqual(state["browser"], "failed")
        self.assertIn("internet", state["error"])
        self.assertNotIn("ENOTFOUND", state["error"])
        api.retry_setup()
        api._setup_thread.join(5)
        self.assertTrue(api.get_state()["ready"])


class TestRuns(Base):
    def setUp(self):
        super().setUp()
        self.problem = None
        self.gate = threading.Event()
        self.gate.set()

        async def check_llm():
            return self.problem

        async def check_browser():
            return None

        async def fake_pipeline(csv_path=None, *, out_path=None, on_stage=None, on_batch=None, **kwargs):
            if on_batch and csv_path:
                on_batch(1)
            on_stage("crawl")
            while not self.gate.is_set():
                await runner.asyncio.sleep(0.01)
            on_stage("export")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                "url,status,author_emails,rep_emails,check_emails,note\n"
                "https://a.example.com,ok,j@a.example.com,,old@a.example.com,"
                "\"exported before: j@a.example.com\"\n"
                "https://b.example.com,form only,,,,\n")
            out_path.with_name(f"{out_path.stem}-hypermail.csv").write_text(
                "email,type\nj@a.example.com,author\nk@c.example.com,rep\n")
            return 0

        for p in (patch.object(analyze, "check_llm", check_llm), patch.object(crawl, "check_browser", check_browser),
                  patch.object(runner, "run_pipeline", fake_pipeline)):
            p.start()
            self.addCleanup(p.stop)
        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY
        self.list = self.tmp / "list.csv"
        self.list.write_text("url\nhttps://a.example.com\n")

    def finished(self, api):
        run_id = api.start(str(self.list))["run_id"]
        api._run.join(10)
        return run_id

    def test_run_results_and_save(self):
        saved = self.tmp / "desk" / "mine"
        saved.parent.mkdir()
        api = self.api(pick_save=lambda name: str(saved))
        run_id = self.finished(api)
        self.assertTrue(self.released.wait(5))
        self.assertEqual(self.awake_log, ["on", "off"])

        reply = api.results(run_id, "ok")
        self.assertEqual((len(reply["rows"]), reply["total"]), (1, 2))
        self.assertEqual(reply["counts"], {"ok": 1, "form only": 1})
        run = api.list_runs()["runs"][0]
        self.assertEqual((run["state"], run["has_results"], run["can_resume"]), ("finished", True, False))

        reply = api.save_results(run_id)
        self.assertEqual(reply["mail_list_path"], str(saved.parent / "mine-hypermail.csv"))
        self.assertIn("j@a.example.com", Path(reply["mail_list_path"]).read_text())
        self.assertIn("form only", Path(reply["csv_path"]).read_text())
        json.dumps([api.get_status(), api.list_runs()])

    def test_save_leaves_out_addresses_put_on_the_do_not_email_list_since_the_run(self):
        api = self.api()
        run_id = self.finished(api)
        suppress.DO_NOT_EMAIL.write_text("J@A.example.com\n")
        reply = api.save_results(run_id, str(self.tmp / "out.csv"))
        saved = Path(reply["csv_path"]).read_text()
        mail = Path(reply["mail_list_path"]).read_text()
        self.assertNotIn("j@a.example.com", saved + mail)
        self.assertIn("k@c.example.com", mail)
        self.assertIn("https://a.example.com,check by hand,,,old@a.example.com", saved)

        suppress.DO_NOT_EMAIL.write_text("@a.example.com\n")
        saved = Path(api.save_results(run_id, str(self.tmp / "out.csv"))["csv_path"]).read_text()
        self.assertNotIn("@a.example.com", saved)
        self.assertIn("https://a.example.com,do not email", saved)

    def test_a_do_not_email_list_that_cannot_be_read_saves_nothing(self):
        api = self.api()
        run_id = self.finished(api)
        suppress.DO_NOT_EMAIL.write_text("no addresses in here\n")
        reply = api.save_results(run_id, str(self.tmp / "out.csv"))
        self.assertIn("Nothing was saved", reply["error"])
        self.assertEqual(list(self.tmp.glob("out*.csv")), [])

    def test_cancelled_dialog_and_saving_over_the_source_write_nothing(self):
        api = self.api()
        run_id = self.finished(api)
        self.assertEqual(api.save_results(run_id), {"saved": False})
        source = Path(db.get_run(run_id)["csv_path"])
        self.assertIn("error", api.save_results(run_id, str(source)))
        self.assertTrue(source.with_name(f"{source.stem}-hypermail.csv").is_file())

    def test_a_running_run_blocks_results_keys_and_a_second_start_and_quitting_stops_it(self):
        self.gate.clear()
        api = self.api()
        run_id = api.start(str(self.list))["run_id"]
        self.assertTrue(api._is_busy())
        self.assertIn("error", api.start(str(self.list)))
        self.assertIn("error", api.delete_key())
        self.assertIn("still going", api.results(run_id)["error"])
        self.assertTrue(api._shutdown(10))
        self.assertEqual(db.get_run(run_id)["state"], "stopped")
        self.assertTrue(self.released.wait(5))
        self.gate.set()
        self.assertEqual(api.resume(run_id), {"run_id": run_id})
        api._run.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "finished")

    def test_no_key_and_wrong_file_type_are_refused_without_a_run(self):
        api = self.api()
        self.assertIn(".xlsx", api.start(str(self.tmp / "list.txt"))["error"])
        api.delete_key()
        self.assertEqual(api.start(str(self.list))["error"], window_api.MISSING_KEY)
        self.assertEqual(api.list_runs(), {"runs": []})

    def test_preflight_problem_is_translated_and_the_detail_is_logged(self):
        self.problem = "Test call to m failed: Error code: 401 - {'type': 'authentication_error'}"
        api = self.api()
        with self.assertLogs("author_crawler.window_api", "ERROR") as logs:
            self.finished(api)
            status = api.get_status()
            api.get_status()
        self.assertEqual(status["error"], window_api.BAD_KEY)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("401", logs.output[0])

    def test_unexpected_errors_never_reach_the_page(self):
        api = self.api()
        with patch.object(db, "list_runs", side_effect=OSError("/secret/path")), \
                self.assertLogs("author_crawler", "ERROR"):
            self.assertEqual(api.list_runs(), {"error": window_api.GENERIC})


class TestPlainError(unittest.TestCase):
    def test_what_the_checks_and_runner_produce(self):
        cases = {
            "ANTHROPIC_API_KEY is not set (see .env.example).": window_api.MISSING_KEY,
            "Test call to m failed: Error code: 400 - Your credit balance is too low": window_api.NO_CREDIT,
            "Test call to m failed: You have reached your specified API usage limits.": window_api.NO_CREDIT,
            "Test call to m failed: Connection error.": window_api.NO_INTERNET,
            "Test call to m failed: Request timed out.": window_api.NO_INTERNET,
            "Test call to m failed: Error code: 529 - overloaded": window_api.CLAUDE_UNAVAILABLE,
            "Headless browser is not installed. Run: crawl4ai-setup": window_api.BROWSER_FAILED,
            "Browser failed to launch: connection error": window_api.BROWSER_FAILED,
            "Something went wrong: KeyError('x')": window_api.GENERIC,
        }
        for raw, plain in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(window_api.plain_error(raw), plain)

    def test_export_refusal_is_kept(self):
        tail = "Nothing was exported. list.csv has no email address in it."
        self.assertEqual(window_api.plain_error(tail), tail)
        self.assertEqual(window_api.plain_error("Something went wrong: x " + tail),
                         f"{window_api.GENERIC} {tail}")


class TestKeepAwake(unittest.TestCase):
    def test_mac_runs_caffeinate_for_this_process_and_stops_it(self):
        process = MagicMock()
        with patch.object(awake.sys, "platform", "darwin"), \
                patch.object(awake.subprocess, "Popen", return_value=process) as popen:
            with awake.keep_awake():
                process.terminate.assert_not_called()
        self.assertEqual(popen.call_args.args[0], ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
        process.terminate.assert_called_once()

    def test_windows_sets_and_clears_the_thread_state(self):
        ctypes = MagicMock()
        with patch.object(awake.sys, "platform", "win32"), patch.dict(sys.modules, {"ctypes": ctypes}):
            with awake.keep_awake():
                pass
        calls = ctypes.windll.kernel32.SetThreadExecutionState.call_args_list
        self.assertEqual([c.args[0] for c in calls], [0x80000001, 0x80000000])

    def test_elsewhere_and_on_failure_the_run_goes_on(self):
        with patch.object(awake.sys, "platform", "linux"), patch.object(awake.subprocess, "Popen") as popen:
            with awake.keep_awake():
                pass
        popen.assert_not_called()
        with patch.object(awake.sys, "platform", "darwin"), \
                patch.object(awake.subprocess, "Popen", side_effect=OSError), \
                self.assertLogs("author_crawler.awake", "WARNING"):
            with awake.keep_awake():
                pass
