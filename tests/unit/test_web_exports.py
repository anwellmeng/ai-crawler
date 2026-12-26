"""Exports on the web, 4.3: preview, confirm, download; "previously exported" without saying whose; the
do-not-email list racing an export at every step; the formula guard in every web CSV. Real routes and a real
Postgres; no DNS is asked (conftest). Skipped without TEST_DATABASE_URL."""

import csv as csvlib
import datetime as dt
import io
import json
import threading
import time
import uuid
from unittest.mock import patch

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from author_crawler import export, mail, suppress  # noqa: E402
from author_crawler.ingest import ListPlan, PlannedSite  # noqa: E402
from author_crawler.web import api, auth, results, reviews, sheets  # noqa: E402
from tests.unit.test_web_results import ResultsBase  # noqa: E402
from tests.unit.test_web_screens import csv  # noqa: E402

KEY = "made-up-export-key-for-tests-" + "k" * 20
SECRET = "c" * 40


def rows_of(text):
    return list(csvlib.reader(io.StringIO(text)))


class ExportsBase(ResultsBase):
    key = KEY

    def setUp(self):
        super().setUp()
        with self.owner() as conn:
            conn.execute("TRUNCATE app.export_digests")       # shared: one database for the whole class
        self.page = self.client(self.ann)
        self.other = self.client(self.ben)

    def client(self, user, key=...):
        token = auth.new_token()
        app = api.create_app(store=self.store, google=None, keys=None, cookie_secret=SECRET, base_url="https://crawler.example",
                             jobs=self.jobs, export_key=self.key if key is ... else key)
        with self.owner() as conn:
            conn.execute("INSERT INTO app.sessions (token_hash, owner_id, expires_at) VALUES (%s, %s, now() + interval '1 day')",
                         (auth.token_hash(token), user))
        client = TestClient(app, base_url="https://crawler.example", headers={"X-Requested-With": "author-crawler"})
        client.cookies.set("__Host-session", auth.session_cookie(SECRET, token))
        return client

    def preview(self, run, *selection, page=None):
        return (page or self.page).post(f"/api/runs/{run}/export-preview", json={"selection": list(selection)})

    def previewed(self, run, *selection, page=None):
        reply = self.preview(run, *selection, page=page)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def confirm(self, preview, page=None):
        return (page or self.page).post("/api/exports", json={"preview": preview["id"] if isinstance(preview, dict) else preview})

    def download(self, export, page=None):
        return (page or self.page).get(f"/api/exports/{export['id']}/file")

    def exported(self, run, *selection, page=None):
        """The whole way: preview, confirm, download. Returns the export and the file's rows."""
        made = self.confirm(self.previewed(run, *selection, page=page), page=page)
        self.assertEqual(made.status_code, 201, made.text)
        file = self.download(made.json(), page=page)
        self.assertEqual(file.status_code, 200, file.text)
        return made.json(), rows_of(file.text)

    def finish_search(self, *names):
        """As the page does: the results are opened, which looks the mail domains up, before any export."""
        started = super().finish_search(*names)
        self.results_of(started["run_id"])
        return started

    def search_of(self, page, *names):
        started = self.begin(self.upload(csv(*names), page=page).json(), page=page, refresh="none").json()
        self.settle()
        self.results_of(started["run_id"], page)
        return started["run_id"]

    def recipient(self, run, address, page=None):
        return next(r for r in self.results_of(run, page)["recipients"] if r["address"] == address)

    def count(self, sql, user=None):
        return self.rows(user or self.ann, f"SELECT count(*) AS n FROM {sql}")[0]["n"]


class TestTheWay(ExportsBase):
    def test_preview_confirm_download(self):
        run = self.finish_search("a", "b", "c")["run_id"]
        self.exclude(run, "me@c.example")
        shown = self.previewed(run, "me@a.example", " me@a.example ", "stranger@nowhere.example")
        self.assertEqual({k: shown[k] for k in ("total", "authors", "reps", "publisher_possible", "again", "not_included")},
                         {"total": 1, "authors": 1, "reps": 0, "publisher_possible": 0, "again": 0,
                          "not_included": {"excluded": 1, "exported_before": 0, "unticked": 1}})
        self.assertTrue(shown["file_name"].startswith("mailing-list-") and shown["file_name"].endswith(".csv"))
        self.assertEqual(self.count("app.exports"), 0)                                  # a preview exports nothing
        made = self.confirm(shown)
        self.assertEqual(made.status_code, 201, made.text)
        export_view = made.json()
        self.assertEqual((export_view["written"], export_view["available"], export_view["file_name"]), (1, True, shown["file_name"]))
        again = self.confirm(shown)                                                      # the same press, or a lost reply
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["id"], export_view["id"])
        self.assertEqual(self.count("app.exports"), 1)
        file = self.download(export_view)
        self.assertEqual(file.status_code, 200)
        self.assertIn("attachment", file.headers["content-disposition"])
        self.assertIn(shown["file_name"], file.headers["content-disposition"])
        rows = rows_of(file.text)
        self.assertEqual(rows[0], export._MAIL_COLUMNS)
        self.assertEqual([r[0] for r in rows[1:]], ["me@a.example"])
        self.assertEqual(self.download(export_view).text, file.text)                    # again: the same, nothing recorded
        self.assertEqual((self.count("app.exports"), self.count("app.export_recipients")), (1, 1))
        listed = self.page.get(f"/api/runs/{run}/exports").json()["exports"]
        self.assertEqual([e["id"] for e in listed], [export_view["id"]])
        self.assertNotIn("me@a.example", json.dumps(listed))
        a = self.recipient(run, "me@a.example")
        self.assertEqual((a["previously_exported"], a["selected_by_default"]), ({"date": dt.datetime.now(dt.UTC).date().isoformat()}, False))
        self.assertEqual(self.recipient(run, "me@b.example")["previously_exported"], None)

    def test_ticked_again_it_goes_again_and_says_so(self):
        run = self.finish_search("a")["run_id"]
        self.exported(run, "me@a.example")
        shown = self.previewed(run, "me@a.example")
        self.assertEqual((shown["total"], shown["again"]), (1, 1))
        self.assertEqual(self.previewed(run)["not_included"]["exported_before"], 1)
        self.assertEqual(self.confirm(shown).status_code, 201)

    def test_what_is_refused(self):
        run = self.finish_search("a")["run_id"]
        for body in ({}, {"selection": "me@a.example"}, {"selection": ["x@a.example"] * 20_001}, {"selection": ["x" * 321]},
                     {"selection": [], "more": 1}):
            with self.subTest(body=str(body)[:40]):
                self.assertEqual(self.page.post(f"/api/runs/{run}/export-preview", json=body).status_code, 422)
        shown = self.previewed(run, "me@a.example")
        for reply in (self.preview(run, "me@a.example", page=self.other), self.confirm(shown, page=self.other),
                      self.confirm(str(uuid.uuid4())), self.confirm("not-an-id"),
                      self.other.get(f"/api/runs/{run}/exports"), self.other.get(f"/api/runs/{run}/report.csv")):
            with self.subTest(reply.request.url.path):
                self.assertIn(reply.status_code, (404, 422))
        made = self.confirm(shown).json()
        self.assertEqual(self.download(made, page=self.other).status_code, 404)
        self.assertEqual(self.count("app.export_previews", self.ben), 0)

    def test_signed_out_is_refused_before_the_body_is_read(self):
        run = self.finish_search("a")["run_id"]
        self.page.cookies.clear()
        big = json.dumps({"selection": ["x@a.example"] * 400_000})
        self.assertEqual(self.page.post(f"/api/runs/{run}/export-preview", content=big,
                                        headers={"Content-Type": "application/json"}).status_code, 401)

    def test_not_while_the_search_goes(self):
        run = self.finish_search("a", "b")["run_id"]
        shown = self.previewed(run, "me@a.example")
        self.assertEqual(self.press(run, "refresh").status_code, 201)                  # going again
        for reply in (self.confirm(shown), self.preview(run, "me@a.example"), self.page.get(f"/api/runs/{run}/report.csv")):
            with self.subTest(reply.request.url.path):
                self.assertEqual(reply.status_code, 409, reply.text)
                self.assertIn("still going", reply.json()["detail"])
        self.assertEqual(self.count("app.exports"), 0)
        self.settle()
        self.assertEqual(self.confirm(self.previewed(run, "me@a.example")).status_code, 201)

    def test_without_a_key_nothing_is_exported(self):
        run = self.finish_search("a")["run_id"]
        shown = self.previewed(run, "me@a.example")
        keyless = self.client(self.ann, key=None)
        for reply in (self.preview(run, "me@a.example", page=keyless), self.confirm(shown, page=keyless)):
            with self.subTest(reply.request.url.path):
                self.assertEqual(reply.status_code, 409)
                self.assertIn("isn't set up", reply.json()["detail"])
        self.assertEqual(self.count("app.exports"), 0)
        self.assertEqual(keyless.get(f"/api/runs/{run}/report.csv").status_code, 200)
        self.assertEqual(keyless.get(f"/api/runs/{run}/results").status_code, 200)

    def test_a_failed_write_records_nothing(self):
        run = self.finish_search("a")["run_id"]
        shown = self.previewed(run, "me@a.example")
        with patch.object(sheets, "csv_text", side_effect=RuntimeError("disk")):
            self.assertEqual(self.confirm(shown).status_code, 500)
        self.assertEqual((self.count("app.exports"), self.count("app.export_recipients")), (0, 0))
        with self.owner() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM app.export_digests").fetchone()[0], 0)
        self.assertEqual(self.confirm(shown).status_code, 201)                         # the preview is still good

    def test_files_go_after_seven_days(self):
        run = self.finish_search("a")["run_id"]
        made, _ = self.exported(run, "me@a.example")
        self.write("UPDATE app.exports SET expires_at = now() - interval '1 minute'")
        gone = self.download(made)
        self.assertEqual(gone.status_code, 410)
        self.assertIn("7 days", gone.json()["detail"])
        self.assertEqual(self.rows(self.ann, "SELECT text FROM app.exports")[0]["text"], None)
        self.assertEqual(self.page.get(f"/api/runs/{run}/exports").json()["exports"][0]["available"], False)
        self.assertEqual(self.recipient(run, "me@a.example")["previously_exported"]["date"] is not None, True)   # still counts


class TestRaces(ExportsBase):
    def test_a_block_between_preview_and_confirm(self):
        run = self.finish_search("a", "b")["run_id"]
        shown = self.previewed(run, "me@a.example", "me@b.example")
        self.added("me@a.example", self.other)
        changed = self.confirm(shown)
        self.assertEqual(changed.status_code, 409, changed.text)
        self.assertIn("Something changed", changed.json()["detail"])
        new = changed.json()["preview"]
        self.assertEqual((new["total"], new["blocked"]["listed"]), (1, 1))
        self.assertNotEqual(new["id"], shown["id"])
        replaced = self.confirm(shown)                                                   # the old one, again
        self.assertEqual((replaced.status_code, replaced.json()["preview"]["id"]), (409, new["id"]))
        self.assertEqual(self.count("app.exports"), 0)
        made = self.confirm(new)
        self.assertEqual(made.status_code, 201)
        text = self.download(made.json()).text
        self.assertNotIn("me@a.example", text)
        self.assertIn("me@b.example", text)

    def test_a_block_during_confirm(self):
        """The block holds the protection lock; the confirm waits for it and then sees the block."""
        run = self.finish_search("a", "b")["run_id"]
        shown = self.previewed(run, "me@a.example", "me@b.example")
        replies = []
        with self.store.as_user(self.ben) as conn:
            conn.execute("SELECT * FROM app.change_blocks(%s, %s)", (["me@a.example"], []))
            confirming = threading.Thread(target=lambda: replies.append(self.confirm(shown)))
            confirming.start()
            time.sleep(1.5)
            self.assertTrue(confirming.is_alive())                                      # waiting for the lock
        confirming.join(30)
        self.assertEqual(replies[0].status_code, 409, replies[0].text)
        self.assertEqual(replies[0].json()["preview"]["total"], 1)
        self.assertEqual(self.count("app.exports"), 0)

    def test_a_block_between_confirm_and_download(self):
        run = self.finish_search("a", "b")["run_id"]
        made, _ = self.exported(run, "me@a.example", "me@b.example")
        self.added("@sub.a.example")                                                     # covers nothing in the file
        self.assertEqual(self.download(made).status_code, 200)
        self.added("@a.example")
        withdrawn = self.download(made)
        self.assertEqual(withdrawn.status_code, 410)
        self.assertIn("withdrawn", withdrawn.json()["detail"])
        self.assertNotIn("a.example", withdrawn.text.replace("do-not-email", ""))
        self.remove("@a.example")
        self.assertEqual(self.download(made).status_code, 410)                         # for good
        self.assertEqual(self.rows(self.ann, "SELECT text IS NULL AS gone, withdrawn_at IS NOT NULL AS w FROM app.exports")[0], {"gone": True, "w": True})

    def test_one_address_swapped_for_another_with_the_same_total(self):
        run = self.finish_search("a")["run_id"]
        shown = self.previewed(run, "me@a.example", "new@a.example")
        self.assertEqual(shown["total"], 1)
        self.write("UPDATE app.site_results SET author_emails = 'new@a.example' WHERE site_id = (SELECT id FROM app.sites WHERE url = 'https://a.example')")
        self.write("UPDATE app.sites SET author_emails = 'new@a.example' WHERE url = 'https://a.example'")
        self.assertEqual([r["address"] for r in self.results_of(run)["recipients"]], ["new@a.example"])
        changed = self.confirm(shown)
        self.assertEqual(changed.status_code, 409, changed.text)
        self.assertEqual(changed.json()["preview"]["total"], 1)
        self.assertEqual(self.count("app.exports"), 0)

    def test_a_retry_starting_during_confirm(self):
        """A start updates the search's row; the confirm waits for it and then sees the search going."""
        run = self.finish_search("a")["run_id"]
        shown = self.previewed(run, "me@a.example")
        replies = []
        with self.store.as_user(self.ann) as conn:                                       # as Jobs._start does
            conn.execute("INSERT INTO app.jobs (owner_id, run_id, idempotency_key) VALUES (%s, %s, 'refresh:test')", (self.ann, run))
            conn.execute("UPDATE app.runs SET state = 'running' WHERE id = %s", (run,))
            confirming = threading.Thread(target=lambda: replies.append(self.confirm(shown)))
            confirming.start()
            time.sleep(1.5)
            self.assertTrue(confirming.is_alive())
        confirming.join(30)
        self.assertEqual(replies[0].status_code, 409, replies[0].text)
        self.assertIn("still going", replies[0].json()["detail"])
        self.assertEqual(self.count("app.exports"), 0)

    def test_two_exports_of_one_address(self):
        run = self.finish_search("a")["run_id"]
        first, second = self.previewed(run, "me@a.example"), self.previewed(run, "me@a.example")
        self.assertEqual(self.confirm(first).status_code, 201)
        later = self.confirm(second)
        self.assertEqual(later.status_code, 409, later.text)
        self.assertEqual(later.json()["preview"]["again"], 1)

    def test_two_exports_at_the_same_moment(self):
        run = self.finish_search("a")["run_id"]
        mine = self.search_of(self.other, "a")
        shown = [(self.previewed(run, "me@a.example"), self.page), (self.previewed(mine, "me@a.example", page=self.other), self.other)]
        replies, gate = [], threading.Barrier(2)

        def go(preview, page):
            gate.wait()
            replies.append(self.confirm(preview, page=page).status_code)
        threads = [threading.Thread(target=go, args=pair) for pair in shown]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(sorted(replies), [201, 409])

    def test_a_domain_that_stops_taking_mail(self):
        run = self.finish_search("a", "b")["run_id"]
        shown = self.previewed(run, "me@a.example", "me@b.example")
        with patch.object(mail, "check_domains", side_effect=lambda ds: {d: "no mail server" for d in ds if d == "a.example"}):
            changed = self.confirm(shown)
        self.assertEqual(changed.status_code, 409, changed.text)
        self.assertEqual(changed.json()["preview"]["total"], 1)

    def test_mail_domains_are_checked_in_rounds(self):
        run = self.finish_search("a", "b")["run_id"]
        shown = self.previewed(run, "me@a.example", "me@b.example")
        slow = lambda ds: time.sleep(0.5) or {}                                          # noqa: E731
        with patch.object(results, "LOOKUP_SECONDS", 0.05), patch.object(mail, "check_domains", side_effect=slow):
            waiting = self.confirm(shown)
        self.assertEqual(waiting.status_code, 202, waiting.text)
        self.assertEqual(waiting.json()["checking"], 2)
        self.assertEqual(self.count("app.exports"), 0)
        done = self.confirm(shown)
        self.assertEqual(done.status_code, 201, done.text)


class TestWhoseItIs(ExportsBase):
    def test_someone_elses_export_says_only_that(self):
        theirs = self.search_of(self.other, "a")
        made, _ = self.exported(theirs, "me@a.example", page=self.other)
        run = self.finish_search("a", "b")["run_id"]
        found = self.results_of(run)
        a = self.recipient(run, "me@a.example")
        self.assertEqual((a["previously_exported"], a["selected_by_default"]), ({"date": None}, False))
        self.assertEqual(self.previewed(run)["not_included"]["exported_before"], 1)
        said = json.dumps(found) + json.dumps(self.previewed(run, "me@a.example"))
        self.assertNotIn(made["created_at"][:10], json.dumps(found["recipients"]))
        for secret in (made["id"], str(theirs), "Ben"):
            self.assertNotIn(secret, said)
        self.assertEqual(self.count("app.exports"), 0)                                  # Ann sees none of Ben's rows
        self.assertEqual(self.count("app.export_recipients"), 0)
        self.assertEqual(self.download(made).status_code, 404)

    def test_fingerprints_only_and_unreadable(self):
        run = self.finish_search("a", "b")["run_id"]
        self.exported(run, "me@a.example", "me@b.example")
        with self.owner() as conn:
            stored = [bytes(r[0]) for r in conn.execute("SELECT digest FROM app.export_digests").fetchall()]
            columns = [r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = 'app' "
                                                  "AND table_name = 'export_digests'").fetchall()]
        self.assertEqual(columns, ["digest"])
        self.assertEqual(len(stored), 2)
        self.assertTrue(all(len(d) == 32 for d in stored))
        self.assertFalse(any(b"example" in d for d in stored))
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), self.store.as_user(self.ann) as conn:
            conn.execute("SELECT * FROM app.export_digests")
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), self.store.as_user(self.ann) as conn:
            conn.execute("DELETE FROM app.export_digests")

    def test_another_key_knows_nothing(self):
        """The fingerprint is keyed: the same address under another key is not known."""
        run = self.finish_search("a")["run_id"]
        self.exported(run, "me@a.example")
        theirs = self.search_of(self.other, "a")
        self.assertEqual(self.recipient(theirs, "me@a.example", self.other)["previously_exported"], {"date": None})
        other_key = self.client(self.ben, key="another-made-up-key-" + "z" * 20)
        self.assertEqual(self.recipient(theirs, "me@a.example", other_key)["previously_exported"], None)

    def test_capitals_make_the_same_fingerprint(self):
        theirs = self.search_of(self.other, "a")
        self.write("UPDATE app.site_results SET author_emails = 'Me@A.example' WHERE owner_id = %s", self.ben)
        self.write("UPDATE app.sites SET author_emails = 'Me@A.example' WHERE owner_id = %s", self.ben)
        self.assertEqual([r["address"] for r in self.results_of(theirs, self.other)["recipients"]], ["Me@A.example"])
        _, rows = self.exported(theirs, "Me@A.example", page=self.other)
        self.assertEqual([r[0] for r in rows[1:]], ["Me@A.example"])                    # the file keeps it as found
        run = self.finish_search("a")["run_id"]
        self.assertEqual(self.recipient(run, "me@a.example")["previously_exported"], {"date": None})

    def test_unblocking_brings_back_neither_an_exclusion_nor_an_export(self):
        run = self.finish_search("a", "b")["run_id"]
        self.exported(run, "me@a.example")
        self.exclude(run, "me@b.example")
        self.added("me@a.example me@b.example")
        self.assertEqual(self.results_of(run)["recipients"], [])
        self.remove("me@a.example", "me@b.example")
        self.assertEqual([(r["address"], r["selected_by_default"]) for r in self.results_of(run)["recipients"]],
                         [("me@a.example", False), ("me@b.example", False)])


class TestFiles(ExportsBase):
    def test_the_guard(self):
        self.assertEqual([sheets.guard(c) for c in ("=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx", "\nx", "a=b", "", "'x")],
                         ["'=1+1", "'+1", "'-1", "'@SUM(A1)", "'\tx", "'\rx", "'\nx", "a=b", "", "'x"])
        text = sheets.csv_text(["email", "note"], [["-odd@a.example", "=HYPERLINK(1)"]], frozenset(), keep=(0,))
        self.assertEqual(rows_of(text)[1], ["-odd@a.example", "'=HYPERLINK(1)"])
        self.assertEqual(rows_of(sheets.csv_text(["n"], [["see me@a.example"]], frozenset({"me@a.example"})))[1][0], f"see {suppress.REMOVED}")
        with self.assertRaises(TypeError):
            sheets.csv_text(["n"], [["x"]], None)
        plan = ListPlan("x.csv", [PlannedSite("https://a.example", "a.example", [("https://awards.example/p", "=evil")])])
        self.assertEqual(rows_of(reviews.ingest_csv(plan, frozenset()))[1], ["https://a.example", "https://awards.example/p", "'=evil"])

    def test_an_address_a_spreadsheet_would_run_is_checked_by_hand(self):
        run = self.finish_search("a", "b")["run_id"]
        for url, odd in (("https://a.example", "+me@a.example"), ("https://b.example", "-me@b.example")):
            self.write("UPDATE app.site_results SET author_emails = %s WHERE site_id = (SELECT id FROM app.sites WHERE url = %s)", odd, url)
        found = self.results_of(run)
        self.assertEqual(found["recipients"], [])
        for site in found["websites"]:
            self.assertEqual(site["status"], "check by hand")
            self.assertEqual([a["state"] for a in site["addresses"]], ["unverified"])
        self.assertEqual(self.previewed(run, "+me@a.example", "-me@b.example")["total"], 0)

    def test_cells_from_strangers_in_every_file(self):
        review = self.upload(csv("a", "b"), name="=HYPERLINK(evil).csv").json()
        run = self.begin(review, refresh="none").json()["run_id"]
        self.settle()
        self.results_of(run)
        self.write("UPDATE app.sites SET crawl_error = '=cmd|calc' WHERE url = 'https://b.example'")
        self.write("UPDATE app.site_results SET crawl_note = '=cmd|calc' WHERE site_id = (SELECT id FROM app.sites WHERE url = 'https://b.example')")
        report = self.page.get(f"/api/runs/{run}/report.csv")
        self.assertEqual(report.status_code, 200, report.text)
        rows = rows_of(report.text)
        self.assertEqual(rows[0], export._COLUMNS)
        cells = [c for r in rows[1:] for c in r]
        self.assertFalse([c for c in cells if c[:1] in ("=", "+", "-", "@")], cells)
        self.assertIn("'=HYPERLINK(evil)", cells)
        self.assertEqual(self.count("app.exports"), 0)                                  # a report records nothing
        _, mailing = self.exported(run, "me@a.example", "me@b.example")
        self.assertEqual([r[0] for r in mailing[1:]], ["me@a.example", "me@b.example"])
        self.assertFalse([c for r in mailing[1:] for c in r if c[:1] in ("=", "+", "-", "@")])
        websites = self.page.get(f"/api/reviews/{self.upload(csv('c'), name='=SUM(1).csv').json()['id']}/websites.csv")
        self.assertEqual(websites.status_code, 200)
        self.assertFalse([c for r in rows_of(websites.text)[1:] for c in r if c[:1] in ("=", "+", "-", "@")])

    def test_a_blocked_address_hidden_in_a_web_address(self):
        review = self.upload(csv("a", "b", extra="https://c.example,https://awards.example/list?who=me%40a.example\n")).json()
        run = self.begin(review, refresh="none").json()["run_id"]
        self.settle()
        self.results_of(run)
        self.added("@a.example")
        _, mailing = self.exported(run, "me@b.example", "me@c.example")
        text = json.dumps(mailing)
        self.assertNotIn("me%40a.example", text)
        self.assertNotIn("me@a.example", text)
        report = self.page.get(f"/api/runs/{run}/report.csv").text
        self.assertNotIn("me%40a.example", report)
        self.assertNotIn("me@a.example", report)
