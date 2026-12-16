import csv
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from author_crawler import db
from author_crawler import export
from author_crawler import ingest

AUTHOR_URLS = [
    "https://example.com",
    "https://example.org",
]


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        for row in rows:
            writer.writerow(row)


class TestIngest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "test.db"
        self.csv_path = self.tmp / "authors.csv"

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self):
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(ingest, "AUTHORS_CSV", self.csv_path):
            return ingest.ingest()

    def _rows(self):
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                return conn.execute("SELECT * FROM authors").fetchall()

    def test_ingest_five_urls(self):
        _write_csv(self.csv_path, [[u] for u in AUTHOR_URLS])
        result = self._run()
        self.assertEqual(result, 0)
        rows = self._rows()
        self.assertEqual(len(rows), len(AUTHOR_URLS))
        for row in rows:
            self.assertEqual(row["crawl_status"], "pending")

    def test_ingest_skips_header_row(self):
        _write_csv(self.csv_path, [["url"]] + [[u] for u in AUTHOR_URLS])
        self._run()
        rows = self._rows()
        self.assertEqual(len(rows), len(AUTHOR_URLS))
        urls = {r["url"] for r in rows}
        self.assertNotIn("url", urls)

    def test_ingest_idempotent(self):
        _write_csv(self.csv_path, [[u] for u in AUTHOR_URLS])
        self._run()
        self._run()
        rows = self._rows()
        self.assertEqual(len(rows), len(AUTHOR_URLS))

    def test_ingest_preserves_crawl_status(self):
        _write_csv(self.csv_path, [[AUTHOR_URLS[0]]])
        self._run()
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                conn.execute(
                    "UPDATE authors SET crawl_status = 'crawled' WHERE url = ?",
                    (AUTHOR_URLS[0],),
                )
        self._run()
        rows = self._rows()
        self.assertEqual(rows[0]["crawl_status"], "crawled")

    def test_first_ingest_stamps_batch_one(self):
        _write_csv(self.csv_path, [[u] for u in AUTHOR_URLS])
        self._run()
        rows = self._rows()
        self.assertTrue(all(r["batch_id"] == 1 for r in rows))

    def test_second_ingest_of_new_file_increments_batch(self):
        _write_csv(self.csv_path, [[AUTHOR_URLS[0]]])
        self._run()  # batch 1
        _write_csv(self.csv_path, [[AUTHOR_URLS[1]]])
        self._run()  # batch 2
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                b1 = conn.execute(
                    "SELECT batch_id FROM authors WHERE url = ?", (AUTHOR_URLS[0],)
                ).fetchone()[0]
                b2 = conn.execute(
                    "SELECT batch_id FROM authors WHERE url = ?", (AUTHOR_URLS[1],)
                ).fetchone()[0]
        self.assertEqual(b1, 1)
        self.assertEqual(b2, 2)

    def test_reingest_restamps_existing_url_to_latest_batch(self):
        # An existing URL re-fed in a later run moves to the newest batch,
        # but keeps its crawl progress.
        _write_csv(self.csv_path, [[AUTHOR_URLS[0]]])
        self._run()  # batch 1
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                conn.execute(
                    "UPDATE authors SET crawl_status = 'crawled' WHERE url = ?",
                    (AUTHOR_URLS[0],),
                )
        _write_csv(self.csv_path, [[AUTHOR_URLS[1]], [AUTHOR_URLS[0]]])
        self._run()  # batch 2 — claims both
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                row = conn.execute(
                    "SELECT batch_id, crawl_status FROM authors WHERE url = ?",
                    (AUTHOR_URLS[0],),
                ).fetchone()
        self.assertEqual(row["batch_id"], 2)
        self.assertEqual(row["crawl_status"], "crawled")

    def test_ingest_missing_csv(self):
        result = self._run()
        self.assertEqual(result, 1)

    def test_ingest_skips_blocked_domains(self):
        blocked = [
            "https://www.amazon.com/dp/B001234",
            "https://amzn.to/abc123",
            "https://a.co/xyz",
            "https://facebook.com/authorname",
            "https://m.instagram.com/author",
            "https://twitter.com/author",
            "https://x.com/author",
            "https://linkedin.com/in/author",
            "https://youtube.com/channel/abc",
            "https://tiktok.com/@author",
            "https://pinterest.com/author",
            "https://goodreads.com/author/show/123",
        ]
        _write_csv(self.csv_path, [[u] for u in blocked] + [["https://example.com"]])
        self._run()
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["url"], "https://example.com")

    def test_ingest_blocked_domains_not_counted_as_skipped(self, capsys=None):
        _write_csv(self.csv_path, [
            ["https://amazon.com/dp/B001"],
            ["https://example.com"],
        ])
        result = self._run()
        self.assertEqual(result, 0)
        rows = self._rows()
        self.assertEqual(len(rows), 1)


class TestInputCleaning(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.csv_path = Path(self._tmp.name) / "winners.csv"
        patcher = patch.object(db, "DB_PATH", Path(self._tmp.name) / "test.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()

    def _ingest(self, *rows, encoding="utf-8"):
        with self.csv_path.open("w", newline="", encoding=encoding) as f:
            csv.writer(f).writerows([r if isinstance(r, list) else [r] for r in rows])
        out = StringIO()
        with redirect_stdout(out):
            code = ingest.ingest(self.csv_path)
        return code, out.getvalue()

    def _rows(self):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM authors ORDER BY rowid")]

    def _urls(self):
        return [r["url"] for r in self._rows()]

    def test_one_page_spelled_many_ways_is_one_author(self):
        code, printed = self._ingest("https://JaneDoe.test/", "http://www.janedoe.test", "https://janedoe.test/#top",
                                     "https://janedoe.test/?utm_source=x")
        self.assertEqual((code, self._urls()), (0, ["https://janedoe.test/"]))
        self.assertIn("Ingested 1 new", printed)
        self.assertIn("3 repeated", printed)
        self.assertIn("0 already in database", printed)

    def test_matches_an_old_row_stored_as_it_was_written(self):
        # Inserting it again would crawl and mail the author twice.
        with db.get_conn() as conn:
            conn.execute("INSERT INTO authors (url, crawl_status, batch_id) VALUES ('https://www.JaneDoe.test.', 'crawled', 1)")
            conn.execute("INSERT INTO authors (url, batch_id) VALUES ('http://[broken', 1)")
        _, printed = self._ingest("http://janedoe.test/")
        row = self._rows()[0]
        self.assertEqual(len(self._rows()), 2)
        self.assertEqual((row["url"], row["crawl_status"], row["batch_id"]), ("https://www.JaneDoe.test.", "crawled", 2))
        self.assertIn("1 already in database", printed)

    def test_single_page_app_routes_are_different_pages(self):
        self._ingest("https://awards.test/#!/A/p/1", "https://awards.test/#!/B/p/2")
        self.assertEqual(len(self._urls()), 2)

    def test_reports_cells_that_are_not_one_address(self):
        bad = ["https://a.test/ also  https://www.b.test/x", "https://a.test,https://b.test", "https://a.test,",
               "janedoe.test", "jane@janedoe.test", "ftp://a.test/", "https://localhost/", "n/a", "http://[x"]
        code, printed = self._ingest("url", *bad, "https://good.test/?next=https://x.test/")
        self.assertEqual((code, self._urls()), (0, ["https://good.test/?next=https://x.test/"]))
        self.assertIn(f"{len(bad)} unusable", printed)
        self.assertIn("line 2: https://a.test/ also", printed)
        self.assertIn("line 5: janedoe.test", printed)

    def test_long_lists_of_bad_cells_are_cut(self):
        _, printed = self._ingest("url", *["n/a"] * 13, "https://good.test/")
        self.assertEqual(printed.count("  line "), 10)
        self.assertIn("and 3 more", printed)

    def test_first_row_without_header_is_never_lost(self):
        _, printed = self._ingest("janedoe.test", "https://good.test/")
        self.assertIn("line 1: janedoe.test", printed)
        self._ingest("https://first.test/", "https://second.test/", encoding="utf-8-sig")  # Excel
        self.assertIn("https://first.test/", self._urls())

    def test_refuses_an_export(self):
        for header in (["url", "emails", "contact_links"], export._COLUMNS):
            with self.subTest(header):
                code, printed = self._ingest(header, ["https://a.test/"] + [""] * (len(header) - 1))
                self.assertEqual((code, self._rows()), (1, []))
                self.assertIn("export", printed)

    def test_nothing_usable_stops_before_exporting_the_last_list(self):
        self._ingest("https://a.test/")
        for rows in (["url"], [], ["url", "n/a"], ["https://bookshop.org/p/1"]):
            with self.subTest(rows):
                code, printed = self._ingest(*rows)
                self.assertEqual(code, 1)
                self.assertIn("no usable URL", printed)
        self.assertIn("1 blocked", printed)
        self.assertEqual([r["batch_id"] for r in self._rows()], [1])

    def _source(self):
        (row,) = self._rows()
        return row["source_award"], row["source_url"]

    def test_records_the_award_page(self):
        self._ingest(["author_website_url", "page"], ["https://a.test/", "https://www.award.test/w/1"],
                     ["https://www.a.test", "https://award.test/w/2"])
        self.assertEqual(self._source(), ("award.test", "https://www.award.test/w/1"))

    def test_without_an_award_page_the_file_name_is_the_source(self):
        self._ingest("https://a.test/")
        self.assertEqual(self._source(), ("winners", None))

    def test_latest_award_wins_but_never_erases_a_page(self):
        self._ingest("https://a.test/")
        self._ingest(["https://a.test/", "https://one.test/w"])
        self.assertEqual(self._source(), ("one.test", "https://one.test/w"))
        self._ingest(["https://a.test/", "https://two.test/w"])
        self.assertEqual(self._source(), ("two.test", "https://two.test/w"))
        self._ingest(["https://a.test/", "Fiction"])
        self.assertEqual(self._source(), ("two.test", "https://two.test/w"))


class TestIngestCustomPath(unittest.TestCase):
    """Tests for the csv_path argument added to ingest()."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "test.db"

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, csv_path):
        with patch.object(db, "DB_PATH", self.db_path):
            return ingest.ingest(csv_path)

    def _rows(self):
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                return conn.execute("SELECT url FROM authors").fetchall()

    def test_custom_path_ingests_urls(self):
        custom = self.tmp / "my_authors.csv"
        _write_csv(custom, [["https://example.com"], ["https://example.org"]])
        result = self._run(custom)
        self.assertEqual(result, 0)
        urls = {r["url"] for r in self._rows()}
        self.assertEqual(urls, {"https://example.com", "https://example.org"})

    def test_custom_path_missing_returns_error(self):
        missing = self.tmp / "nonexistent.csv"
        result = self._run(missing)
        self.assertEqual(result, 1)

    def test_custom_path_string_accepted(self):
        custom = self.tmp / "str_path.csv"
        _write_csv(custom, [["https://example.com"]])
        result = self._run(str(custom))
        self.assertEqual(result, 0)
        self.assertEqual(len(self._rows()), 1)

    def test_custom_path_does_not_require_default_csv(self):
        """Passing a custom path should not fall back to AUTHORS_CSV."""
        custom = self.tmp / "custom.csv"
        _write_csv(custom, [["https://example.com"]])
        fake_default = self.tmp / "authors.csv"
        # fake_default intentionally not created
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(ingest, "AUTHORS_CSV", fake_default):
            result = ingest.ingest(custom)
        self.assertEqual(result, 0)

    def test_none_falls_back_to_default(self):
        default = self.tmp / "authors.csv"
        _write_csv(default, [["https://example.com"]])
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(ingest, "AUTHORS_CSV", default):
            result = ingest.ingest(None)
        self.assertEqual(result, 0)
        self.assertEqual(len(self._rows()), 1)


if __name__ == "__main__":
    unittest.main()
