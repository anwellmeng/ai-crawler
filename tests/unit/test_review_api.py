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

    def ticked(self, run_id):
        """The page's starting selection."""
        return [p["address"] for p in self.api.review(run_id)["recipients"] if p["selected_by_default"]]

    def export(self, run_id, selection=None, name="out.csv", **kwargs):
        """Preview, then export to a file in the desk folder. Returns (preview, reply)."""
        preview = self.api.export_preview(run_id, self.ticked(run_id) if selection is None else selection)
        return preview, self.api.export_mailing_list(preview["token"], self.dest(name), **kwargs)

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

        _, saved = self.export(run_id)
        self.assertEqual([r["email"] for r in self.read(saved["path"])], ["joe@b.test"])
        report = self.api.export_report(run_id, self.dest("report.csv"))
        self.assertEqual({r["url"]: r["status"] for r in self.read(report["path"])}, {A: "do not email", B: "ok"})
        self.assertNotIn("jane@a.test", Path(saved["path"]).read_text() + Path(report["path"]).read_text())

    def test_preview_equals_written_after_an_exclusion_a_list_add_and_a_domain_block(self):
        run_id = make_run([{"url": A, "author": ["a1@a.test", "a2@a.test", "a3@a.test"], "rep": ["agent@a.test"]},
                           {"url": B, "author": ["b1@b.test", "b2@bad.test"]}])
        self.api.exclude(run_id, ["a1@a.test"])
        self.api.block_addresses(["a2@a.test"])
        self.api.block_domain("bad.test")
        recipients = self.api.review(run_id)["recipients"]
        wanted = [p["address"] for p in recipients if p["selected_by_default"]]   # as the page starts
        wanted.remove("b1@b.test")                                                # then one more unticked
        preview = self.api.export_preview(run_id, wanted)
        saved = self.api.export_mailing_list(preview["token"], self.dest())
        rows = self.read(saved["path"])
        self.assertLess(preview["total"], len(recipients))
        self.assertEqual(preview["total"], len(rows))
        self.assertEqual(saved["written"], len(rows))
        self.assertEqual(sorted(r["email"] for r in rows), ["a3@a.test", "agent@a.test"])
        self.assertNotIn("a1@a.test", [r["email"] for r in rows])
        self.assertEqual(sorted(r["email"] for r in rows), sorted(wanted))
        self.assertEqual((preview["authors"], preview["reps"]), (1, 1))
        self.assertEqual(preview["not_included"], {"excluded": 1, "exported_before": 0, "unticked": 1})
        self.assertEqual(preview["blocked"]["listed"], 2)


class TestHistory(ApiBase):
    def setUp(self):
        super().setUp()
        self.run_id = make_run([{"url": A, "author": ["jane@a.test"]}, {"url": B, "rep": ["agent@b.test"]}])

    def test_nothing_but_a_mailing_list_export_adds_history(self):
        before = self.history_state()
        self.api.results(self.run_id)
        self.api.review(self.run_id)
        self.api.exclude(self.run_id, ["jane@a.test"])
        self.api.include(self.run_id, ["jane@a.test"])
        self.api.export_report(self.run_id, self.dest("report.csv"))
        self.api.block_addresses(["nobody@a.test"])
        self.assertEqual(self.history_state(), before)
        preview = self.api.export_preview(self.run_id, self.ticked(self.run_id))
        self.assertEqual(self.api.export_mailing_list(preview["token"]), {"saved": False})  # dialog cancelled
        self.assertEqual(self.history_state(), before)
        preview = self.api.export_preview(self.run_id, self.ticked(self.run_id))
        with patch.object(os, "replace", side_effect=OSError("disk full")):
            reply = self.api.export_mailing_list(preview["token"], self.dest())
        self.assertIn("could not be saved", reply["error"])
        self.assertEqual(self.history_state(), before)
        self.assertEqual([p.name for p in (self.tmp / "desk").glob("*")], ["report.csv"])  # no temp file left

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

    def test_an_export_records_exactly_the_written_addresses(self):
        _, saved = self.export(self.run_id)
        self.assertEqual((saved["saved"], saved["written"]), (True, 2))
        (event,) = self.q("SELECT * FROM export_events")
        self.assertEqual((event["status"], event["run_id"], event["path"]), ("done", self.run_id, saved["path"]))
        self.assertEqual([r["address"] for r in self.q("SELECT address FROM export_recipients ORDER BY address")],
                         ["agent@b.test", "jane@a.test"])
        self.assertEqual([r["address"] for r in self.history_state()[1]], ["agent@b.test", "jane@a.test"])

    def test_a_second_save_leaves_out_what_was_saved_unless_selected(self):
        self.export(self.run_id, name="one.csv")
        review = self.api.review(self.run_id)
        self.assertEqual(review["counts"]["recipients"]["previously_exported"], 2)
        self.assertEqual(review["counts"]["recipients"]["selected"], 0)
        _, second = self.export(self.run_id, name="two.csv")
        self.assertEqual(second["written"], 0)
        _, third = self.export(self.run_id, ["JANE@a.test"], name="three.csv")
        self.assertEqual([r["email"] for r in self.read(third["path"])], ["jane@a.test"])
        self.assertEqual(len(self.q("SELECT * FROM export_events WHERE status = 'done'")), 3)
        self.assertEqual(self.read(third["path"])[0]["exported_before"][:2], "20")
        shown = {p["address"]: p["previously_exported"] for p in self.api.review(self.run_id)["recipients"]}
        self.assertTrue(all(shown.values()))

    def test_legacy_rows_from_another_batch_and_the_runs_own_are_previously_exported(self):
        with db.get_conn() as conn:
            conn.execute("INSERT INTO exported VALUES ('jane@a.test', 2, '2026-01-02 12:00:00')")  # another batch
            conn.execute("INSERT INTO exported VALUES ('agent@b.test', 5, '2026-02-03 12:00:00')")  # the run's own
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
            _, saved = self.export(self.run_id)
        self.assertTrue(saved["saved"] and saved["history_pending"])
        self.assertTrue(Path(saved["path"]).is_file())
        self.assertEqual([e["status"] for e in self.q("SELECT status FROM export_events")], ["pending"])
        self.assertEqual(history.recover_exports(), (1, 0))
        self.assertEqual([e["status"] for e in self.q("SELECT status FROM export_events")], ["done"])
        self.assertEqual(len(self.history_state()[1]), 2)

    def test_if_the_history_cannot_be_recorded_nothing_is_written(self):
        with patch.object(history, "begin_export", side_effect=sqlite3.OperationalError("locked")):
            _, reply = self.export(self.run_id)
        self.assertIn("could not record", reply["error"])
        self.assertFalse((self.tmp / "desk").exists() and list((self.tmp / "desk").iterdir()))
        self.assertEqual(self.history_state(), ([], []))

    def test_a_move_that_fails_drops_the_event(self):
        with patch.object(os, "replace", side_effect=OSError("disk full")):
            _, reply = self.export(self.run_id)
        self.assertIn("could not be saved", reply["error"])
        self.assertEqual(self.q("SELECT * FROM export_events"), [])


class TestExclusions(ApiBase):
    def setUp(self):
        super().setUp()
        self.run_id = make_run([{"url": A, "author": ["jane@a.test", "joe@a.test"]}])

    def test_exclusions_change_the_default_and_include_undoes_them(self):
        reply = self.api.exclude(self.run_id, ["Jane@A.test", "nonsense"])
        self.assertEqual(reply["counts"]["recipients"]["excluded"], 1)
        self.assertEqual(reply["counts"]["recipients"]["selected"], 1)
        self.assertEqual(self.q("SELECT address FROM run_exclusions"), [{"address": "jane@a.test"}])
        _, saved = self.export(self.run_id)
        self.assertEqual([r["email"] for r in self.read(saved["path"])], ["joe@a.test"])
        self.assertEqual(self.api.include(self.run_id, ["jane@a.test"])["counts"]["recipients"]["excluded"], 0)
        people = {p["address"]: p for p in self.api.review(self.run_id)["recipients"]}
        self.assertTrue(people["jane@a.test"]["selected_by_default"])    # undone: back to the default
        self.assertFalse(people["joe@a.test"]["selected_by_default"])    # joe was exported
        self.assertEqual(people["jane@a.test"]["excluded"], None)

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
            preview, saved = self.export(run_id, ["good@a.test", "listed@a.test", "dead@gone.test",
                                                  "maybe@a.test", "stranger@x.test"])
            report = self.api.export_report(run_id, self.dest("report.csv"))
        self.assertEqual(saved["written"], 1)
        self.assertEqual((preview["total"], preview["blocked"]["listed"], preview["blocked"]["dead"]), (1, 1, 1))
        both = Path(saved["path"]).read_text() + Path(report["path"]).read_text()
        self.assertEqual([r["email"] for r in self.read(saved["path"])], ["good@a.test"])
        self.assertNotIn("listed@a.test", both)
        self.assertNotIn("dead@gone.test", Path(saved["path"]).read_text())
        self.assertNotIn("maybe@a.test", Path(saved["path"]).read_text())
        self.assertEqual([r["address"] for r in self.q("SELECT address FROM export_recipients")], ["good@a.test"])

    def test_a_listed_address_in_a_web_address_is_scrubbed_from_the_report(self):
        run_id = make_run([{"url": "https://a.test/?e=jane%40a.test", "author": ["joe@a.test"]}])
        self.listed("jane@a.test")
        saved = self.api.export_report(run_id, self.dest())
        self.assertNotIn("jane", Path(saved["path"]).read_text().lower())

    def test_an_unreadable_list_exports_nothing_and_review_has_no_recipients(self):
        run_id = make_run([{"url": A, "author": ["jane@a.test"]}])
        suppress.DO_NOT_EMAIL.write_text("no addresses in here\n")
        self.assertIn("Nothing was exported", self.api.export_preview(run_id, ["jane@a.test"])["error"])
        self.assertIn("Nothing was exported", self.api.export_report(run_id, self.dest())["error"])
        self.assertIn("Nothing was added", self.api.block_addresses(["x@a.test"])["error"])
        self.assertIn("Nothing was added", self.api.block_domain("a.test")["error"])
        self.assertFalse((self.tmp / "desk").exists())
        review = self.api.review(run_id)
        self.assertEqual((review["recipients"], review["websites"]), ([], []))
        self.assertIn("Nothing can be reviewed", review["list_error"])
        self.assertIn("not marked", self.api.results(run_id)["list_error"])
        self.assertEqual(self.history_state(), ([], []))

    def test_exporting_into_the_apps_own_folder_is_refused(self):
        run_id = self.run_with_csv([{"url": A, "author": ["jane@a.test"]}])
        own = str(runner.OUTPUTS_DIR / "runs" / "mine.csv")
        preview = self.api.export_preview(run_id, ["jane@a.test"])
        self.assertIn("outside the app's own data", self.api.export_mailing_list(preview["token"], own)["error"])
        self.assertIn("outside the app's own data", self.api.export_report(run_id, own)["error"])
        self.assertFalse(Path(own).exists())


class TestCache(ApiBase):
    def test_export_rechecks_exactly_the_selected_domains_and_asks_again_if_one_went_dead(self):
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
            preview = self.api.export_preview(run_id, ["jane@a.test", "joe@b.test"])
            self.assertEqual(preview["total"], 2)
            self.dead_now = True
            changed = self.api.export_mailing_list(preview["token"], self.dest())
            self.assertEqual(asked[1:], [{"a.test", "b.test"}])
            self.assertTrue(changed["changed"])
            self.assertFalse((self.tmp / "desk").exists())            # nothing written
            self.assertEqual(self.history_state(), ([], []))
            self.assertEqual((changed["preview"]["total"], changed["preview"]["blocked"]["dead"]), (1, 1))
            self.assertIn("error", self.api.export_mailing_list(preview["token"], self.dest()))  # the old token is spent
            saved = self.api.export_mailing_list(changed["preview"]["token"], self.dest())
        self.assertEqual([r["email"] for r in self.read(saved["path"])], ["joe@b.test"])
        self.assertEqual(saved["written"], 1)
        self.assertEqual([r["address"] for r in self.q("SELECT address FROM export_recipients")], ["joe@b.test"])
        report = {r["url"]: r for r in self.read(self.api.export_report(run_id, self.dest("r.csv"))["path"])}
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


class TestExportRules(ApiBase):
    def setUp(self):
        super().setUp()
        self.run_id = make_run([{"url": A, "author": ["jane@a.test", "joe@a.test"]}, {"url": B, "rep": ["agent@b.test"]}],
                               name="My: run/1")

    def test_one_file_only_in_each_direction(self):
        desk = self.tmp / "desk"
        desk.mkdir()
        (desk / "x-hypermail.csv").write_text("keep me")
        self.api.export_report(self.run_id, str(desk / "x.csv"))
        self.assertEqual((desk / "x-hypermail.csv").read_text(), "keep me")
        self.assertEqual(sorted(p.name for p in desk.iterdir()), ["x-hypermail.csv", "x.csv"])
        (desk / "y.csv").write_text("keep me too")
        preview = self.api.export_preview(self.run_id, self.ticked(self.run_id))
        self.api.export_mailing_list(preview["token"], str(desk / "y-hypermail.csv"))
        self.assertEqual((desk / "y.csv").read_text(), "keep me too")
        self.assertEqual(sorted(p.name for p in desk.iterdir()), ["x-hypermail.csv", "x.csv", "y-hypermail.csv", "y.csv"])
        self.assertIn("email,", (desk / "y-hypermail.csv").read_text())
        self.assertEqual(self.history_state()[1][0]["address"], "agent@b.test")

    def test_the_report_records_nothing_and_has_every_site(self):
        reply = self.api.export_report(self.run_id, self.dest("r.csv"))
        self.assertEqual((reply["saved"], reply["written"]), (True, 2))
        self.assertEqual(self.history_state(), ([], []))
        self.assertEqual([r["url"] for r in self.read(reply["path"])], [A, B])

    def test_the_suggested_file_names_are_safe(self):
        asked = []
        api = self.api_for(pick_save=lambda name: asked.append(name))
        preview = api.export_preview(self.run_id, ["jane@a.test"])
        self.assertEqual(api.export_mailing_list(preview["token"]), {"saved": False})
        api.export_report(self.run_id)
        self.assertEqual(asked, ["mailing-list-My- run-1.csv", "websites-My- run-1.csv"])

    def test_the_preview_counts_each_address_once_and_a_token_is_used_once(self):
        self.api.exclude(self.run_id, ["jane@a.test"])
        preview = self.api.export_preview(self.run_id, ["agent@b.test"])
        self.assertEqual((preview["total"], preview["authors"], preview["reps"]), (1, 0, 1))
        self.assertEqual(preview["not_included"], {"excluded": 1, "exported_before": 0, "unticked": 1})
        self.assertIn("error", self.api.export_mailing_list("nonsense", self.dest()))
        self.assertTrue(self.api.export_mailing_list(preview["token"], self.dest())["saved"])
        self.assertIn("error", self.api.export_mailing_list(preview["token"], self.dest("b.csv")))
        newer = self.api.export_preview(self.run_id, ["joe@a.test"])
        self.assertIn("error", self.api.export_mailing_list(preview["token"], self.dest("c.csv")))
        self.api.export_preview(self.run_id, ["joe@a.test"])  # a newer preview replaces the older
        self.assertIn("error", self.api.export_mailing_list(newer["token"], self.dest("d.csv")))

    def test_an_address_put_on_the_list_after_the_preview_is_not_written(self):
        preview = self.api.export_preview(self.run_id, ["jane@a.test", "joe@a.test"])
        self.listed("jane@a.test")
        changed = self.api.export_mailing_list(preview["token"], self.dest())
        self.assertTrue(changed["changed"])
        self.assertFalse((self.tmp / "desk").exists())
        self.assertEqual(changed["preview"]["total"], 1)
        saved = self.api.export_mailing_list(changed["preview"]["token"], self.dest())
        self.assertEqual([r["email"] for r in self.read(saved["path"])], ["joe@a.test"])

    def test_a_running_run_refuses_exports(self):
        with patch.object(self.api._run, "snapshot", lambda: {"run_id": self.run_id, "state": "running"}):
            self.assertIn("still going", self.api.export_preview(self.run_id, [])["error"])
            self.assertIn("still going", self.api.export_report(self.run_id, self.dest())["error"])

    def test_block_domain_refuses_free_mail_and_nonsense_and_lists_the_domain(self):
        for bad in ("gmail.com", "@Gmail.com", "nonsense", "a b.test", ""):
            self.assertIn("error", self.api.block_domain(bad), bad)
        self.assertIn("shared by many people", self.api.block_domain("gmail.com")["error"])
        self.assertFalse(suppress.DO_NOT_EMAIL.with_suffix(".txt").exists())
        run2 = make_run([{"url": "https://c.test/", "author": ["z@a.test"]}])
        self.assertEqual(self.api.block_domain("@A.test")["added"], 1)
        for run in (self.run_id, run2):
            self.assertNotIn("a.test", " ".join(p["address"] for p in self.api.review(run)["recipients"]))
        self.assertEqual(self.api.get_do_not_email()["entries"], ["@a.test"])

    def test_review_flags_free_mail_recipients(self):
        run_id = make_run([{"url": A, "author": ["x@gmail.com", "y@a.test"]}])
        self.assertEqual({p["address"]: p["free_mail"] for p in self.api.review(run_id)["recipients"]},
                         {"x@gmail.com": True, "y@a.test": False})

    def test_exported_files_are_readable_like_every_other_file(self):
        import stat
        preview = self.api.export_preview(self.run_id, ["jane@a.test"])
        mail = self.api.export_mailing_list(preview["token"], self.dest("m.csv"))
        report = self.api.export_report(self.run_id, self.dest("r.csv"))
        for path in (mail["path"], report["path"]):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)

    def test_block_addresses_takes_one_address_per_element_only(self):
        suppress.DO_NOT_EMAIL.with_suffix(".txt").write_text("old@a.test\n")
        before = suppress.DO_NOT_EMAIL.with_suffix(".txt").read_text()
        for bad in (["x@example.com @gmail.com"], ["x@example.com y@example.com"], ["@gmail.com"], [" x@example.com"], ["nonsense"]):
            self.assertEqual(self.api.block_addresses(bad), {"error": "Nothing was added. Give email addresses."}, bad)
        self.assertEqual(suppress.DO_NOT_EMAIL.with_suffix(".txt").read_text(), before)

    def test_block_addresses_takes_addresses_only(self):
        self.assertIn("error", self.api.block_addresses(["@a.test"]))
        self.assertIn("error", self.api.block_addresses([]))
        self.assertEqual(self.api.block_addresses(["Jane@a.test"])["added"], 1)
        self.assertEqual([p["address"] for p in self.api.review(self.run_id)["recipients"]], ["joe@a.test", "agent@b.test"])
