import asyncio
import csv
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from author_crawler import analyze, crawl, db, export, ingest, runner, suppress


async def _none():
    return None


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for p in (patch.object(db, "DB_PATH", self.tmp / "x.db"),
                  patch.object(runner, "OUTPUTS_DIR", self.tmp),
                  patch.object(analyze, "check_llm", lambda: _none()),
                  patch.object(crawl, "check_browser", lambda: _none())):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        self.list = self.tmp / "list.csv"
        self.list.write_text("url\nhttps://a.example.com\nhttps://b.example.com\n")

    def fake_stages(self, crawl_hook=None):
        async def fake_crawl(concurrency=None, on_progress=None, batch_id=None, run_id=None):
            if crawl_hook:
                await crawl_hook()
            with db.get_conn() as c:
                c.execute("UPDATE authors SET crawl_status='crawled', markdown='x' WHERE batch_id=?", (batch_id,))
            on_progress("crawl", 2, 2)
            return 0

        async def fake_analyze(concurrency=None, on_progress=None, batch_id=None, usage=None, run_id=None):
            usage.input_tokens += 1000
            usage.output_tokens += 200
            with db.get_conn() as c:
                c.execute("UPDATE authors SET analyze_status='done', author_emails='' WHERE batch_id=?", (batch_id,))
            return 0

        async def fake_rescan(concurrency=None, on_progress=None, batch_id=None, run_id=None):
            return 0

        for p in (patch.object(crawl, "crawl", fake_crawl), patch.object(analyze, "analyze", fake_analyze),
                  patch.object(crawl, "rescan", fake_rescan)):
            p.start()
            self.addCleanup(p.stop)

    def test_full_run_writes_csv_cost_and_state(self):
        self.fake_stages()
        r = runner.Run()
        run_id = r.start(self.list)
        r.join(10)
        run = db.get_run(run_id)
        self.assertEqual(run["state"], "finished")
        self.assertEqual(run["sites"], 2)
        self.assertEqual(run["input_tokens"], 1000)
        self.assertGreater(run["cost"], 0)
        with open(run["csv_path"], newline="") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 2)
        self.assertIn("nothing found", run["counts"])

    def test_stop_then_resume_finishes_without_reingesting(self):
        gate = {"hang": True}

        async def hang():
            if gate["hang"]:
                await asyncio.sleep(60)

        self.fake_stages(hang)
        r = runner.Run()
        run_id = r.start(self.list)
        for _ in range(200):  # wait until ingest stamped the batch
            if db.get_run(run_id)["batch_id"] is not None:
                break
            import time; time.sleep(0.02)
        r.stop()
        r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "stopped")

        gate["hang"] = False
        with patch.object(ingest, "ingest", side_effect=AssertionError("must not re-ingest")):
            r.resume(run_id)
            r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "finished")

    def _bad_do_not_email_list(self):
        path = self.tmp / "do_not_email.csv"
        path.write_text("no address here\n")
        p = patch.object(suppress, "DO_NOT_EMAIL", path)
        p.start()
        self.addCleanup(p.stop)

    def test_bad_do_not_email_list_is_named_as_the_failure(self):
        self.fake_stages()
        self._bad_do_not_email_list()
        r = runner.Run()
        run_id = r.start(self.list)
        r.join(10)
        run = db.get_run(run_id)
        self.assertEqual(run["state"], "failed")
        self.assertIn("Nothing was exported.", run["error"])
        self.assertIn("do_not_email.csv", run["error"])
        self.assertNotIn("none of it succeeded", run["error"])
        self.assertIsNone(r.snapshot()["csv_path"])

    def test_stopped_run_says_why_there_is_no_csv(self):
        async def hang():
            await asyncio.sleep(60)

        self.fake_stages(hang)
        self._bad_do_not_email_list()
        r = runner.Run()
        run_id = r.start(self.list)
        for _ in range(200):
            if r.snapshot()["stage"] == "crawl":
                break
            time.sleep(0.02)
        r.stop()
        r.join(10)
        run = db.get_run(run_id)
        self.assertEqual(run["state"], "stopped")
        self.assertIn("do_not_email.csv", run["error"])

    def test_excel_list_runs(self):
        self.fake_stages()
        book = Workbook()
        for row in (["url"], ["https://a.example.com"], ["https://b.example.com"]):
            book.active.append(row)
        path = self.tmp / "list.xlsx"
        book.save(path)
        r = runner.Run()
        run_id = r.start(path)
        r.join(10)
        run = db.get_run(run_id)
        self.assertEqual((run["state"], run["sites"], run["file_name"]), ("finished", 2, "list.xlsx"))

    def test_failed_preflight_fails_the_run(self):
        async def bad():
            return "No internet."
        with patch.object(analyze, "check_llm", bad):
            r = runner.Run()
            run_id = r.start(self.list)
            r.join(10)
        run = db.get_run(run_id)
        self.assertEqual((run["state"], run["error"]), ("failed", "No internet."))

    def test_unreadable_list_fails_and_cannot_be_resumed(self):
        r = runner.Run()
        run_id = r.start(self.tmp / "missing.csv")
        r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "failed")
        with self.assertRaises(ValueError):
            r.resume(run_id)

    def test_second_start_while_running_is_refused(self):
        async def hang():
            await asyncio.sleep(60)
        self.fake_stages(hang)
        r = runner.Run()
        r.start(self.list)
        with self.assertRaises(RuntimeError):
            r.start(self.list)
        r.stop()
        r.join(10)

    def hold(self, module, name):
        """Wrap a blocking stage: its first call waits for `release`. Records
        the thread of every call and how many calls ran at once."""
        real = getattr(module, name)
        seen = {"threads": [], "active": 0, "most": 0}
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def held(*args, **kwargs):
            seen["threads"].append(threading.current_thread().name)
            seen["active"] += 1
            seen["most"] = max(seen["most"], seen["active"])
            try:
                if not entered.is_set():
                    entered.set()
                    release.wait(10)
                return real(*args, **kwargs)
            finally:
                seen["active"] -= 1

        p = patch.object(module, name, held)
        p.start()
        self.addCleanup(p.stop)
        return entered, release, seen

    def test_stop_during_ingest_leaves_a_resumable_run(self):
        self.fake_stages()
        entered, release, seen = self.hold(ingest, "ingest")
        r = runner.Run()
        run_id = r.start(self.list)
        self.assertTrue(entered.wait(10))
        r.stop()
        r.stop()
        r.join(0.2)
        self.assertTrue(r.busy)  # the thread cannot be cancelled, so it is waited for
        release.set()
        r.join(10)
        run = db.get_run(run_id)
        self.assertEqual(run["state"], "stopped")
        self.assertIsNotNone(run["batch_id"])
        self.assertEqual(run["sites"], 2)

        r.resume(run_id)
        r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "finished")
        self.assertEqual(len(seen["threads"]), 1)

    def test_stop_during_export_never_overlaps_a_second_export(self):
        self.fake_stages()
        entered, release, seen = self.hold(export, "export")
        r = runner.Run()
        run_id = r.start(self.list)
        self.assertTrue(entered.wait(10))
        r.stop()
        r.stop()
        r.join(0.2)
        self.assertTrue(r.busy)
        self.assertEqual(len(seen["threads"]), 1)
        release.set()
        r.join(10)
        self.assertEqual(seen["most"], 1)
        self.assertEqual(db.get_run(run_id)["state"], "stopped")
        self.assertEqual(db.get_run(run_id)["sites"], 2)

    def test_repeated_cancels_still_wait_for_the_thread(self):
        release, done = threading.Event(), threading.Event()

        def work():
            release.wait(10)
            done.set()

        async def main():
            task = asyncio.create_task(runner._in_thread(work))
            for _ in range(3):
                await asyncio.sleep(0.01)
                task.cancel()
            await asyncio.sleep(0.01)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(done.is_set())

        asyncio.run(main())

    def test_ingest_and_export_run_off_the_event_loop_thread(self):
        self.fake_stages()
        seen = []
        for module, name in ((ingest, "ingest"), (export, "export")):
            entered, release, calls = self.hold(module, name)
            release.set()
            seen.append(calls)
        r = runner.Run()
        run_id = r.start(self.list)
        r.join(10)
        for calls in seen:
            self.assertEqual(len(calls["threads"]), 1)
            self.assertNotEqual(calls["threads"][0], f"run-{run_id}")

    def test_stop_writes_a_csv_of_the_finished_sites(self):
        self.fake_stages()
        reached = threading.Event()

        async def half_crawl(concurrency=None, on_progress=None, batch_id=None, run_id=None):
            with db.get_conn() as c:
                c.execute("UPDATE authors SET crawl_status='crawled', markdown='x', analyze_status='done', "
                          "author_emails='jane@a.example.com' WHERE url LIKE '%//a.%'")
            reached.set()
            await asyncio.sleep(60)

        with patch.object(crawl, "crawl", half_crawl):
            r = runner.Run()
            run_id = r.start(self.list)
            self.assertTrue(reached.wait(10))
            path = Path(db.get_run(run_id)["csv_path"])
            self.assertFalse(path.exists())
            r.stop()
            r.join(10)
        with path.open(newline="") as f:
            statuses = {row["url"]: row["status"] for row in csv.DictReader(f)}
        self.assertEqual(sorted(statuses.values()), ["check by hand", "ok"])
        self.assertEqual(r.snapshot()["csv_path"], str(path))

    def analyzed_with_addresses(self):
        """Fake stages that leave each site with an address to send to."""
        self.fake_stages()
        real = analyze.analyze

        async def with_addresses(concurrency=None, on_progress=None, batch_id=None, usage=None, run_id=None):
            await real(batch_id=batch_id, usage=usage)
            with db.get_conn() as c:
                c.execute("UPDATE authors SET author_emails='jane@a.example.com' WHERE url LIKE '%//a.%'")
                c.execute("UPDATE authors SET author_emails='john@b.example.com' WHERE url LIKE '%//b.%'")
            return 0

        p = patch.object(analyze, "analyze", with_addresses)
        p.start()
        self.addCleanup(p.stop)

    def recorded(self):
        with db.get_conn() as c:
            return sorted(r["address"] for r in c.execute("SELECT address FROM exported"))

    def mailing_list(self, run_id):
        with (self.tmp / "runs" / f"run-{run_id}-hypermail.csv").open(newline="") as f:
            return sorted(row["email"] for row in csv.DictReader(f))

    def test_stop_before_export_records_nothing_until_resumed_and_finished(self):
        self.analyzed_with_addresses()
        reached = threading.Event()

        async def hang_in_rescan(concurrency=None, on_progress=None, batch_id=None, run_id=None):
            reached.set()
            await asyncio.sleep(60)

        r = runner.Run()
        with patch.object(crawl, "rescan", hang_in_rescan):
            run_id = r.start(self.list)
            self.assertTrue(reached.wait(10))
            r.stop()
            r.join(10)
        both = ["jane@a.example.com", "john@b.example.com"]
        self.assertEqual(db.get_run(run_id)["state"], "stopped")
        self.assertEqual(self.mailing_list(run_id), both)
        self.assertEqual(self.recorded(), [])

        r.resume(run_id)
        r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "finished")
        self.assertEqual(self.recorded(), [])  # PR 2.1: a run never records; only an explicit save does

    def test_stop_during_export_records_nothing(self):
        self.analyzed_with_addresses()
        entered, release, seen = self.hold(export, "export")
        r = runner.Run()
        run_id = r.start(self.list)
        self.assertTrue(entered.wait(10))
        r.stop()
        release.set()  # the running export finishes and writes both files
        r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "stopped")
        self.assertEqual(len(self.mailing_list(run_id)), 2)
        self.assertEqual(self.recorded(), [])

    def test_stop_during_partial_export_of_a_failed_run_still_records(self):
        self.analyzed_with_addresses()

        async def abort(concurrency=None, on_progress=None, batch_id=None, usage=None, run_id=None):
            with db.get_conn() as c:
                c.execute("UPDATE authors SET crawl_status='crawled', analyze_status='done', "
                          "author_emails='jane@a.example.com' WHERE url LIKE '%//a.%'")
            return analyze.ABORTED

        entered, release, seen = self.hold(export, "export")
        with patch.object(analyze, "analyze", abort):
            r = runner.Run()
            run_id = r.start(self.list)
            self.assertTrue(entered.wait(10))
            r.stop()
            release.set()
            r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "failed")
        self.assertEqual(self.recorded(), [])  # PR 2.1: a run never records
