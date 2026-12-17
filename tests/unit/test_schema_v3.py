"""Schema v3 (additive tables) and the mail-domain cache."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import db, mail

V3_TABLES = {"run_exclusions", "domain_checks", "export_events", "export_recipients"}


class Base(unittest.TestCase):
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

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]


class SchemaTest(Base):
    def test_v2_database_gets_the_new_tables_without_a_backup(self):
        db.init_db()
        with db.get_conn() as conn:  # back to what PR 1.x left: v2, none of the new tables
            for t in V3_TABLES:
                conn.execute(f"DROP TABLE {t}")
            conn.execute("INSERT INTO authors (url) VALUES ('https://a.test/')")
            conn.execute("PRAGMA user_version = 2")
        self.assertFalse(V3_TABLES & self.tables())
        db.init_db()
        self.assertLessEqual(V3_TABLES, self.tables())
        self.assertEqual(self.q("PRAGMA user_version")[0]["user_version"], 5)
        self.assertFalse((self.tmp / "backups").exists())
        self.assertEqual(len(self.q("SELECT * FROM authors")), 1)

    def test_init_twice_changes_nothing(self):
        db.init_db()
        with db.get_conn() as conn:
            conn.execute("INSERT INTO run_exclusions (run_id, address) VALUES (1, 'a@x.test')")
        before = self.q("SELECT name, sql FROM sqlite_master ORDER BY name")
        db.init_db()
        self.assertEqual(self.q("SELECT name, sql FROM sqlite_master ORDER BY name"), before)
        self.assertEqual(len(self.q("SELECT * FROM run_exclusions")), 1)
        self.assertFalse((self.tmp / "backups").exists())


class CacheTest(Base):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.asked = []

    def fake(self, answers):
        def check(domains):
            self.asked.append(set(domains))
            return {d: answers[d] for d in domains if d in answers}
        return patch.object(mail, "check_domains", check)

    def test_definite_answers_are_cached_and_asked_once(self):
        with self.fake({"gone.test": "domain does not exist"}):
            self.assertEqual(mail.cached_problems({"gone.test", "ok.test"}),
                             {"gone.test": "domain does not exist"})
            self.assertEqual(mail.cached_problems({"gone.test", "ok.test"}),
                             {"gone.test": "domain does not exist"})
            self.assertEqual(mail.cached_problems({"ok.test", "new.test"}), {})
        self.assertEqual(self.asked, [{"gone.test", "ok.test"}, {"new.test"}])
        rows = {r["domain"]: r["problem"] for r in self.q("SELECT * FROM domain_checks")}
        self.assertEqual(rows, {"gone.test": "domain does not exist", "ok.test": "", "new.test": ""})

    def test_could_not_be_checked_is_retried_at_most_every_fifteen_minutes(self):
        with self.fake({"slow.test": "could not be checked"}):
            self.assertEqual(mail.cached_problems({"slow.test"}), {"slow.test": "could not be checked"})
            self.assertEqual(mail.cached_problems({"slow.test"}), {"slow.test": "could not be checked"})
        self.assertEqual(self.asked, [{"slow.test"}])      # the second call did not look it up
        self.assertIsNone(mail.checked_at({"slow.test"}))  # and it does not count as checked
        with db.get_conn() as conn:
            conn.execute("UPDATE domain_checks SET checked_at = datetime('now', '-16 minutes')")
        with self.fake({}):
            self.assertEqual(mail.cached_problems({"slow.test"}), {})  # asked again, now fine
        self.assertEqual(self.asked, [{"slow.test"}, {"slow.test"}])
        self.assertIsNotNone(mail.checked_at({"slow.test"}))

    def test_recheck_always_looks_up_an_unanswered_domain(self):
        with self.fake({"slow.test": "could not be checked"}):
            mail.cached_problems({"slow.test"})
            mail.cached_problems({"slow.test"}, recheck=True)
        self.assertEqual(self.asked, [{"slow.test"}, {"slow.test"}])

    def test_recheck_asks_again_and_replaces_the_answer(self):
        with self.fake({"x.test": "no mail server"}):
            mail.cached_problems({"x.test"})
        with self.fake({}):
            self.assertEqual(mail.cached_problems({"x.test"}), {"x.test": "no mail server"})  # cached
            self.assertEqual(mail.cached_problems({"x.test"}, recheck=True), {})
        self.assertEqual(self.q("SELECT problem FROM domain_checks")[0]["problem"], "")

    def test_only_the_asked_domains_are_returned(self):
        with self.fake({"a.test": "no mail server", "b.test": "no mail server"}):
            mail.cached_problems({"a.test", "b.test"})
            self.assertEqual(mail.cached_problems({"a.test"}), {"a.test": "no mail server"})
