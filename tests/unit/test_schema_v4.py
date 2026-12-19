"""Schema v4: the collection history tables, added stepwise from v3 with no backup."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import db

V4_TABLES = {"collections", "collection_sites"}


class SchemaV4Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        p = patch.object(db, "DB_PATH", self.tmp / "x.db")
        p.start()
        self.addCleanup(p.stop)

    def tables(self):
        with db.get_conn() as conn:
            return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    def version(self):
        with db.get_conn() as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0]

    def test_a_new_database_is_current(self):
        db.init_db()
        self.assertEqual(self.version(), 5)
        self.assertEqual(db.SCHEMA_VERSION, 5)
        self.assertLessEqual(V4_TABLES, self.tables())

    def test_v3_database_gets_the_tables_without_a_backup_and_keeps_its_data(self):
        db.init_db()
        with db.get_conn() as conn:   # what PR 2.x left: v3, none of the v4 tables
            for t in V4_TABLES:
                conn.execute(f"DROP TABLE {t}")
            conn.execute("INSERT INTO authors (url) VALUES ('https://a.test/')")
            conn.execute("INSERT INTO run_exclusions (run_id, address) VALUES (1, 'a@x.test')")
            conn.execute("PRAGMA user_version = 3")
        self.assertFalse(V4_TABLES & self.tables())
        db.init_db()
        self.assertLessEqual(V4_TABLES, self.tables())
        self.assertEqual(self.version(), 5)
        self.assertFalse((self.tmp / "backups").exists())
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM authors").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM run_exclusions").fetchone()[0], 1)

    def test_init_twice_changes_nothing(self):
        db.init_db()
        with db.get_conn() as conn:
            conn.execute("INSERT INTO collections (award_id, edition_key, state) VALUES ('a', 'k', 'complete')")
            conn.execute("INSERT INTO collection_sites (collection_id, url, position) VALUES (1, 'https://x.test/', 0)")
        db.init_db()
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0], 1)
            row = conn.execute("SELECT * FROM collection_sites").fetchone()
            self.assertEqual(row["source_url"], "")
            self.assertEqual(conn.execute("SELECT sample FROM collections").fetchone()[0], 0)
        self.assertEqual(self.version(), 5)

    def test_collection_sites_key_is_collection_url_and_source(self):
        import sqlite3
        db.init_db()
        with db.get_conn() as conn:
            conn.execute("INSERT INTO collection_sites VALUES (1, 'https://x.test/', 's1', 0)")
            conn.execute("INSERT INTO collection_sites VALUES (1, 'https://x.test/', 's2', 1)")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO collection_sites VALUES (1, 'https://x.test/', 's1', 2)")
