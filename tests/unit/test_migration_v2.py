"""A database made before schema v2 is backed up and migrated; old runs get lists."""

import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import db

# The tables as the code before schema v2 created them (db.py, with its added columns).
V1_SCHEMA = """
CREATE TABLE authors (
    url TEXT PRIMARY KEY,
    crawl_status TEXT NOT NULL DEFAULT 'pending', markdown TEXT, crawl_error TEXT,
    analyze_status TEXT NOT NULL DEFAULT 'pending', analyze_error TEXT, emails TEXT,
    author_emails TEXT, rep_emails TEXT, check_emails TEXT, contact_links TEXT, page_status TEXT,
    contact_page_url TEXT, email_pages TEXT, rescanned INTEGER DEFAULT 0, batch_id INTEGER,
    source_award TEXT, source_url TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE exported (address TEXT PRIMARY KEY, batch_id INTEGER, first_exported_at TEXT);
CREATE INDEX idx_crawl_status ON authors (crawl_status);
CREATE INDEX idx_analyze_status ON authors (analyze_status);
CREATE INDEX idx_batch_id ON authors (batch_id);
CREATE TABLE runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, file_name TEXT, name TEXT, batch_id INTEGER,
    state TEXT NOT NULL DEFAULT 'running', started_at TEXT NOT NULL DEFAULT (datetime('now')),
    ended_at TEXT, sites INTEGER, counts TEXT, input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0, cost REAL NOT NULL DEFAULT 0, csv_path TEXT, error TEXT
);
"""

ALPHA, BETA, GAMMA, DELTA = ("https://alpha.example.com/", "https://beta.example.org/",
                             "https://gamma.example.com/", "https://delta.example.org/")
GONE = "https://gone.example.com/"


def write_run_csv(path: Path, rows, sources=True):
    header = ["url", "status", "author_emails", "rep_emails", "check_emails", "contact_links", "note"]
    if sources:
        header += ["source_award", "source_url"]
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for url, award, source in rows:
            w.writerow([url, "ok", "", "", "", "", ""] + ([award, source] if sources else []))
    path.with_name(f"{path.stem}-hypermail.csv").write_text("email,type\n")


class V1Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db_path = self.tmp / "data" / "x.db"
        self.db_path.parent.mkdir()
        p = patch.object(db, "DB_PATH", self.db_path)
        p.start()
        self.addCleanup(p.stop)

    def make_v1(self, with_rows=True):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(V1_SCHEMA)
        if with_rows:
            out = self.tmp / "runs"
            out.mkdir()
            authors = [  # url, batch, status, analyzed emails, updated_at
                (ALPHA, 1, "done", "al@alpha.example.com", "2026-01-01 09:00:00", "https://awards.example.org/a"),
                (DELTA, 1, "pending", None, "2026-01-01 09:00:00", None),
                (BETA, 2, "done", "be@beta.example.org", "2026-01-02 08:00:00", None),
                (GAMMA, 2, "done", "ga@gamma.example.com", "2026-02-01 00:00:00", None),
            ]
            for url, batch, status, emails, updated, source in authors:
                conn.execute(
                    """INSERT INTO authors (url, batch_id, crawl_status, analyze_status, author_emails,
                           rep_emails, check_emails, contact_links, page_status, source_award, source_url,
                           updated_at) VALUES (?, ?, 'crawled', ?, ?, '', '', '', 'ok', ?, ?, ?)""",
                    (url, batch, status, emails, "awards.example.org" if source else None, source, updated))
            # Run 1: clean. Its CSV and batch agree and nothing overlaps.
            write_run_csv(out / "run-1.csv", [(ALPHA, "awards.example.org", "https://awards.example.org/a"),
                                              (DELTA, "list", "")])
            conn.execute("""INSERT INTO runs (file_name, batch_id, state, started_at, ended_at, sites, csv_path)
                            VALUES ('one.csv', 1, 'finished', '2026-01-01 10:00:00', '2026-01-01 11:00:00', 2, ?)""",
                         (str(out / "run-1.csv"),))
            # Run 2: its CSV is gone; its batch still holds Beta and Gamma; Gamma changed after it ended.
            conn.execute("""INSERT INTO runs (file_name, batch_id, state, started_at, ended_at, sites, csv_path)
                            VALUES ('two.csv', 2, 'finished', '2026-01-02 07:00:00', '2026-01-02 08:30:00', 2, ?)""",
                         (str(out / "run-2.csv"),))
            # Run 3: its CSV names a site that is no longer stored, the count is off, and run 4 overlaps it.
            write_run_csv(out / "run-3.csv", [(ALPHA, "", ""), (GONE, "", "")], sources=False)
            conn.execute("""INSERT INTO runs (file_name, batch_id, state, started_at, ended_at, sites, csv_path)
                            VALUES ('three.csv', 7, 'stopped', '2026-01-03 09:00:00', '2026-01-03 11:00:00', 5, ?)""",
                         (str(out / "run-3.csv"),))
            # Run 4: stopped before its list was read.
            conn.execute("""INSERT INTO runs (file_name, batch_id, state, started_at, ended_at)
                            VALUES ('four.csv', NULL, 'failed', '2026-01-03 10:00:00', '2026-01-03 10:01:00')""")
        conn.commit()
        conn.close()

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def schema(self):
        with db.get_conn() as conn:
            return {t["name"]: {c["name"] for c in conn.execute(f"PRAGMA table_info({t['name']})")}
                    for t in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


class MigrationTest(V1Fixture):
    def test_backup_version_snapshots_and_nothing_lost(self):
        self.make_v1()
        old = sqlite3.connect(self.db_path)
        v1_tables = {t[0]: {c[1] for c in old.execute(f"PRAGMA table_info({t[0]})")}
                     for t in old.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                          "AND name NOT LIKE 'sqlite_%'")}
        old.close()

        db.init_db()

        (backup,) = (self.tmp / "data" / "backups").glob("pipeline-*-before-v2.db")
        saved = sqlite3.connect(backup)
        self.assertEqual(saved.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(saved.execute("SELECT COUNT(*) FROM authors").fetchone()[0], 4)
        self.assertIsNone(saved.execute("SELECT name FROM sqlite_master WHERE name = 'site_results'").fetchone())
        saved.close()

        with db.get_conn() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
        schema = self.schema()
        for table, columns in v1_tables.items():
            self.assertLessEqual(columns, schema[table], table)
        self.assertLessEqual({"site_results", "run_sites", "run_sources", "settings"}, set(schema))
        self.assertIn("crawled_at", schema["authors"])
        self.assertIn("history_note", schema["runs"])
        snaps = self.q("SELECT url, legacy, crawled_at, analyzed_at, email_sources FROM site_results ORDER BY id")
        self.assertEqual(sorted(s["url"] for s in snaps), sorted([ALPHA, BETA, GAMMA]))  # Delta isn't done
        self.assertTrue(all(s["legacy"] == 1 and s["crawled_at"] is None and s["analyzed_at"] is None
                            and s["email_sources"] is None for s in snaps))

    def test_init_twice_is_a_no_op(self):
        self.make_v1()
        db.init_db()
        state = [self.q(f"SELECT * FROM {t} ORDER BY 1, 2") for t in
                 ("site_results", "run_sites", "run_sources", "runs", "authors")]
        db.init_db()
        db.init_db()
        self.assertEqual(state, [self.q(f"SELECT * FROM {t} ORDER BY 1, 2") for t in
                                 ("site_results", "run_sites", "run_sources", "runs", "authors")])
        self.assertEqual(len(list((self.tmp / "data" / "backups").glob("pipeline-*.db"))), 1)

    def test_run_lists_sources_pins_and_notes(self):
        self.make_v1()
        db.init_db()
        snap = {r["url"]: r["id"] for r in self.q("SELECT id, url FROM site_results")}

        sites = lambda run: [(r["url"], r["position"], r["result_id"]) for r in
                             self.q("SELECT * FROM run_sites WHERE run_id = ? ORDER BY position", run)]
        # Run 1: members in CSV order, Alpha pinned to its snapshot, Delta (never analysed) to none.
        self.assertEqual(sites(1), [(ALPHA, 0, snap[ALPHA]), (DELTA, 1, None)])
        self.assertEqual([(r["url"], r["source_url"], r["source_award"]) for r in
                          self.q("SELECT * FROM run_sources WHERE run_id = 1 ORDER BY url")],
                         [(ALPHA, "https://awards.example.org/a", "awards.example.org"),
                          (DELTA, "", "list")])
        notes = {r["id"]: r["history_note"] for r in self.q("SELECT id, history_note FROM runs")}
        self.assertIsNone(notes[1])   # rebuilt without a note

        # Run 2: no CSV, so its batch gives the members in rowid order; Gamma changed after it ended.
        self.assertEqual(sites(2), [(BETA, 0, snap[BETA]), (GAMMA, 1, snap[GAMMA])])
        self.assertIn("results file could not be found", notes[2])
        self.assertIn("updated after the run ended", notes[2])
        self.assertEqual(self.q("SELECT * FROM run_sources WHERE run_id = 2 AND url = ?", BETA), [])

        # Run 3: a CSV site that is gone, the wrong count, and run 4 started before it ended.
        self.assertEqual([s[0] for s in sites(3)], [ALPHA])
        self.assertIn("no longer stored", notes[3])
        self.assertIn("differs from the one recorded", notes[3])
        self.assertIn("same time", notes[3])
        # Alpha's source isn't in this CSV and Alpha is in batch 1, not run 3's: no source.
        self.assertEqual(self.q("SELECT * FROM run_sources WHERE run_id = 3"), [])

        # Run 4: its list was never read.
        self.assertEqual(sites(4), [])
        self.assertIn("stopped before its list was read", notes[4])
        for note in notes.values():
            self.assertNotIn("@", note or "")

    def test_run_csvs_are_copied_before_the_rebuild(self):
        self.make_v1()
        db.init_db()
        folder = self.tmp / "data" / "backups" / "runs-before-v2"
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ["run-1-hypermail.csv", "run-1.csv", "run-3-hypermail.csv", "run-3.csv"])
        self.assertEqual((folder / "run-1.csv").read_text(), (self.tmp / "runs" / "run-1.csv").read_text())

    def test_an_empty_v1_database_migrates_without_a_backup(self):
        self.make_v1(with_rows=False)
        db.init_db()
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertFalse((self.tmp / "data" / "backups").exists())

    def test_a_failed_migration_changes_nothing_and_keeps_the_backup(self):
        self.make_v1()
        with patch("author_crawler.rebuild.rebuild_runs", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                db.init_db()
        old = sqlite3.connect(self.db_path)
        self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertIsNone(old.execute("SELECT name FROM sqlite_master WHERE name = 'site_results'").fetchone())
        old.close()
        self.assertEqual(len(list((self.tmp / "data" / "backups").glob("pipeline-*-before-v2.db"))), 1)
        db.init_db()  # and a later start succeeds
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_older_code_still_works_on_a_v2_database(self):
        self.make_v1()
        db.init_db()
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        # What the code before v2 reads and writes.
        conn.execute("UPDATE authors SET author_emails = 'x@alpha.example.com', analyze_status = 'done' "
                     "WHERE url = ?", (ALPHA,))
        conn.execute("INSERT INTO runs (file_name) VALUES ('old.csv')")
        conn.execute("INSERT INTO authors (url) VALUES ('https://new.example.com/')")
        conn.commit()
        conn.close()
        db.init_db()   # the next start of new code notices what older code changed
        latest = self.q("SELECT author_emails FROM site_results WHERE url = ? ORDER BY id DESC LIMIT 1", ALPHA)
        self.assertEqual(latest[0]["author_emails"], "x@alpha.example.com")
