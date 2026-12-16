import asyncio
import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import analyze, crawl, db, ingest, runner


async def _none():
    return None


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for p in (patch.object(db, "DB_PATH", self.tmp / "x.db"),
                  patch.object(runner, "RUNS_DIR", self.tmp / "runs"),
                  patch.object(analyze, "check_llm", lambda: _none()),
                  patch.object(crawl, "check_browser", lambda: _none())):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        self.list = self.tmp / "list.csv"
        self.list.write_text("url\nhttps://a.example.com\nhttps://b.example.com\n")

    def fake_stages(self, crawl_hook=None):
        async def fake_crawl(concurrency=None, on_progress=None, batch_id=None):
            if crawl_hook:
                await crawl_hook()
            with db.get_conn() as c:
                c.execute("UPDATE authors SET crawl_status='crawled', markdown='x' WHERE batch_id=?", (batch_id,))
            on_progress("crawl", 2, 2)
            return 0

        async def fake_analyze(concurrency=None, on_progress=None, batch_id=None, usage=None):
            usage.input_tokens += 1000
            usage.output_tokens += 200
            with db.get_conn() as c:
                c.execute("UPDATE authors SET analyze_status='done', author_emails='' WHERE batch_id=?", (batch_id,))
            return 0

        async def fake_rescan(concurrency=None, on_progress=None, batch_id=None):
            return 0

        for p in (patch.object(crawl, "crawl", fake_crawl), patch.object(analyze, "analyze", fake_analyze),
                  patch.object(crawl, "rescan", fake_rescan)):
            p.start()
            self.addCleanup(p.stop)

    def test_full_run_writes_csv_cost_and_state(self):
        self.fake_stages()
        r = runner.Runner()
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
        r = runner.Runner()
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

    def test_failed_preflight_fails_the_run(self):
        async def bad():
            return "No internet."
        with patch.object(analyze, "check_llm", bad):
            r = runner.Runner()
            run_id = r.start(self.list)
            r.join(10)
        run = db.get_run(run_id)
        self.assertEqual((run["state"], run["error"]), ("failed", "No internet."))

    def test_unreadable_list_fails_and_cannot_be_resumed(self):
        r = runner.Runner()
        run_id = r.start(self.tmp / "missing.csv")
        r.join(10)
        self.assertEqual(db.get_run(run_id)["state"], "failed")
        with self.assertRaises(ValueError):
            r.resume(run_id)

    def test_second_start_while_running_is_refused(self):
        async def hang():
            await asyncio.sleep(60)
        self.fake_stages(hang)
        r = runner.Runner()
        r.start(self.list)
        with self.assertRaises(runner.RunnerBusy):
            r.start(self.list)
        r.stop()
        r.join(10)
