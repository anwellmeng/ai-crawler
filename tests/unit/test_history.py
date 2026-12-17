"""Export history: events, recovery, legacy rows."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import db, history


class HistoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        p = patch.object(db, "DB_PATH", self.tmp / "x.db")
        p.start()
        self.addCleanup(p.stop)
        db.init_db()
        self.run = db.create_run("list.csv")
        db.update_run(self.run, batch_id=7, name="Spring")

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def test_a_pending_event_is_not_history_until_finished(self):
        event = history.begin_export(self.run, self.tmp / "m.csv", [("Jane@A.test", "author", "https://a.test/")])
        self.assertEqual(history.previously_exported(["jane@a.test"]), {})
        self.assertEqual(self.q("SELECT * FROM exported"), [])
        history.finish_export(event)
        found = history.previously_exported(["JANE@a.test"])
        self.assertEqual(found["jane@a.test"]["run_id"], self.run)
        self.assertEqual(found["jane@a.test"]["run_name"], "Spring")
        self.assertFalse(found["jane@a.test"]["legacy"])
        self.assertRegex(found["jane@a.test"]["date"], r"^\d{4}-\d\d-\d\d$")
        (row,) = self.q("SELECT * FROM exported")
        self.assertEqual((row["address"], row["batch_id"]), ("jane@a.test", 7))

    def test_the_newest_event_wins(self):
        for _ in range(2):
            history.finish_export(history.begin_export(self.run, self.tmp / "m.csv", [("a@x.test", "rep", "u")]))
        second = self.q("SELECT MAX(id) AS id FROM export_events")[0]["id"]
        with db.get_conn() as conn:
            conn.execute("UPDATE export_events SET run_id = 99 WHERE id = ?", (second,))
        self.assertEqual(history.previously_exported(["a@x.test"])["a@x.test"]["run_id"], 99)
        self.assertEqual(len(self.q("SELECT * FROM exported")), 1)  # first record kept

    def test_legacy_rows_say_so_and_have_no_run(self):
        with db.get_conn() as conn:
            conn.execute("INSERT INTO exported VALUES ('old@x.test', 3, '2026-05-06 10:00:00')")
        found = history.previously_exported(["old@x.test", "none@x.test"])
        self.assertEqual(list(found), ["old@x.test"])
        self.assertTrue(found["old@x.test"]["legacy"])
        self.assertIsNone(found["old@x.test"]["run_id"])
        self.assertTrue(found["old@x.test"]["date"].startswith("2026-05-0"))

    def test_drop_deletes_pending_only(self):
        pending = history.begin_export(self.run, self.tmp / "m.csv", [("a@x.test", "rep", "u")])
        done = history.begin_export(self.run, self.tmp / "m.csv", [("b@x.test", "rep", "u")])
        history.finish_export(done)
        history.drop_export(pending)
        history.drop_export(done)
        self.assertEqual([r["id"] for r in self.q("SELECT id FROM export_events")], [done])
        self.assertEqual([r["address"] for r in self.q("SELECT address FROM export_recipients")], ["b@x.test"])

    def test_recovery_finishes_events_with_a_file_and_drops_the_rest(self):
        present = self.tmp / "m.csv"
        present.write_text("email\n")
        a = history.begin_export(self.run, present, [("a@x.test", "rep", "u")])
        b = history.begin_export(self.run, self.tmp / "gone.csv", [("b@x.test", "rep", "u")])
        self.assertEqual(history.recover_exports(), (1, 1))
        self.assertEqual(self.q("SELECT id, status FROM export_events"), [{"id": a, "status": "done"}])
        self.assertEqual([r["address"] for r in self.q("SELECT address FROM exported")], ["a@x.test"])
        self.assertEqual(history.recover_exports(), (0, 0))

    def test_an_older_file_at_the_path_does_not_finish_an_event(self):
        old = self.tmp / "old.csv"
        old.write_text("email\n")
        stale = time.time() - 3600
        os.utime(old, (stale, stale))
        history.begin_export(self.run, old, [("a@x.test", "rep", "u")])
        self.assertEqual(history.recover_exports(), (0, 1))
        self.assertEqual(self.q("SELECT * FROM export_events"), [])
        self.assertEqual(self.q("SELECT * FROM exported"), [])
