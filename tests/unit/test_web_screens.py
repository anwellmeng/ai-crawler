"""What the page asks the service: lists to review, starting them, searches and results. Real routes and
a real Postgres; containers are played by hand and no DNS is asked. Skipped without TEST_DATABASE_URL."""

import io
import threading
import time
import uuid
import zipfile
from unittest.mock import patch
from urllib.parse import quote

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
import openpyxl  # noqa: E402

from author_crawler import mail  # noqa: E402
from author_crawler.web import results, upload  # noqa: E402
from tests.unit.test_web_jobs import JobsBase, TestRoutes  # noqa: E402


def csv(*names, extra=""):
    return ("url\n" + "".join(f"https://{n}.example\n" for n in names) + extra).encode()


def xlsx(rows):
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class ScreensBase(JobsBase):
    def setUp(self):
        super().setUp()
        self.page = TestRoutes.client(self, self.ann)
        self.other = TestRoutes.client(self, self.ben)

    def upload(self, data, name="authors.csv", page=None):
        return (page or self.page).post("/api/reviews", content=data, headers={"X-File-Name": quote(name), "Content-Type": "application/octet-stream"})

    def begin(self, review, page=None, key=None, **body):
        return (page or self.page).post(f"/api/reviews/{review['id']}/start", json={"seen": review["stamp"], **body},
                                        headers={"Idempotency-Key": key or uuid.uuid4().hex})

    def again(self, review):
        return self.page.get(f"/api/reviews/{review['id']}").json()

    def finish_search(self, *names):
        started = self.begin(self.upload(csv(*names)).json(), refresh="none").json()
        self.settle()
        return started

    def write(self, sql, *params):
        """As the owner: some of it the app itself may not do."""
        tables = ("site_results", "paid_calls", "sites", "attempts")
        with self.owner() as conn:
            for t in tables:
                conn.execute(f"ALTER TABLE app.{t} NO FORCE ROW LEVEL SECURITY")
            conn.execute(sql, params)
            for t in tables:
                conn.execute(f"ALTER TABLE app.{t} FORCE ROW LEVEL SECURITY")


class TestUpload(ScreensBase):
    def test_a_csv_and_a_workbook(self):
        made = self.upload(csv("a", "b", "a", extra="not a website\nhttps://amazon.com/x\n"), "My list (2026).csv")
        review = made.json()
        self.assertEqual(made.status_code, 201)
        self.assertEqual((review["file_name"], review["total"], review["counts"]["new"], review["repeated"], review["blocked"], review["unusable_count"]),
                         ("My list (2026).csv", 2, 2, 1, 1, 1))
        self.assertEqual(review["unusable"], [{"line": 5, "text": "not a website"}])
        self.assertEqual(review["estimate"], {"per_site": None, "low_each": None, "high_each": None})
        book = self.upload(xlsx([["name", "website"], ["Ann", "https://c.example"], ["=1+1", "https://d.example"]]), "écrivains.xlsx").json()
        self.assertEqual((book["file_name"], book["total"]), ("écrivains.xlsx", 2))
        self.assertEqual([r["id"] for r in self.page.get("/api/reviews").json()["reviews"]], [book["id"], review["id"]])
        self.assertEqual(self.rows(self.ann, "SELECT count(*) AS n FROM app.runs")[0]["n"], 0)      # nothing started

    def test_names_from_strangers(self):
        for given, kept in (("../../etc/passwd.csv", "passwd.csv"), ("C:\\Users\\me\\list.csv", "list.csv"), ("a\x00b\r\nc.csv", "abc.csv"), ("", "list.csv"),
                            ("..", "list.csv"), ("x" * 300 + ".csv", "x" * 116 + ".csv"), ("漢" * 200 + ".csv", None), ("<img src=x>.csv", "<img src=x>.csv")):
            with self.subTest(given[:20]):
                name = upload.safe_name(quote(given))
                self.assertTrue(kept is None or name == kept, name)
                self.assertLessEqual(len(name.encode()), 200)
                self.assertNotIn("/", name)

    def test_what_cannot_be_used_says_why_and_shows_no_path(self):
        cases = {"empty": (b"", "a.csv"), "no url": (b"name\nAnn\n", "a.csv"), "export": (b"url,contact_links\nhttps://a.example,\n", "a.csv"), "old": (b"\xd0\xcf\x11", "a.xls"),
                 "not a workbook": (b"hello", "a.xlsx"), "two columns": (b"x,first,second\n1,https://a.example,https://b.example\n", "a.csv")}
        for name, (data, file) in cases.items():
            with self.subTest(name):
                reply = self.upload(data, file)
                self.assertEqual(reply.status_code, 422)
                detail = reply.json()["detail"]
                self.assertIn(file, detail)
                self.assertNotIn("ingested", detail)
                for hint in ("/tmp", "/var", "upload-"):
                    self.assertNotIn(hint, detail)
        self.assertEqual(self.page.get("/api/reviews").json(), {"reviews": []})

    def test_files_made_to_hurt(self):
        def bomb(entries):
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                for name, data in entries:
                    z.writestr(name, data)
            return out.getvalue()
        real = zipfile.ZipFile(io.BytesIO(xlsx([["url"], ["https://a.example"]])))
        parts = [(i.filename, real.read(i)) for i in real.infolist()]
        entity = [(n, d.replace(b"<worksheet", b'<!DOCTYPE x [<!ENTITY a "aaaa">]><worksheet', 1) if n.endswith("sheet1.xml") else d) for n, d in parts]
        far = [(n, d.replace(b'r="A2"', b'r="XFD1048576"') if n.endswith("sheet1.xml") else d) for n, d in parts]
        for name, data in (("big", bomb([("xl/worksheets/sheet1.xml", b"0" * 60_000_000)])), ("many", bomb([(f"f{i}", b"") for i in range(2_000)])),
                           ("entities", bomb(entity)), ("a far corner", bomb(far))):
            with self.subTest(name):
                began = time.monotonic()
                self.assertEqual(self.upload(data, "a.xlsx").status_code, 422)
                self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(self.upload(csv(*(f"s{i}" for i in range(5_001)))).status_code, 422)
        self.assertEqual(self.upload(b"x" * (5 * 1024 * 1024 + 1)).status_code, 413)
        self.assertEqual(self.upload(csv("fine")).status_code, 201)

    def test_nothing_is_read_from_someone_signed_out(self):
        self.page.cookies.clear()
        with patch.object(upload, "read", side_effect=AssertionError("read")):
            self.assertEqual(self.upload(csv("a")).status_code, 401)

    def test_twenty_lists_at_most(self):
        for n in range(20):
            self.assertEqual(self.upload(csv(f"s{n}")).status_code, 201)
        full = self.upload(csv("more"))
        self.assertEqual(full.status_code, 409)
        first = self.page.get("/api/reviews").json()["reviews"][0]
        self.assertEqual(self.page.delete(f"/api/reviews/{first['id']}").status_code, 204)
        self.assertEqual(self.upload(csv("more")).status_code, 201)

    def test_old_lists_go(self):
        review = self.upload(csv("a")).json()
        self.rows_do("UPDATE app.reviews SET created_at = now() - interval '31 days'")
        self.assertEqual(self.page.get(f"/api/reviews/{review['id']}").status_code, 404)
        self.assertEqual(self.page.get("/api/reviews").json(), {"reviews": []})
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.reviews"), [])

    def rows_do(self, sql):
        with self.store.as_user(self.ann) as conn:
            conn.execute(sql)


class TestStart(ScreensBase):
    def test_from_a_file_to_a_search(self):
        review = self.upload(csv("a", "b")).json()
        reply = self.begin(review)
        self.assertEqual(reply.status_code, 201)
        job = reply.json()["job"]
        self.assertEqual((job["state"], job["phase"], job["starting"], job["step"], job["file_name"], job["cost"]), ("running", "crawl", True, 1, "authors.csv", 0))
        self.jobs.claim(*self.containers.launched[0][1:3])
        self.assertFalse(self.page.get("/api/jobs?active=1").json()["jobs"][0]["starting"])
        self.assertEqual(self.page.get(f"/api/reviews/{review['id']}").status_code, 404)      # it is a search now
        self.assertIsNone(self.rows(self.ann, "SELECT plan FROM app.reviews")[0]["plan"])

    def test_starting_again_in_each_phase(self):
        self.begin(self.upload(csv("a")).json())
        self.container(*self.containers.launched[0][:3])
        job = self.page.get("/api/jobs?active=1").json()["jobs"][0]
        self.assertEqual((job["phase"], job["starting"], job["step"]), ("analyze", True, 2))

    def test_a_double_click_and_two_tabs_make_one_search(self):
        review, replies, barrier = self.upload(csv("a", "b")).json(), [], threading.Barrier(6)

        def click(n):
            page = TestRoutes.client(self, self.ann)
            barrier.wait()
            replies.append(self.begin(review, page=page, key=f"click-000{n % 2}"))
        threads = [threading.Thread(target=click, args=(n,)) for n in range(6)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        self.assertEqual({r.status_code for r in replies}, {201})
        self.assertEqual(len({(r.json()["run_id"], r.json()["job"]["id"]) for r in replies}), 1)
        self.assertEqual((len(self.rows(self.ann, "SELECT 1 FROM app.runs")), len(self.containers.launched)), (1, 1))

    def test_a_start_that_broke_off_is_finished_not_repeated(self):
        review = self.upload(csv("a")).json()
        with patch.object(self.jobs, "start", side_effect=psycopg.OperationalError("gone")):
            self.assertEqual(self.begin(review).status_code, 503)
        self.assertEqual(self.begin(review).status_code, 201)
        self.assertEqual((len(self.rows(self.ann, "SELECT 1 FROM app.runs")), len(self.rows(self.ann, "SELECT 1 FROM app.jobs"))), (1, 1))

    def test_a_changed_reuse_age_is_shown_before_anything_starts(self):
        """The desktop's defect: saving a reuse age lost the review."""
        self.finish_search("a", "b")
        self.write("UPDATE app.site_results SET crawled_at = crawled_at - interval '100 days'")
        review = self.upload(csv("a", "b", "c")).json()
        self.assertEqual((review["counts"]["reuse"], review["counts"]["new"]), (2, 1))
        self.page.put("/api/settings", json={"reuse_days": 30, "time_zone": "UTC"})
        launched = len(self.containers.launched)
        refused = self.begin(review)
        self.assertEqual(refused.status_code, 409)
        now = refused.json()["review"]
        self.assertEqual((now["id"], now["total"], now["counts"]["outdated"], now["reuse_days"]), (review["id"], 3, 2, 30))
        self.assertEqual([o["age_days"] for o in now["outdated"]], [100, 100])
        self.assertEqual(len(self.containers.launched), launched)
        self.assertEqual(self.begin(now).status_code, 422)      # the older ones need a choice
        done = self.begin(now, refresh=[now["outdated"][0]["url"]])
        self.assertEqual(done.status_code, 201)
        pins = self.rows(self.ann, "SELECT refresh_requested_at IS NOT NULL AS again, result_id IS NOT NULL AS pinned FROM app.run_sites WHERE run_id = %s ORDER BY position", done.json()["run_id"])
        self.assertEqual([(p["again"], p["pinned"]) for p in pins], [(True, True), (False, True), (False, False)])

    def lost_answer(self):
        self.finish_search("a", "b")
        self.write("INSERT INTO app.paid_calls (owner_id, run_id, job_id, attempt_id, site_id, state) SELECT j.owner_id, j.run_id, j.id, a.id, s.id, 'unknown' "
                   "FROM app.jobs j JOIN app.attempts a ON a.job_id = j.id AND a.phase = 'crawl' JOIN app.sites s ON s.url = 'https://a.example' LIMIT 1")
        self.write("UPDATE app.sites SET analyze_status = 'failed', analyze_error = app.unknown_reason(), author_emails = NULL, rep_emails = NULL, check_emails = NULL WHERE url = 'https://a.example'")
        self.write("UPDATE app.run_sites SET result_id = NULL WHERE site_id = (SELECT id FROM app.sites WHERE url = 'https://a.example')")
        self.write("DELETE FROM app.site_results WHERE site_id = (SELECT id FROM app.sites WHERE url = 'https://a.example')")
        return self.upload(csv("a", "b")).json()

    def test_a_site_that_may_be_paid_for_needs_a_decision(self):
        for ask, charged in ((False, 1), (True, 2)):
            if ask:
                self.setUp()
            with self.subTest(ask_again=ask):
                review = self.lost_answer()
                self.assertEqual(review["charge_unknown"], ["https://a.example"])
                refused = self.begin(review)
                self.assertEqual(refused.status_code, 422)
                self.assertEqual(self.charged["https://a.example"], 1)
                started = self.begin(review, ask_again=ask).json()
                self.settle()
                self.assertEqual(self.state(self.ann, started["job"])["state"], "done")
                self.assertEqual(self.charged["https://a.example"], charged)
                site = self.page.get(f"/api/runs/{started['run_id']}/results").json()["websites"][0]
                self.assertEqual(bool(site["addresses"]), ask)
                if not ask:
                    self.assertIn("may have been charged", site["note"])

    def test_no_key_no_search(self):
        review = self.upload(csv("a")).json()
        with self.store.as_user(self.ann) as conn:
            conn.execute("DELETE FROM app.key_refs")
        now = self.again(review)
        self.assertEqual(now["key"], {"configured": False, "state": None})
        reply = self.begin(now)
        self.assertEqual(reply.status_code, 409)
        self.assertIn("key", reply.json()["detail"])
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.runs"), [])

    def test_ten_searches_an_hour(self):
        for n in range(10):
            self.assertEqual(self.begin(self.upload(csv(f"s{n}")).json()).status_code, 201)
        self.assertEqual(self.begin(self.upload(csv("more")).json()).status_code, 409)


class TestSearches(ScreensBase):
    def test_the_list_a_name_and_the_results(self):
        started = self.finish_search("a", "b")
        run = self.page.get("/api/runs").json()["runs"][0]
        self.assertEqual((run["id"], run["state"], run["websites"], run["file_name"], run["job"]["state"]), (started["run_id"], "finished", 2, "authors.csv", "done"))
        renamed = self.page.patch(f"/api/runs/{run['id']}", json={"name": "  Spring <b>list</b>\n "})
        self.assertEqual(renamed.json()["name"], "Spring <b>list</b>")
        self.assertEqual(self.page.patch(f"/api/runs/{run['id']}", json={"name": "x" * 121}).status_code, 422)
        found = self.page.get(f"/api/runs/{run['id']}/results").json()
        self.assertEqual((found["unchecked_domains"], [w["status"] for w in found["websites"]]), (0, ["ok", "ok"]))
        self.assertEqual(found["websites"][0]["addresses"], [{"address": "me@a.example", "type": "author", "state": "eligible", "page": None}])
        self.assertEqual(found["counts"]["recipients"]["eligible"], 2)

    def test_a_slow_mail_server_is_not_a_yes(self):
        started = self.finish_search("a", "b")
        path, release = f"/api/runs/{started['run_id']}/results", threading.Event()
        self.addCleanup(release.set)

        def slow(domains):
            if "a.example" in domains:
                release.wait(20)
            return {d: "takes no mail" for d in domains if d == "b.example"}
        with patch.object(mail, "check_domains", slow), patch.object(results, "LOOKUP_SECONDS", 0.5):
            first = self.page.get(path).json()
            self.assertEqual(first["unchecked_domains"], 1)
            self.assertEqual([w["addresses"][0]["state"] for w in first["websites"]], ["unverified", "dead"])
            release.set()
            second = self.page.get(path).json()
        self.assertEqual((second["unchecked_domains"], second["websites"][0]["addresses"][0]["state"]), (0, "eligible"))

    def test_active_is_only_what_is_going_on(self):
        started = self.finish_search("a")
        self.assertEqual([j["id"] for j in self.page.get("/api/jobs?active=1").json()["jobs"]], [started["job"]["id"]])      # just ended
        with self.store.as_user(self.ann) as conn:
            conn.execute("UPDATE app.jobs SET ended_at = now() - interval '11 minutes'")
        self.assertEqual(self.page.get("/api/jobs?active=1").json(), {"jobs": []})
        self.assertEqual(len(self.page.get("/api/jobs").json()["jobs"]), 1)

    def test_nobody_elses(self):
        review = self.upload(csv("mine")).json()
        started = self.finish_search("a")
        run = started["run_id"]
        for method, path, body in (("GET", f"/api/reviews/{review['id']}", None), ("DELETE", f"/api/reviews/{review['id']}", None), ("GET", f"/api/runs/{run}", None),
                                   ("POST", f"/api/reviews/{review['id']}/start", {"seen": review["stamp"]}), ("PATCH", f"/api/runs/{run}", {"name": "x"}),
                                   ("GET", f"/api/runs/{run}/results", None), ("GET", "/api/runs/7", None)):
            with self.subTest(f"{method} {path[:14]}"):
                reply = self.other.request(method, path, json=body, headers={"Idempotency-Key": "theirs-0001"})
                self.assertEqual((reply.status_code, reply.json()), (404, {"detail": "not found"}))
        self.assertEqual((self.other.get("/api/runs").json(), self.other.get("/api/reviews").json(), self.other.get("/api/jobs?active=1").json()), ({"runs": []}, {"reviews": []}, {"jobs": []}))
        self.assertEqual(self.again(review)["total"], 1)
