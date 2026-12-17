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
        self.assertNotIn("error", state)
        problem = state["setup_problem"]
        self.assertIn("internet", problem["message"])
        self.assertNotIn("ENOTFOUND", problem["message"])
        self.assertEqual((problem["kind"], problem["action"]), ("browser_download", "retry_download"))
        self.assertIn("ENOTFOUND", problem["details"])  # the raw reason, for "Show details"
        api.retry_setup()
        api._setup_thread.join(5)
        state = api.get_state()
        self.assertTrue(state["ready"])
        self.assertIsNone(state["setup_problem"])

    def test_install_details_are_redacted(self):
        def install(progress):
            raise RuntimeError(f"failed for jo@example.com using {KEY} in {Path.home()}/x")

        with self.assertLogs("author_crawler", "ERROR"):
            api = self.api(install=install)
        details = api.get_state()["setup_problem"]["details"]
        for secret in ("jo@example.com", KEY, str(Path.home())):
            self.assertNotIn(secret, details)
        self.assertIn("[email]", details)

    def test_database_that_cannot_open_is_a_problem_not_an_error(self):
        api = self.api(ready=False)
        with patch.object(db, "init_db", side_effect=OSError("disk is full")), \
                self.assertLogs("author_crawler", "ERROR"):
            api._startup()
        state = api.get_state()
        self.assertNotIn("error", state)
        self.assertFalse(state["ready"])
        problem = state["setup_problem"]
        self.assertEqual((problem["kind"], problem["action"]), ("database", "try_again"))
        self.assertIn("disk is full", problem["details"])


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
            # This fake writes the run's CSV by hand, as a run from before lists were kept had it:
            # so the run has no stored list and results/save_results read the files (PR 2.1).
            with db.get_conn() as c:
                c.execute("DELETE FROM run_sites WHERE run_id = ?", (kwargs["run_id"],))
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
        self.assertIsNone(run["history_note"])
        db.update_run(run_id, history_note="Rebuilt from older records.")
        self.assertEqual(api.list_runs()["runs"][0]["history_note"], "Rebuilt from older records.")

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

    def old_run(self, api):
        """A finished run whose files were written before these people said no,
        one of them with the old note that named addresses."""
        run_id = self.finished(api)
        source = Path(db.get_run(run_id)["csv_path"])
        source.write_text(
            "url,status,author_emails,rep_emails,check_emails,contact_links,note\n"
            "https://a.example.com,ok,j@a.example.com; k@a.example.com,,,mailto:j@a.example.com,"
            "\"on your do-not-email list: old@b.example.com, older@b.example.com; "
            "from https://a.example.com/?e=j%40a.example.com; exported before: j@a.example.com\"\n"
            "https://b.example.com,do not email,,,,,1 address removed: on your do-not-email list\n")
        source.with_name(f"{source.stem}-hypermail.csv").write_text(
            "email,type,website\nj@a.example.com,author,https://a.example.com\n"
            "k@a.example.com,author,https://a.example.com/j@a.example.com\n")
        return run_id

    def test_saved_files_never_hold_a_listed_address(self):
        api = self.api()
        run_id = self.old_run(api)
        suppress.DO_NOT_EMAIL.write_text("j@a.example.com\n@b.example.com\n")
        reply = api.save_results(run_id, str(self.tmp / "out.csv"))
        for path in (reply["csv_path"], reply["mail_list_path"]):
            text = Path(path).read_text().lower()
            for hidden in ("j@a.example.com", "j%40a.example.com", "@b.example.com"):
                self.assertNotIn(hidden, text, path)
        saved = Path(reply["csv_path"]).read_text()
        self.assertIn("3 addresses removed: on your do-not-email list", saved)
        self.assertIn("1 address removed: on your do-not-email list", saved)
        self.assertNotIn("exported before", saved)

    def test_old_notes_that_name_addresses_are_cleaned_even_with_no_list(self):
        api = self.api()
        run_id = self.old_run(api)
        saved = Path(api.save_results(run_id, str(self.tmp / "out.csv"))["csv_path"]).read_text()
        self.assertNotIn("old@b.example.com", saved)
        self.assertIn("2 addresses removed", saved)

    def test_results_mark_listed_addresses_and_put_back_those_left_out_of_the_run(self):
        api = self.api()
        run_id = self.finished(api)
        with db.get_conn() as conn:  # the run's CSV: j@ (author), old@ (check)
            conn.execute(
                "INSERT INTO authors (url, author_emails, rep_emails, check_emails) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(url) DO UPDATE SET author_emails = excluded.author_emails, "
                "rep_emails = excluded.rep_emails, check_emails = excluded.check_emails",
                ("https://a.example.com", "j@a.example.com; gone@a.example.com",
                 "Agent@no.test; dead@a.example.com", "old@a.example.com"))
        suppress.DO_NOT_EMAIL.write_text("j@a.example.com\ngone@a.example.com\n@no.test\n")
        reply = api.results(run_id)
        row = reply["rows"][0]
        self.assertIsNone(reply["list_error"])
        self.assertEqual(row["author_emails"], "j@a.example.com; gone@a.example.com")
        self.assertEqual(row["rep_emails"], "Agent@no.test")  # not dead@, which isn't listed
        self.assertEqual(row["check_emails"], "old@a.example.com")
        self.assertEqual(row["do_not_email"], {"author_emails": ["j@a.example.com", "gone@a.example.com"],
                                               "rep_emails": ["Agent@no.test"]})
        self.assertEqual(reply["rows"][1]["do_not_email"], {})

    def test_results_say_when_the_list_cannot_be_read(self):
        api = self.api()
        run_id = self.finished(api)
        suppress.DO_NOT_EMAIL.write_text("no addresses in here\n")
        reply = api.results(run_id)
        self.assertIn("not marked", reply["list_error"])
        self.assertEqual(len(reply["rows"]), 2)
        self.assertIn("error", api.get_do_not_email())

    def test_the_list_can_be_added_to_during_a_run_without_logging_addresses(self):
        source = self.tmp / "old.txt"
        source.write_text("b@b.test a@a.test\n")
        chosen = [None, str(source)]
        api = self.api(pick_list=lambda: chosen.pop(0))
        self.gate.clear()
        api.start(str(self.list))
        with self.assertNoLogs("author_crawler", "DEBUG"):
            self.assertEqual(api.get_do_not_email(), {"count": 0, "entries": []})
            self.assertEqual(api.add_do_not_email("a@a.test @c.test"), {"added": 2, "domains": 1, "count": 2})
            self.assertEqual(api.import_do_not_email(), {"cancelled": True})
            self.assertEqual(api.import_do_not_email(), {"added": 1, "domains": 0, "count": 3})
            self.assertIn("nonsense", api.add_do_not_email("d@d.test nonsense")["error"])
            self.assertEqual(api.get_do_not_email(), {"count": 3, "entries": ["@c.test", "a@a.test", "b@b.test"]})
        suppress.DO_NOT_EMAIL.write_text("garbage\n")
        self.assertTrue(api.add_do_not_email("e@e.test")["error"].startswith("Nothing was added. "))
        with patch.object(suppress, "typed_entries", side_effect=RuntimeError("secret@x.test")), \
                self.assertLogs("author_crawler", "ERROR") as logs:
            self.assertEqual(api.add_do_not_email("e@e.test"), {"error": window_api.GENERIC})
        self.assertNotIn("secret", "".join(logs.output))
        self.gate.set()
        api._run.join(10)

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
        self.assertNotIn("error", status)
        problem = status["problem"]
        self.assertEqual((problem["kind"], problem["message"], problem["action"]),
                         ("bad_key", window_api.BAD_KEY, "open_settings"))
        self.assertIn("401", problem["details"])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("401", logs.output[0])
        run = api.list_runs()["runs"][0]
        self.assertNotIn("error", run)
        self.assertEqual(run["problem"]["kind"], "bad_key")

    def test_a_good_run_has_no_problem_and_no_error(self):
        api = self.api()
        self.finished(api)
        self.assertNotIn("error", api.get_status())
        self.assertIsNone(api.get_status()["problem"])
        self.assertIsNone(api.list_runs()["runs"][0]["problem"])

    def test_details_never_carry_keys_or_addresses(self):
        self.problem = f"Test call to m failed: Error code: 500 - jo@example.com {KEY}"
        api = self.api()
        with self.assertLogs("author_crawler.window_api", "ERROR"):
            self.finished(api)
            status = api.get_status()
        page = json.dumps([status, api.list_runs()])
        self.assertNotIn("jo@example.com", page)
        self.assertNotIn(KEY, page)
        self.assertIn("[email]", status["problem"]["details"])

    def test_unexpected_errors_never_reach_the_page(self):
        api = self.api()
        with patch.object(db, "list_runs", side_effect=OSError("/secret/path")), \
                self.assertLogs("author_crawler", "ERROR"):
            self.assertEqual(api.list_runs(), {"error": window_api.GENERIC})


class TestRemoveFromList(Base):
    def setUp(self):
        super().setUp()
        # One level down, so the backups folder beside it is inside this test's folder.
        inputs = self.tmp / "inputs"
        inputs.mkdir()
        p = patch.object(suppress, "DO_NOT_EMAIL", inputs / "do_not_email.csv")
        p.start()
        self.addCleanup(p.stop)
        self.csv = inputs / "do_not_email.csv"
        self.txt = inputs / "do_not_email.txt"

    def backups(self):
        return sorted((self.tmp / "backups").glob("do_not_email-*/*"))

    def test_removes_only_the_chosen_entries_from_both_files_and_keeps_copies(self):
        self.csv.write_text("name,email\nJo,jo@a.test\nAl,al@b.test\n")
        self.txt.write_text("@c.test\nJO@a.test\nkeep@d.test\n")
        api = self.api()
        reply = api.remove_do_not_email(["jo@a.test", "@c.test", "never@listed.test"])
        self.assertEqual(reply, {"removed": 2, "count": 2})
        self.assertEqual(self.txt.read_text(), "al@b.test\nkeep@d.test\n")
        self.assertFalse(self.csv.exists())
        self.assertEqual(suppress.load_do_not_email(), {"al@b.test", "keep@d.test"})
        self.assertEqual([p.name for p in self.backups()], ["do_not_email.csv", "do_not_email.txt"])
        self.assertIn("Jo,jo@a.test", self.backups()[0].read_text())

    def test_removing_a_domain_keeps_addresses_listed_on_their_own(self):
        self.txt.write_text("@c.test\njo@c.test\n")
        self.api().remove_do_not_email(["@c.test"])
        self.assertEqual(suppress.load_do_not_email(), {"jo@c.test"})

    def test_removing_everything_leaves_a_list_that_still_loads(self):
        self.txt.write_text("jo@a.test\n")
        api = self.api()
        self.assertEqual(api.remove_do_not_email(["jo@a.test"]), {"removed": 1, "count": 0})
        self.assertEqual(api.get_do_not_email(), {"count": 0, "entries": []})

    def test_nothing_changes_if_no_copy_can_be_kept_or_the_list_cannot_be_read(self):
        self.csv.write_text("jo@a.test\n")
        (self.tmp / "backups").write_text("a file where the folder should be")
        api = self.api()
        self.assertTrue(api.remove_do_not_email(["jo@a.test"])["error"].startswith("Nothing was removed."))
        self.assertEqual(self.csv.read_text(), "jo@a.test\n")
        self.assertFalse(self.txt.exists())
        self.csv.write_bytes(b"\xff\x00")
        self.assertTrue(api.remove_do_not_email(["jo@a.test"])["error"].startswith("Nothing was removed."))
        self.assertEqual(self.csv.read_bytes(), b"\xff\x00")

    def test_a_failure_does_not_put_an_address_in_the_log(self):
        self.txt.write_text("jo@a.test\n")
        api = self.api()
        with patch.object(suppress, "remove_do_not_email", side_effect=RuntimeError("jo@a.test")), \
                self.assertLogs("author_crawler.window_api", "ERROR") as logs:
            self.assertEqual(api.remove_do_not_email(["jo@a.test"]), {"error": window_api.GENERIC})
        self.assertNotIn("jo@a.test", "\n".join(logs.output))


class TestRename(Base):
    def test_a_run_can_be_named_and_unnamed(self):
        api = self.api()
        run_id = db.create_run("list.csv")
        self.assertEqual(api.rename_run(run_id, "  Spring   awards \n"), {"name": "Spring awards"})
        self.assertEqual(api.list_runs()["runs"][0]["name"], "Spring awards")
        self.assertEqual(api.list_runs()["runs"][0]["file_name"], "list.csv")
        self.assertEqual(api.rename_run(run_id, "   "), {"name": None})
        self.assertIsNone(api.list_runs()["runs"][0]["name"])
        self.assertIn("error", api.rename_run(run_id, "x" * 81))
        self.assertIn("error", api.rename_run(run_id + 1, "x"))

    def test_a_database_from_before_names_gains_the_column(self):
        db.DB_PATH.parent.mkdir(parents=True)
        db.init_db()
        with db.get_conn() as conn:
            conn.execute("ALTER TABLE runs DROP COLUMN name")
        run_id = db.create_run("list.csv")
        db.init_db()
        db.update_run(run_id, name="Old run")
        self.assertEqual(db.get_run(run_id)["name"], "Old run")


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


class TestExplain(unittest.TestCase):
    def test_kind_and_action_by_family(self):
        cases = {
            "ANTHROPIC_API_KEY is not set (see .env.example).": ("missing_key", "open_settings"),
            "Test call to m failed: Error code: 401 - invalid x-api-key": ("bad_key", "open_settings"),
            "Test call to m failed: Error code: 403 - permission_error": ("key_not_allowed", "open_settings"),
            "Test call to m failed: Error code: 402": ("no_credit", None),
            "Test call to m failed: Connection error.": ("no_internet", None),
            "Test call to m failed: Error code: 529": ("claude_unavailable", None),
            "Browser failed to launch": ("browser", None),
            "Claude refused the request for one page.": ("claude_refused", "open_settings"),
            "The file has no usable web addresses.": ("list_unreadable", None),
            "Some steps had work and none of it succeeded.": ("nothing_succeeded", None),
            "The run stopped early.": ("run_incomplete", None),
            "Something else: KeyError": ("unexpected", None),
            "Something went wrong. Nothing was exported. The list is broken.": ("export_refused", "open_settings"),
        }
        for raw, (kind, action) in cases.items():
            with self.subTest(raw=raw):
                found = window_api.explain(raw)
                self.assertEqual(found[0], kind)
                self.assertEqual(window_api._problem(*found, raw)["action"], action)

    def test_nothing_to_explain(self):
        self.assertIsNone(window_api.explain(None))
        self.assertIsNone(window_api.explain(""))

    def test_details_are_cut_and_left_out_when_the_same_as_the_message(self):
        found = window_api._problem("x", "Same.", "Same.")
        self.assertIsNone(found["details"])
        long = window_api._problem("x", "m", "a" * 5000)
        self.assertEqual(len(long["details"]), 2000)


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
