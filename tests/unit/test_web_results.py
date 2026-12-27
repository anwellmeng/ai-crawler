"""Results on the web, 4.2: recipients from the same evaluation as the websites, exclusions, retry and
refresh of a finished search, sites that refused our server, notes in plain words. Real routes and a real
Postgres; containers are played by hand and no DNS is asked. Skipped without TEST_DATABASE_URL."""

import csv as csvlib
import io
import json
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")

from author_crawler.web import reviews  # noqa: E402
from tests.unit.test_web_blocks import BlocksBase  # noqa: E402
from tests.unit.test_web_screens import csv  # noqa: E402


class ResultsBase(BlocksBase):
    def results_of(self, run, page=None):
        reply = (page or self.page).get(f"/api/runs/{run}/results")
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def site(self, found, url):
        return next(w for w in found["websites"] if w["url"] == url)

    def exclude(self, run, *addresses, excluded=True, page=None):
        return (page or self.page).post(f"/api/runs/{run}/exclusions", json={"addresses": list(addresses), "excluded": excluded})

    def press(self, run, action, urls=None, key=None, page=None):
        return (page or self.page).post(f"/api/runs/{run}/{action}", json={"urls": urls},
                                        headers={"Idempotency-Key": key or uuid.uuid4().hex})

    def look(self, run, action, urls=None, page=None):
        return (page or self.page).post(f"/api/runs/{run}/pass-preview", json={"action": action, "urls": urls})

    def crawl_failed(self, name, note=None):
        """The site's crawl failed and it shows no result in any search."""
        url = f"https://{name}.example"
        self.write("UPDATE app.run_sites SET result_id = NULL WHERE site_id = (SELECT id FROM app.sites WHERE url = %s)", url)
        self.write("DELETE FROM app.site_results WHERE site_id = (SELECT id FROM app.sites WHERE url = %s)", url)
        self.write("UPDATE app.sites SET crawl_status = 'failed', crawl_error = %s, analyze_status = 'pending', author_emails = NULL, "
                   "rep_emails = NULL, check_emails = NULL WHERE url = %s", note or f"blocked: {url}", url)
        return url

    def lost(self, name):
        """The site's last paid call ended unknown, as test_web_screens.lost_answer makes it."""
        url = f"https://{name}.example"
        self.write("INSERT INTO app.paid_calls (owner_id, run_id, job_id, attempt_id, site_id, state) SELECT j.owner_id, j.run_id, j.id, a.id, s.id, 'unknown' "
                   "FROM app.jobs j JOIN app.attempts a ON a.job_id = j.id AND a.phase = 'crawl' JOIN app.sites s ON s.url = %s LIMIT 1", url)
        self.write("UPDATE app.sites SET analyze_status = 'failed', analyze_error = app.unknown_reason(), author_emails = NULL, rep_emails = NULL, "
                   "check_emails = NULL WHERE url = %s", url)
        self.write("UPDATE app.run_sites SET result_id = NULL WHERE site_id = (SELECT id FROM app.sites WHERE url = %s)", url)
        self.write("DELETE FROM app.site_results WHERE site_id = (SELECT id FROM app.sites WHERE url = %s)", url)
        return url


class TestRecipients(ResultsBase):
    def test_from_the_same_evaluation(self):
        run = self.finish_search("a", "b")["run_id"]
        found = self.results_of(run)
        self.assertEqual([r["address"] for r in found["recipients"]], ["me@a.example", "me@b.example"])
        first = found["recipients"][0]
        self.assertEqual(first, {"address": "me@a.example", "type": "author", "publisher_possible": False, "sites": ["https://a.example"],
                                 "excluded": False, "selected_by_default": True, "free_mail": False, "previously_exported": None})
        self.assertNotIn('"id"', json.dumps(found["recipients"]))
        self.added("me@a.example")
        self.assertEqual([r["address"] for r in self.results_of(run)["recipients"]], ["me@b.example"])

    def test_excluding_and_including(self):
        run = self.finish_search("a", "b")["run_id"]
        done = self.exclude(run, "ME@a.example", "stranger@nowhere.example")
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(done.json()["changed"], 1)
        self.assertEqual(self.exclude(run, "me@a.example").json()["changed"], 0)     # again: nothing
        first = self.results_of(run)["recipients"][0]
        self.assertEqual((first["excluded"], first["selected_by_default"]), (True, False))
        self.assertEqual(self.results_of(run)["counts"]["recipients"]["excluded"], 1)
        self.assertEqual(self.exclude(run, "me@a.example", excluded=False).json()["changed"], 1)
        first = self.results_of(run)["recipients"][0]
        self.assertEqual((first["excluded"], first["selected_by_default"]), (False, True))
        self.assertEqual(self.rows(self.ann, "SELECT count(*) AS n FROM app.run_exclusions")[0]["n"], 0)

    def test_an_exclusion_outlasts_a_block_and_its_removal(self):
        """Unblocking doesn't re-tick an address that was excluded."""
        run = self.finish_search("a")["run_id"]
        self.exclude(run, "me@a.example")
        self.added("me@a.example")
        self.assertEqual(self.results_of(run)["recipients"], [])
        self.remove("me@a.example")
        self.assertEqual(self.results_of(run)["recipients"][0]["selected_by_default"], False)

    def test_what_cannot_be_asked(self):
        run = self.finish_search("a")["run_id"]
        for body in ({"addresses": [], "excluded": True}, {"addresses": ["x@a.example"] * 5_001, "excluded": True},
                     {"addresses": ["me@a.example"]}, {"addresses": ["me@a.example"], "excluded": "yes"}):
            with self.subTest(body=str(body)[:40]):
                self.assertEqual(self.page.post(f"/api/runs/{run}/exclusions", json=body).status_code, 422)
        self.assertEqual(self.exclude(run, "me@a.example", page=self.other).status_code, 404)
        self.assertEqual(self.rows(self.ann, "SELECT count(*) AS n FROM app.run_exclusions")[0]["n"], 0)


class TestNotes(ResultsBase):
    def test_plain_words(self):
        run = self.finish_search("a", "b")["run_id"]
        self.crawl_failed("a", "blocked: https://a.example; out of time: https://a.example/contact")
        self.write("UPDATE app.site_results SET check_emails = 'maybe@b.example', author_emails = '' WHERE site_id = (SELECT id FROM app.sites WHERE url = 'https://b.example')")
        found = self.results_of(run)
        a, b = self.site(found, "https://a.example"), self.site(found, "https://b.example")
        self.assertEqual(a["note"], "https://a.example refused our server. Ran out of time before https://a.example/contact.")
        self.assertIn("Addresses to check by hand aren't for bulk sending.", b["note"])
        for note in (a["note"], b["note"]):
            self.assertNotIn("check_emails", note)
            self.assertNotIn("blocked:", note)

    def test_a_website_that_failed_is_not_one_that_waits(self):
        run = self.finish_search("a", "b", "c")["run_id"]
        self.crawl_failed("a", "blank: https://a.example")
        self.write("UPDATE app.sites SET crawl_status = 'pending' WHERE url = 'https://c.example'")
        self.write("UPDATE app.run_sites SET result_id = NULL WHERE site_id = (SELECT id FROM app.sites WHERE url = 'https://c.example')")
        self.write("DELETE FROM app.site_results WHERE site_id = (SELECT id FROM app.sites WHERE url = 'https://c.example')")
        found = self.results_of(run)
        self.assertEqual([(w["url"], w["failed"], w["checked_on"] is None) for w in found["websites"]],
                         [("https://a.example", True, True), ("https://b.example", False, False), ("https://c.example", False, True)])
        self.assertEqual(self.site(found, "https://a.example")["note"], "The page at https://a.example was empty.")

    def test_a_block_is_said_without_who(self):
        run = self.finish_search("a")["run_id"]
        self.added("me@a.example", self.other)
        note = self.results_of(run)["websites"][0]["note"]
        self.assertIn("left out: on the do-not-email list", note)
        self.assertNotIn("Ben", note)


class TestRefused(ResultsBase):
    def test_only_a_refused_homepage_counts(self):
        run = self.finish_search("a", "b", "c")["run_id"]
        self.crawl_failed("a")
        self.write("UPDATE app.site_results SET crawl_note = 'blocked: https://b.example/contact' WHERE site_id = (SELECT id FROM app.sites WHERE url = 'https://b.example')")
        self.write("UPDATE app.sites SET crawl_error = 'blocked: https://b.example/contact' WHERE url = 'https://b.example'")
        found = self.results_of(run)
        self.assertEqual([w["url"] for w in found["websites"] if w["refused"]], ["https://a.example"])

    def test_the_file_the_desktop_reads(self):
        review = self.upload(csv("a", "b", extra="https://c.example,https://awards.example/list?who=me%40a.example\n")).json()
        run = self.begin(review, refresh="none").json()["run_id"]
        self.settle()
        self.crawl_failed("a")
        self.crawl_failed("c")
        self.added("me@a.example")
        reply = self.page.get(f"/api/runs/{run}/refused.csv")
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertIn("attachment", reply.headers["content-disposition"])
        self.assertIn("refused-", reply.headers["content-disposition"])
        rows = list(csvlib.reader(io.StringIO(reply.text)))
        self.assertEqual(rows[0], list(reviews.WEBSITE_URL_HEADER))
        self.assertEqual(sorted(r[0] for r in rows[1:]), ["https://a.example", "https://c.example"])
        self.assertNotIn("me%40a.example", reply.text)
        self.assertNotIn("me@a.example", reply.text)
        self.assertEqual(self.page.get(f"/api/runs/{run}/refused.csv", headers={}).status_code, 200)
        self.assertEqual(self.other.get(f"/api/runs/{run}/refused.csv").status_code, 404)


class TestRetry(ResultsBase):
    def test_a_failed_site_is_tried_again(self):
        run = self.finish_search("a", "b")["run_id"]
        self.crawl_failed("a")
        found = self.results_of(run)
        self.assertEqual((self.site(found, "https://a.example")["retryable"], self.site(found, "https://b.example")["retryable"]), (True, False))
        self.assertEqual(found["actions"]["retry"], 1)
        shown = self.look(run, "retry")
        self.assertEqual(shown.status_code, 200, shown.text)
        self.assertEqual(shown.json()["websites"], 1)
        self.assertIn("per_site", shown.json()["estimate"])
        self.assertEqual(self.results_of(run)["actions"]["retry"], 1)          # looking wrote nothing
        before = self.crawled["https://a.example"]
        key = uuid.uuid4().hex
        job = self.press(run, "retry", key=key)
        self.assertEqual(job.status_code, 201, job.text)
        self.assertEqual(self.press(run, "retry", key=key).json()["id"], job.json()["id"])     # the same press
        self.assertEqual(self.press(run, "retry").status_code, 409)                             # it is going
        self.assertEqual(self.press(run, "refresh").status_code, 409)
        self.settle()
        self.assertEqual(self.crawled["https://a.example"], before + 1)
        self.assertEqual(self.crawled["https://b.example"], 1)
        found = self.results_of(run)
        self.assertEqual([a["address"] for a in self.site(found, "https://a.example")["addresses"]], ["me@a.example"])
        self.assertEqual(found["actions"]["retry"], 0)
        nothing = self.press(run, "retry")
        self.assertEqual(nothing.status_code, 409)
        self.assertIn("nothing in this search to retry", nothing.json()["detail"])

    def test_a_site_that_may_be_paid_for_keeps_its_own_question(self):
        run = self.finish_search("a", "b")["run_id"]
        self.lost("a")
        found = self.results_of(run)
        self.assertEqual((self.site(found, "https://a.example")["retryable"], found["actions"]["retry"]), (False, 0))
        self.assertEqual(self.look(run, "retry").json()["websites"], 0)
        self.assertEqual(self.press(run, "retry").status_code, 409)
        self.assertEqual(self.press(run, "retry", urls=["https://a.example"]).status_code, 409)
        charged = self.charged["https://a.example"]
        self.press(run, "refresh", urls=["https://a.example", "https://b.example"])
        self.settle()
        self.assertEqual(self.charged["https://a.example"], charged)          # never charged again this way
        self.assertEqual(self.charged["https://b.example"], 2)

    def test_refresh_some_or_all(self):
        run = self.finish_search("a", "b", "c")["run_id"]
        self.assertEqual(self.results_of(run)["actions"]["refresh"], 3)
        self.assertEqual(self.look(run, "refresh", ["https://b.example"]).json()["websites"], 1)
        self.assertEqual(self.press(run, "refresh", ["https://b.example"]).status_code, 201)
        self.settle()
        self.assertEqual((self.crawled["https://a.example"], self.crawled["https://b.example"]), (1, 2))
        self.assertEqual(self.look(run, "refresh").json()["websites"], 3)
        self.press(run, "refresh")
        self.settle()
        self.assertEqual([self.crawled[f"https://{n}.example"] for n in "abc"], [2, 3, 2])

    def test_what_is_refused(self):
        run = self.finish_search("a")["run_id"]
        self.assertEqual(self.page.post(f"/api/runs/{run}/retry", json={"urls": None}).status_code, 422)     # no key
        for body in ({"urls": ["x"] * 5_001}, {"urls": "all"}, {}):
            with self.subTest(body=str(body)[:30]):
                self.assertEqual(self.page.post(f"/api/runs/{run}/refresh", json=body, headers={"Idempotency-Key": uuid.uuid4().hex}).status_code, 422)
        self.assertEqual(self.look(run, "other").status_code, 422)
        for page, status in ((self.other, 404),):
            self.assertEqual(self.press(run, "refresh", page=page).status_code, status)
            self.assertEqual(self.look(run, "refresh", page=page).status_code, status)
        with self.store.as_user(self.ann) as conn:
            conn.execute("UPDATE app.key_refs SET state = 'rejected'")
        refused = self.press(run, "refresh")
        self.assertEqual(refused.status_code, 409)
        self.assertIn("key", refused.json()["detail"])

    def test_starts_count_with_new_searches(self):
        run = self.finish_search("a")["run_id"]        # one start
        for n in range(reviews.STARTS_PER_HOUR - 2):
            self.assertEqual(self.begin(self.upload(csv(f"s{n}")).json(), refresh="none").status_code, 201)
            self.settle()
        self.assertEqual(self.press(run, "refresh").status_code, 201)       # the tenth
        self.settle()
        over = self.press(run, "refresh")
        self.assertEqual(over.status_code, 409)
        self.assertIn("At most", over.json()["detail"])
        self.assertEqual(self.begin(self.upload(csv("late")).json(), refresh="none").status_code, 409)


class TestPassPreview(ResultsBase):
    def test_a_newer_result_already_stored_is_taken_free(self):
        """Retry moves a pin with no address and a sub-page problem to a newer result that has one:
        nothing is visited, the preview says so apart, and the press still starts a job that shows it."""
        first = self.finish_search("a")["run_id"]
        self.write("UPDATE app.site_results SET crawled_at = now() - interval '400 days'")
        later = self.begin(self.upload(csv("a")).json(), refresh="all").json()["run_id"]      # makes a newer result
        self.settle()
        self.assertNotEqual(first, later)
        self.write("UPDATE app.site_results SET author_emails = '', crawl_note = 'out of time: https://a.example/contact' "
                   "WHERE id = (SELECT min(id) FROM app.site_results)")
        self.assertEqual(self.results_of(first)["recipients"], [])
        self.assertEqual(self.results_of(first)["actions"]["retry"], 1)
        shown = self.look(first, "retry").json()
        self.assertEqual((shown["websites"], shown["updated"]), (0, 1))
        crawled = self.crawled["https://a.example"]
        self.assertEqual(self.press(first, "retry").status_code, 201)
        self.settle()
        self.assertEqual(self.crawled["https://a.example"], crawled)                           # nothing visited
        self.assertEqual([r["address"] for r in self.results_of(first)["recipients"]], ["me@a.example"])

    def test_nothing_is_offered_while_the_search_goes(self):
        run = self.begin(self.upload(csv("a", "b")).json(), refresh="none").json()["run_id"]    # not settled
        found = self.results_of(run)
        self.assertEqual(found["actions"], {"retry": 0, "refresh": 0})
        going = self.look(run, "refresh")
        self.assertEqual(going.status_code, 409)
        self.assertIn("already going", going.json()["detail"])
        self.settle()
        self.assertEqual(self.results_of(run)["actions"]["refresh"], 2)

    def test_a_preview_writes_nothing(self):
        run = self.finish_search("a", "b")["run_id"]
        self.crawl_failed("a")
        tables = ("app.sites", "app.run_sites", "app.jobs", "app.site_results")
        before = {t: self.rows(self.ann, f"SELECT * FROM {t} ORDER BY 1") for t in tables}
        for action in ("retry", "refresh"):
            self.assertEqual(self.look(run, action).status_code, 200)
        self.assertEqual({t: self.rows(self.ann, f"SELECT * FROM {t} ORDER BY 1") for t in tables}, before)

    def test_signed_out_is_refused_before_the_body_is_read(self):
        run = self.finish_search("a")["run_id"]
        self.page.cookies.clear()
        big = json.dumps({"addresses": ["x@a.example"] * 400_000, "excluded": True})     # past every limit
        for path in ("exclusions", "retry", "refresh", "pass-preview"):
            with self.subTest(path=path):
                self.assertEqual(self.page.post(f"/api/runs/{run}/{path}", content=big,
                                                headers={"Content-Type": "application/json"}).status_code, 401)
