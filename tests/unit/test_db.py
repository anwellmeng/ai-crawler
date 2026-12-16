import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import db


def _temp_db():
    """Return a (TemporaryDirectory, Path) pair for an isolated test DB."""
    tmp = tempfile.TemporaryDirectory()
    return tmp, Path(tmp.name) / "test.db"


class TestInitDb(unittest.TestCase):
    def test_init_db_creates_schema(self):
        tmp, db_path = _temp_db()
        with tmp, patch.object(db, "DB_PATH", db_path):
            db.init_db()
            with db.get_conn() as conn:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(authors)").fetchall()
                }
        expected = {
            "url", "crawl_status", "markdown", "crawl_error",
            "analyze_status", "analyze_error", "emails", "contact_links",
            "author_emails", "rep_emails", "check_emails", "page_status",
            "contact_page_url", "email_pages", "rescanned", "batch_id", "created_at", "updated_at",
        }
        self.assertTrue(expected.issubset(cols))

    def test_init_db_idempotent(self):
        tmp, db_path = _temp_db()
        with tmp, patch.object(db, "DB_PATH", db_path):
            db.init_db()
            db.init_db()  # second call must not raise

    def test_migrates_pre_batch_database(self):
        """A legacy DB without batch_id is migrated and its rows folded into batch 0."""
        tmp, db_path = _temp_db()
        with tmp, patch.object(db, "DB_PATH", db_path):
            # Simulate a pre-batch schema: the real columns, minus batch_id.
            with db.get_conn() as conn:
                conn.execute(
                    """CREATE TABLE authors (
                           url            TEXT PRIMARY KEY,
                           crawl_status   TEXT NOT NULL DEFAULT 'pending',
                           analyze_status TEXT NOT NULL DEFAULT 'pending'
                       )"""
                )
                conn.execute("INSERT INTO authors (url) VALUES ('https://legacy.com/')")

            db.init_db()  # should ALTER TABLE and backfill

            with db.get_conn() as conn:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(authors)")}
                batch = conn.execute(
                    "SELECT batch_id FROM authors WHERE url = 'https://legacy.com/'"
                ).fetchone()[0]
        self.assertLessEqual({"batch_id", "author_emails", "rescanned"}, cols)
        self.assertEqual(batch, 0)


class TestGetConn(unittest.TestCase):
    def test_commits_on_success(self):
        tmp, db_path = _temp_db()
        with tmp, patch.object(db, "DB_PATH", db_path):
            db.init_db()
            with db.get_conn() as conn:
                conn.execute("INSERT INTO authors (url) VALUES (?)", ("https://example.com/",))
            with db.get_conn() as conn:
                row = conn.execute("SELECT url FROM authors").fetchone()
        self.assertEqual(row["url"], "https://example.com/")

    def test_rollback_on_exception(self):
        tmp, db_path = _temp_db()
        with tmp, patch.object(db, "DB_PATH", db_path):
            db.init_db()
            try:
                with db.get_conn() as conn:
                    conn.execute("INSERT INTO authors (url) VALUES (?)", ("https://example.com/",))
                    raise RuntimeError("simulated failure")
            except RuntimeError:
                pass
            with db.get_conn() as conn:
                count = conn.execute("SELECT COUNT(*) FROM authors").fetchone()[0]
        self.assertEqual(count, 0)

    def test_row_factory_named_access(self):
        tmp, db_path = _temp_db()
        with tmp, patch.object(db, "DB_PATH", db_path):
            db.init_db()
            with db.get_conn() as conn:
                conn.execute("INSERT INTO authors (url) VALUES (?)", ("https://example.com/",))
            with db.get_conn() as conn:
                row = conn.execute("SELECT url, crawl_status FROM authors").fetchone()
        self.assertEqual(row["url"], "https://example.com/")
        self.assertEqual(row["crawl_status"], "pending")


class TestRuns(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.object(db, "DB_PATH", Path(self._tmp.name) / "test.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()

    def test_init_db_twice_keeps_runs(self):
        run_id = db.create_run("authors.csv")
        db.init_db()
        self.assertEqual(db.get_run(run_id)["file_name"], "authors.csv")

    def test_a_new_run_is_running_and_can_be_updated(self):
        run_id = db.create_run("authors.csv")
        self.assertEqual(db.get_run(run_id)["state"], "running")
        db.update_run(run_id, state="finished", cost=0.25, input_tokens=5, csv_path="x.csv")
        row = db.get_run(run_id)
        self.assertEqual((row["state"], row["cost"], row["input_tokens"], row["csv_path"]),
                         ("finished", 0.25, 5, "x.csv"))
        with self.assertRaises(ValueError):
            db.update_run(run_id, file_name="other")

    def test_list_runs_newest_first(self):
        first, second = db.create_run("a.csv"), db.create_run("b.csv")
        self.assertEqual([r["id"] for r in db.list_runs()], [second, first])

    def test_init_db_leaves_a_running_run_alone_but_stop_orphaned_runs_stops_it(self):
        running, finished = db.create_run("a.csv"), db.create_run("b.csv")
        db.update_run(finished, state="finished")
        db.init_db()
        self.assertEqual(db.get_run(running)["state"], "running")
        self.assertEqual(db.stop_orphaned_runs(), 1)
        self.assertEqual((db.get_run(running)["state"], db.get_run(finished)["state"]), ("stopped", "finished"))
        self.assertIsNotNone(db.get_run(running)["ended_at"])


if __name__ == "__main__":
    unittest.main()
