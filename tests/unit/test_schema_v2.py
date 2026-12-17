"""Schema v2: snapshots, the reconcile, crawled_at, reset."""

import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from author_crawler import analyze, crawl, db, pipeline
from author_crawler.emails import page_marker
from tests.fakes import fake_anthropic, message, reply

A = "https://a.test/"
CONTACT = "https://a.test/contact"
PAGES = (page_marker(A) + "Welcome to my author website, I write novels and essays for a living. "
         "Write to hello@a.test for events and talks and the like.\n\n"
         + page_marker(CONTACT) + "Press: press@a.test is my publicist. Thank you for reading "
         "my page and all the others as well, truly.")


class V2Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        p = patch.object(db, "DB_PATH", self.tmp / "x.db")
        p.start()
        self.addCleanup(p.stop)
        db.init_db()

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def add(self, url, **cols):
        cols = {"crawl_status": "crawled", **cols}
        with db.get_conn() as conn:
            conn.execute(f"INSERT INTO authors (url, {', '.join(cols)}) VALUES (?{', ?' * len(cols)})",
                         (url, *cols.values()))


class SnapshotTest(V2Base):
    def test_fresh_database_is_v2_without_backup(self):
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 4)
        self.assertFalse((self.tmp / "backups").exists())

    def test_mark_done_stores_the_snapshot_beside_authors(self):
        self.add(A, markdown=PAGES, crawl_error="blocked: x")
        with db.get_conn() as conn:
            conn.execute("UPDATE authors SET crawled_at = '2026-01-02 03:04:05' WHERE url = ?", (A,))
        analyze._mark_done(A, ["hello@a.test"], ["press@a.test"], ["x@a.test"],
                           ["https://a.test/#contact"], "ok", "", [A, CONTACT],
                           {"hello@a.test": A}, 1200, 80)
        (author,) = self.q("SELECT * FROM authors")
        (snap,) = self.q("SELECT * FROM site_results")
        for column in ("author_emails", "rep_emails", "check_emails", "contact_links", "page_status",
                       "contact_page_url", "email_pages"):
            self.assertEqual(snap[column], author[column], column)
        self.assertEqual(snap["crawled_at"], "2026-01-02 03:04:05")
        self.assertEqual(snap["crawl_note"], "blocked: x")
        self.assertEqual(json.loads(snap["email_sources"]), {"hello@a.test": A})
        self.assertEqual((snap["input_tokens"], snap["output_tokens"], snap["legacy"]), (1200, 80, 0))
        self.assertIsNotNone(snap["analyzed_at"])

    def test_analyze_records_the_page_of_each_address_and_the_tokens_of_the_site(self):
        self.add(A, markdown=PAGES, analyze_status="pending")
        msg = message(reply([("hello@a.test", "author"), ("press@a.test", "rep"),
                             ("ghost@a.test", "author")]))
        msg.usage = SimpleNamespace(input_tokens=900, output_tokens=40)
        with patch.object(analyze, "AsyncAnthropic", fake_anthropic(message_=msg)):
            usage = analyze.Usage()
            asyncio.run(analyze.analyze(usage=usage))
        (snap,) = self.q("SELECT * FROM site_results")
        sources = json.loads(snap["email_sources"])
        # ghost@ is on no page: it is not verified, so it is in no list and has no source.
        self.assertEqual(sources["hello@a.test"], A)
        self.assertEqual(sources["press@a.test"], CONTACT)
        self.assertNotIn("ghost@a.test", sources)
        self.assertEqual((snap["input_tokens"], snap["output_tokens"]), (900, 40))
        self.assertEqual((usage.input_tokens, usage.output_tokens), (900, 40))

    def test_no_markers_means_empty_sources(self):
        self.assertEqual(analyze._email_sources(["a@example.com"], "plain a@example.com"), {})

    def test_a_failed_analysis_adds_no_snapshot(self):
        self.add(A, markdown=PAGES, analyze_status="pending")
        with patch.object(analyze, "AsyncAnthropic", fake_anthropic("not json")):
            asyncio.run(analyze.analyze())
        self.assertEqual(self.q("SELECT * FROM site_results"), [])

    def test_crawled_at_is_set_by_a_successful_crawl_only(self):
        self.add("https://b.example.com/", crawl_status="pending")
        crawl._mark_crawl_failed("https://b.example.com/", "down")
        self.assertIsNone(self.q("SELECT crawled_at FROM authors")[0]["crawled_at"])
        crawl._mark_crawled("https://b.example.com/", "text", None)
        self.assertIsNotNone(self.q("SELECT crawled_at FROM authors")[0]["crawled_at"])


class ReconcileTest(V2Base):
    def test_legacy_snapshots_once_and_again_after_older_code_changed_a_row(self):
        self.add(A, analyze_status="done", author_emails="a@a.test", rep_emails="",
                 check_emails="", contact_links="", page_status="ok", crawl_error="n")
        self.add("https://nothing.example.com/", analyze_status="done")  # NULL: never analyzed by the model
        self.add("https://p.example.com/", analyze_status="pending", author_emails="x@p.example.com")
        db.init_db()
        (snap,) = self.q("SELECT * FROM site_results")
        self.assertEqual((snap["url"], snap["legacy"], snap["author_emails"], snap["crawl_note"]),
                         (A, 1, "a@a.test", "n"))
        self.assertIsNone(snap["crawled_at"])
        self.assertIsNone(snap["analyzed_at"])
        self.assertIsNone(snap["email_sources"])
        db.init_db()
        self.assertEqual(len(self.q("SELECT * FROM site_results")), 1)
        with db.get_conn() as conn:  # older code re-analysed the site
            conn.execute("UPDATE authors SET author_emails = 'b@a.test' WHERE url = ?", (A,))
        db.init_db()
        db.init_db()
        self.assertEqual([r["author_emails"] for r in self.q("SELECT * FROM site_results ORDER BY id")],
                         ["a@a.test", "b@a.test"])

    def test_a_row_new_code_just_analysed_adds_nothing(self):
        self.add(A, markdown=PAGES)
        analyze._mark_done(A, ["hello@a.test"], [], [], [], "ok", "", [A], {}, 0, 0)
        db.init_db()
        self.assertEqual(len(self.q("SELECT * FROM site_results")), 1)


class ResetTest(V2Base):
    def test_reset_clears_snapshots_and_pins_but_keeps_runs(self):
        self.add(A, markdown=PAGES)
        analyze._mark_done(A, ["hello@a.test"], [], [], [], "ok", "", [A], {}, 0, 0)
        run_id = db.create_run("l.csv")
        with db.get_conn() as conn:
            conn.execute("INSERT INTO run_sites VALUES (?, ?, 0, 1, '2026-01-01 00:00:00', 'err')", (run_id, A))
            conn.execute("INSERT INTO run_sources (run_id, url, position) VALUES (?, ?, 0)", (run_id, A))
        with patch("builtins.input", return_value="y"), patch("sys.stdin.isatty", return_value=True):
            self.assertEqual(pipeline.cmd_reset(SimpleNamespace(hard=False, yes=True)), 0)
        self.assertEqual(self.q("SELECT * FROM site_results"), [])
        (site,) = self.q("SELECT * FROM run_sites")
        self.assertEqual((site["result_id"], site["refresh_requested_at"], site["refresh_error"]),
                         (None, None, None))
        self.assertEqual(len(self.q("SELECT * FROM run_sources")), 1)
        self.assertEqual(len(self.q("SELECT * FROM runs")), 1)
        self.assertIsNone(self.q("SELECT crawled_at FROM authors")[0]["crawled_at"])
