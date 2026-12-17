"""The window API on a run's evaluation: results, review, exclusions and the explicit, recorded save."""

import csv
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

from author_crawler import analyze, crawl, db, export, history, mail, runner, suppress
from tests.unit.runfix import make_run
from tests.unit.test_window_api import Base, KEY

A, B, C = "https://a.test/", "https://b.test/", "https://c.test/"


class ApiBase(Base):
    def setUp(self):
        super().setUp()
        self.api_ = None
        db.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        db.init_db()

    @property
    def api(self):
        if self.api_ is None:
            self.api_ = self.api_for()
        return self.api_

    def api_for(self, **kwargs):
        return self.api_factory(**kwargs)

    def api_factory(self, **kwargs):
        return Base.api(self, **kwargs)

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def dest(self, name="out.csv"):
        return str(self.tmp / "desk" / name)

    def listed(self, *entries):
        suppress.DO_NOT_EMAIL.write_text("\n".join(entries) + "\n")

    def read(self, path):
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def history_state(self):
        return (self.q("SELECT * FROM export_events"), self.q("SELECT address FROM exported ORDER BY address"))

    def run_with_csv(self, sites, **kwargs):
        """A run as PR 1.4 left it: the pinned results, and the run's own CSV files from export."""
        run_id = make_run(sites, **kwargs)
        out = runner.OUTPUTS_DIR / "runs" / f"run-{run_id}.csv"
        db.update_run(run_id, csv_path=str(out))
        self.assertEqual(export.export(run_id=run_id, out_path=out), 0)
        return run_id


class TestTheReportedBug(ApiBase):
    def test_a_site_whose_only_address_is_listed_is_do_not_email_everywhere(self):
        run_id = self.run_with_csv([{"url": A, "author": ["jane@a.test"]}, {"url": B, "author": ["joe@b.test"]}])
        self.assertEqual({r["url"]: r["status"] for r in self.api.results(run_id)["rows"]}, {A: "ok", B: "ok"})
        self.assertEqual(len(self.api.review(run_id)["recipients"]), 2)

        self.listed("jane@a.test")
        reply = self.api.results(run_id)
        self.assertEqual({r["url"]: r["status"] for r in reply["rows"]}, {A: "do not email", B: "ok"})
        self.assertEqual(reply["counts"], {"do not email": 1, "ok": 1})
        self.assertEqual(reply["rows"][0]["do_not_email"], {"author_emails": ["jane@a.test"]})
        review = self.api.review(run_id)
        self.assertEqual([r["address"] for r in review["recipients"]], ["joe@b.test"])
        self.assertEqual(review["counts"]["blocked"]["listed"], 1)

        saved = self.api.save_results(run_id, self.dest())
        self.assertEqual([r["email"] for r in self.read(saved["mail_list_path"])], ["joe@b.test"])
        report = {r["url"]: r["status"] for r in self.read(saved["csv_path"])}
        self.assertEqual(report, {A: "do not email", B: "ok"})
        self.assertNotIn("jane@a.test", Path(saved["csv_path"]).read_text() + Path(saved["mail_list_path"]).read_text())

    def test_preview_equals_saved_after_a_list_change(self):
        run_id = make_run([{"url": A, "author": ["a1@a.test", "a2@a.test"], "rep": ["agent@a.test"]},
                           {"url": B, "author": ["b1@b.test"]}])
        self.listed("a2@a.test")
        shown = self.api.review(run_id)
        self.listed("a2@a.test", "b1@b.test")  # the list changes after the preview
        later = self.api.review(run_id)
        saved = self.api.save_results(run_id, self.dest())
        rows = self.read(saved["mail_list_path"])
        self.assertEqual(later["counts"]["recipients"]["selected"], len(rows))
        self.assertEqual(sorted(r["address"] for r in later["recipients"] if r["selected_by_default"]),
                         sorted(r["email"] for r in rows))
        self.assertEqual(shown["counts"]["recipients"]["selected"], 3)  # the earlier preview was stale
        self.assertEqual(saved["written"], len(rows))
        statuses = {r["url"]: r["status"] for r in self.read(saved["csv_path"])}
        self.assertEqual(statuses, {r["url"]: r["status"] for r in self.api.results(run_id)["rows"]})


class TestHistory(ApiBase):
    def setUp(self):
        super().setUp()
        self.run_id = make_run([{"url": A, "author": ["jane@a.test"]}, {"url": B, "rep": ["agent@b.test"]}])

    def test_nothing_but_a_save_adds_history(self):
        before = self.history_state()
        self.api.results(self.run_id)
        self.api.review(self.run_id)
        self.api.exclude(self.run_id, ["jane@a.test"])
        self.api.include(self.run_id, ["jane@a.test"])
        self.assertEqual(self.api.save_results(self.run_id)["saved"], False)  # dialog cancelled
        self.assertEqual(self.history_state(), before)
        with patch.object(os, "replace", side_effect=OSError("disk full")):
            self.assertIn("could not be saved", self.api.save_results(self.run_id, self.dest())["error"])
        self.assertEqual(self.history_state(), before)
        self.assertEqual(list((self.tmp / "desk").glob("*")) if (self.tmp / "desk").exists() else [], [])

    def test_a_run_export_records_nothing_but_the_terminal_export_does(self):
        out = runner.OUTPUTS_DIR / "runs" / "run.csv"
        self.assertEqual(export.export(run_id=self.run_id, out_path=out), 0)
        self.assertEqual(self.history_state(), ([], []))
        db.update_run(self.run_id, batch_id=5)
        with db.get_conn() as conn:  # the terminal export reads the authors rows
            conn.execute("UPDATE authors SET batch_id = 9, author_emails = 'jane@a.test' WHERE url = ?", (A,))
            conn.execute("UPDATE authors SET batch_id = 9, rep_emails = 'agent@b.test' WHERE url = ?", (B,))
        self.assertEqual(export.export(batch_id=9, out_path=self.tmp / "cli.csv"), 0)
        self.assertEqual([r["address"] for r in self.history_state()[1]], ["agent@b.test", "jane@a.test"])

    def test_a_save_records_exactly_the_written_addresses(self):
        saved = self.api.save_results(self.run_id, self.dest())
        self.assertEqual((saved["saved"], saved["written"], saved["dropped"]), (True, 2, {"dead": 0, "listed": 0}))
        (event,) = self.q("SELECT * FROM export_events")
        self.assertEqual((event["status"], event["run_id"], event["path"]), ("done", self.run_id, saved["mail_list_path"]))
        self.assertEqual([r["address"] for r in self.q("SELECT address FROM export_recipients ORDER BY address")],
                         ["agent@b.test", "jane@a.test"])
        self.assertEqual([r["address"] for r in self.history_state()[1]], ["agent@b.test", "jane@a.test"])

    def test_a_second_save_leaves_out_what_was_saved_unless_selected(self):
        self.api.save_results(self.run_id, self.dest("one.csv"))
        review = self.api.review(self.run_id)
        self.assertEqual(review["counts"]["recipients"]["previously_exported"], 2)
        self.assertEqual(review["counts"]["recipients"]["selected"], 0)
        second = self.api.save_results(self.run_id, self.dest("two.csv"))
        self.assertEqual(second["written"], 0)
        third = self.api.save_results(self.run_id, self.dest("three.csv"), ["JANE@a.test"])
        self.assertEqual([r["email"] for r in self.read(third["mail_list_path"])], ["jane@a.test"])
        self.assertEqual(len(self.q("SELECT * FROM export_events WHERE status = 'done'")), 3)
        self.assertEqual(self.read(third["mail_list_path"])[0]["exported_before"][:2], "20")

    def test_legacy_rows_from_another_batch_and_the_runs_own_are_previously_exported(self):
        with db.get_conn() as conn:
            conn.execute("INSERT INTO exported VALUES ('jane@a.test', 2, '2026-01-02 03:04:05')")  # another batch
            conn.execute("INSERT INTO exported VALUES ('agent@b.test', 5, '2026-02-03 04:05:06')")  # the run's own
        review = self.api.review(self.run_id)
        for person in review["recipients"]:
            self.assertTrue(person["previously_exported"]["legacy"])
            self.assertIsNone(person["previously_exported"]["run_id"])
            self.assertFalse(person["selected_by_default"])
        self.assertEqual({p["address"]: p["previously_exported"]["date"] for p in review["recipients"]},
                         {"jane@a.test": "2026-01-02", "agent@b.test": "2026-02-03"})

    def test_recovery_at_start_finishes_or_drops_pending_events(self):
        kept = Path(self.tmp / "kept.csv")
        kept.write_text("email\n")
        history.begin_export(self.run_id, kept, [("jane@a.test", "author", A)])
        history.begin_export(self.run_id, self.tmp / "missing.csv", [("agent@b.test", "rep", B)])
        self.api_ = self.api_for()  # starts the app: init_db, orphaned runs, recovery
        self.assertEqual([(e["status"]) for e in self.q("SELECT status FROM export_events")], ["done"])
        self.assertEqual([r["address"] for r in self.history_state()[1]], ["jane@a.test"])

    def test_files_in_place_but_the_record_failing_leaves_a_pending_event_that_recovery_finishes(self):
        with patch.object(history, "finish_export", side_effect=sqlite3.OperationalError("locked")):
            saved = self.api.save_results(self.run_id, self.dest())
        self.assertTrue(saved["saved"] and saved["history_pending"])
        self.assertTrue(Path(saved["csv_path"]).is_file() and Path(saved["mail_list_path"]).is_file())
        self.assertEqual([e["status"] for e in self.q("SELECT status FROM export_events")], ["pending"])
        self.assertEqual(history.recover_exports(), (1, 0))
        self.assertEqual([e["status"] for e in self.q("SELECT status FROM export_events")], ["done"])
        self.assertEqual(len(self.history_state()[1]), 2)

    def test_if_the_history_cannot_be_recorded_nothing_is_written(self):
        with patch.object(history, "begin_export", side_effect=sqlite3.OperationalError("locked")):
            reply = self.api.save_results(self.run_id, self.dest())
        self.assertIn("could not record", reply["error"])
        self.assertFalse((self.tmp / "desk").exists() and list((self.tmp / "desk").iterdir()))
        self.assertEqual(self.history_state(), ([], []))


class TestExclusions(ApiBase):
    def setUp(self):
        super().setUp()
        self.run_id = make_run([{"url": A, "author": ["jane@a.test", "joe@a.test"]}])

    def test_exclusions_change_the_default_and_include_undoes_them(self):
        reply = self.api.exclude(self.run_id, ["Jane@A.test", "nonsense"])
        self.assertEqual(reply["counts"]["recipients"]["excluded"], 1)
        self.assertEqual(reply["counts"]["recipients"]["selected"], 1)
        self.assertEqual(self.q("SELECT address FROM run_exclusions"), [{"address": "jane@a.test"}])
        saved = self.api.save_results(self.run_id, self.dest())
        self.assertEqual([r["email"] for r in self.read(saved["mail_list_path"])], ["joe@a.test"])
        self.assertEqual(self.api.include(self.run_id, ["jane@a.test"])["counts"]["recipients"]["excluded"], 0)

    def test_they_survive_a_new_api_and_a_refresh(self):
        self.api.exclude(self.run_id, ["jane@a.test"])
        again = Base.api(self)
        review = again.review(self.run_id)
        self.assertEqual([p["address"] for p in review["recipients"] if p["excluded"]], ["jane@a.test"])

        async def fake_pipeline(*args, **kwargs):
            return 0

        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY

        async def ok():
            return None

        with patch.object(runner, "run_pipeline", fake_pipeline), patch.object(analyze, "check_llm", ok), \
             patch.object(crawl, "check_browser", ok):
            again._run.continue_run(self.run_id, "refresh")
            again._run.join(10)
        self.assertEqual(self.q("SELECT address FROM run_exclusions"), [{"address": "jane@a.test"}])

    def test_a_running_run_refuses_them(self):
        with patch.object(self.api._run, "snapshot", lambda: {"run_id": self.run_id, "state": "running"}):
            self.assertIn("still going", self.api.exclude(self.run_id, ["jane@a.test"])["error"])
            self.assertIn("still going", self.api.review(self.run_id)["error"])


class TestProtections(ApiBase):
    def test_a_selection_cannot_name_listed_dead_or_check_only_addresses_into_the_files(self):
        with patch.object(mail, "check_domains", lambda d: {x: "domain does not exist" for x in d if x == "gone.test"}):
            run_id = make_run([{"url": A, "author": ["good@a.test", "listed@a.test", "dead@gone.test"],
                                "check": ["maybe@a.test"]},
                               {"url": B, "rep": ["good@a.test"]}])
            self.listed("listed@a.test")
            saved = self.api.save_results(run_id, self.dest(), ["good@a.test", "listed@a.test", "dead@gone.test",
                                                                "maybe@a.test", "stranger@x.test"])
        self.assertEqual(saved["written"], 1)
        self.assertEqual(saved["dropped"], {"dead": 1, "listed": 1})
        both = Path(saved["csv_path"]).read_text() + Path(saved["mail_list_path"]).read_text()
        self.assertEqual([r["email"] for r in self.read(saved["mail_list_path"])], ["good@a.test"])
        self.assertNotIn("listed@a.test", both)
        self.assertNotIn("dead@gone.test", Path(saved["mail_list_path"]).read_text())
        self.assertNotIn("maybe@a.test", Path(saved["mail_list_path"]).read_text())
        self.assertEqual([r["address"] for r in self.q("SELECT address FROM export_recipients")], ["good@a.test"])

    def test_a_listed_address_in_a_web_address_is_scrubbed_from_the_report(self):
        run_id = make_run([{"url": "https://a.test/?e=jane%40a.test", "author": ["joe@a.test"]}])
        self.listed("jane@a.test")
        saved = self.api.save_results(run_id, self.dest())
        self.assertNotIn("jane", Path(saved["csv_path"]).read_text().lower())

    def test_an_unreadable_list_saves_nothing_and_review_has_no_recipients(self):
        run_id = make_run([{"url": A, "author": ["jane@a.test"]}])
        suppress.DO_NOT_EMAIL.write_text("no addresses in here\n")
        self.assertIn("Nothing was saved", self.api.save_results(run_id, self.dest())["error"])
        review = self.api.review(run_id)
        self.assertEqual((review["recipients"], review["websites"]), ([], []))
        self.assertIn("Nothing can be reviewed", review["list_error"])
        self.assertIn("not marked", self.api.results(run_id)["list_error"])
        self.assertEqual(self.history_state(), ([], []))

    def test_saving_over_the_apps_own_files_is_refused(self):
        run_id = self.run_with_csv([{"url": A, "author": ["jane@a.test"]}])
        reply = self.api.save_results(run_id, str(runner.OUTPUTS_DIR / "runs" / "mine.csv"))
        self.assertIn("outside the app's own data", reply["error"])


class TestCache(ApiBase):
    def test_save_rechecks_exactly_the_selected_domains_and_drops_a_dead_one(self):
        run_id = make_run([{"url": A, "author": ["jane@a.test", "joe@b.test", "jim@c.test"]}])
        asked = []

        def check(domains):
            asked.append(set(domains))
            return {"a.test": "domain does not exist"} if self.dead_now and "a.test" in domains else {}

        self.dead_now = False
        with patch.object(mail, "check_domains", check):
            self.api.review(run_id)                      # looks up all three, once
            self.assertEqual(asked, [{"a.test", "b.test", "c.test"}])
            self.api.review(run_id)                      # nothing new to look up
            self.assertEqual(len(asked), 1)
            self.dead_now = True
            saved = self.api.save_results(run_id, self.dest(), ["jane@a.test", "joe@b.test"])
        self.assertEqual(asked[1:], [{"a.test", "b.test"}])
        self.assertEqual([r["email"] for r in self.read(saved["mail_list_path"])], ["joe@b.test"])
        self.assertEqual((saved["written"], saved["dropped"]), (1, {"dead": 1, "listed": 0}))
        self.assertEqual([r["address"] for r in self.q("SELECT address FROM export_recipients")], ["joe@b.test"])
        report = {r["url"]: r for r in self.read(saved["csv_path"])}
        self.assertEqual(report[A]["status"], "ok")  # joe@b.test and jim@c.test stay sendable
        self.assertIn("jane@a.test", report[A]["check_emails"])


class TestUnansweredDomain(ApiBase):
    def test_the_address_stays_out_of_recipients_and_the_lookup_is_not_repeated(self):
        run_id = make_run([{"url": A, "author": ["jane@slow.test", "joe@b.test"]}])
        asked = []

        def check(domains):
            asked.append(set(domains))
            return {d: "could not be checked" for d in domains if d == "slow.test"}

        with patch.object(mail, "check_domains", check):
            for _ in range(2):
                review = self.api.review(run_id)
                self.assertEqual([p["address"] for p in review["recipients"]], ["joe@b.test"])
        self.assertEqual(asked, [{"slow.test", "b.test"}])
