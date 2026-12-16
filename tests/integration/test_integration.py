import argparse
import asyncio
import csv
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from author_crawler import db
from author_crawler import ingest
from author_crawler import crawl
from author_crawler import analyze
from author_crawler import export
from author_crawler import pipeline
from tests.fakes import fake_anthropic, reply
from tests.integration import AUTHOR_URLS, make_authors_csv

FAKE_MARKDOWN = (
    "Welcome to my author website. For speaking engagements and media inquiries, "
    "email me at jane@janedoe.test or use the contact form at https://janedoe.test/contact. "
    "I write award-winning fiction and non-fiction for readers of all ages. "
) * 3
FAKE_REPLY = reply([("jane@janedoe.test", "author")], ["https://janedoe.test/contact"])


class FakeCrawler:
    async def arun(self, url, config=None):
        return SimpleNamespace(
            success=True,
            markdown=FAKE_MARKDOWN,
            links={"internal": [], "external": []},
            status_code=200,
            redirected_url=None,
            error_message="",
        )


def _make_crawler_ctx():
    class FakeCtx:
        def __init__(self, config=None):
            pass
        async def __aenter__(self):
            return FakeCrawler()
        async def __aexit__(self, *_):
            return False
    return FakeCtx


class TestFullPipeline(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "test.db"
        self.csv_path = self.tmp / "authors.csv"
        make_authors_csv(self.csv_path)

    def tearDown(self):
        self._tmp.cleanup()

    def _all_rows(self):
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                return conn.execute("SELECT * FROM authors").fetchall()

    def test_full_pipeline(self):
        # ── Stage 1: ingest ───────────────────────────────────────────────────
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(ingest, "AUTHORS_CSV", self.csv_path):
            result = ingest.ingest()
        self.assertEqual(result, 0)

        rows = self._all_rows()
        self.assertEqual(len(rows), len(AUTHOR_URLS))
        self.assertEqual({r["url"] for r in rows}, set(AUTHOR_URLS))
        for row in rows:
            self.assertEqual(row["crawl_status"], "pending")

        # ── Stage 2: crawl ────────────────────────────────────────────────────
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(crawl, "AsyncWebCrawler", _make_crawler_ctx()):
            result = asyncio.run(crawl.crawl())
        self.assertEqual(result, 0)

        rows = self._all_rows()
        for row in rows:
            self.assertEqual(row["crawl_status"], "crawled")
            self.assertIsNotNone(row["markdown"])

        # ── Stage 3: analyze ──────────────────────────────────────────────────
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(analyze, "AsyncAnthropic", fake_anthropic(FAKE_REPLY)):
            result = asyncio.run(analyze.analyze())
        self.assertEqual(result, 0)

        rows = self._all_rows()
        for row in rows:
            self.assertEqual(row["analyze_status"], "done")
            self.assertIn("jane@janedoe.test", row["author_emails"])
            self.assertIn("https://janedoe.test/contact", row["contact_links"])

        # ── Stage 4: export ───────────────────────────────────────────────────
        out_csv = self.tmp / "export.csv"
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(export, "AUTHORS_CONTACTS_CSV", out_csv):
            result = export.export()
        self.assertEqual(result, 0)

        self.assertTrue(out_csv.exists())
        with out_csv.open() as f:
            exported = list(csv.DictReader(f))
        self.assertEqual(len(exported), len(AUTHOR_URLS))
        exported_urls = {r["url"] for r in exported}
        self.assertEqual(exported_urls, set(AUTHOR_URLS))
        # Every site got the same reply; only the first row may send to that address.
        self.assertEqual(exported[0]["author_emails"], "jane@janedoe.test")
        for row in exported:
            self.assertEqual(row["contact_links"], "https://janedoe.test/contact")
        for row in exported[1:]:
            self.assertEqual(row["author_emails"], "")

    def test_pipeline_is_resumable(self):
        """Re-running each stage leaves already-processed rows untouched."""
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(ingest, "AUTHORS_CSV", self.csv_path):
            ingest.ingest()
            ingest.ingest()  # second run must not duplicate rows

        rows = self._all_rows()
        self.assertEqual(len(rows), len(AUTHOR_URLS))

        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(crawl, "AsyncWebCrawler", _make_crawler_ctx()):
            asyncio.run(crawl.crawl())
            asyncio.run(crawl.crawl())  # second run crawls nothing

        rows = self._all_rows()
        for row in rows:
            self.assertEqual(row["crawl_status"], "crawled")

    def test_cmd_run_end_to_end(self):
        """pipeline.cmd_run drives all four stages through one call."""
        out_csv = self.tmp / "export.csv"

        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(ingest, "AUTHORS_CSV", self.csv_path), \
             patch.object(crawl, "AsyncWebCrawler", _make_crawler_ctx()), \
             patch.object(analyze, "AsyncAnthropic", fake_anthropic(FAKE_REPLY)), \
             patch.object(export, "AUTHORS_CONTACTS_CSV", out_csv):
            result = pipeline.cmd_run(argparse.Namespace(input=None, all=False, concurrency=None))

        self.assertEqual(result, 0)
        self.assertTrue(out_csv.exists())

        with out_csv.open() as f:
            exported = list(csv.DictReader(f))
        self.assertEqual(len(exported), len(AUTHOR_URLS))
        for row in exported:
            self.assertIn(row["url"], AUTHOR_URLS)
            self.assertEqual(row["contact_links"], "https://janedoe.test/contact")
        self.assertEqual(exported[0]["author_emails"], "jane@janedoe.test")
        self.assertEqual([r["author_emails"] for r in exported[1:]], [""] * (len(exported) - 1))

    def test_cmd_run_aborts_on_stage_failure(self):
        """cmd_run stops and returns non-zero if any stage fails."""
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(ingest, "AUTHORS_CSV", self.tmp / "nonexistent.csv"), \
             patch.object(pipeline, "_preflight", return_value=True):
            result = pipeline.cmd_run(argparse.Namespace(input=None, all=False, concurrency=None))

        self.assertNotEqual(result, 0)
        # crawl never ran — all rows still pending (table is empty in this case)
        rows = self._all_rows()
        self.assertEqual(len(rows), 0)


if __name__ == "__main__":
    unittest.main()
