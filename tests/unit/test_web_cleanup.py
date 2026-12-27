"""The daily clean-up (web/cleanup.py) against a real Postgres: what goes, what stays, on both
sides of every limit. Skipped without TEST_DATABASE_URL."""

import logging
import uuid
from unittest.mock import patch

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from author_crawler import runstate  # noqa: E402
from author_crawler.web import api, auth, cleanup, exports, people, workspace  # noqa: E402
from tests.unit.test_web_jobs import JobsBase  # noqa: E402

NOTHING = {"sessions": 0, "export_texts": 0, "export_previews": 0, "reviews": 0, "discoveries": 0, "page_texts": 0}


class CleanupBase(JobsBase):
    def write(self, user, sql, *params):
        with self.store.as_user(user) as conn:
            return conn.execute(sql, params).rowcount

    def searched(self, user, *names):
        """A finished search. Returns its run."""
        run = self.run_of(user, *names)
        self.jobs.start(user, run, uuid.uuid4().hex)
        self.settle()
        return run

    def age(self, user, name, days, *, minutes=0):
        self.assertEqual(self.write(user, "UPDATE app.sites SET crawled_at = now() - make_interval(days => %s, mins => %s) "
                                    "WHERE url = %s", days, minutes, f"https://{name}.example"), 1)

    def site(self, user, name):
        return self.rows(user, "SELECT * FROM app.sites WHERE url = %s", f"https://{name}.example")[0]

    def run_cleanup(self):
        return cleanup.run(self.jobs)


class TestPageText(CleanupBase):
    def test_the_limit_and_what_stays(self):
        run = self.searched(self.ann, "old", "young")
        self.age(self.ann, "old", 90)
        self.age(self.ann, "young", 90, minutes=-5)
        before = self.site(self.ann, "old")
        results = self.rows(self.ann, "SELECT * FROM app.site_results ORDER BY id")
        self.assertEqual(self.run_cleanup(), {**NOTHING, "page_texts": 1})
        after = self.site(self.ann, "old")
        self.assertIsNotNone(before["markdown"])
        self.assertEqual(after, {**before, "markdown": None, "rescanned": True})
        self.assertIsNotNone(self.site(self.ann, "young")["markdown"])
        self.assertEqual(self.rows(self.ann, "SELECT * FROM app.site_results ORDER BY id"), results)
        self.assertEqual(self.run_cleanup(), NOTHING)
        with self.store.as_user(self.ann) as conn, workspace.open_run(conn, run, markdown=False):
            self.assertEqual({r["author_emails"] for r in runstate.run_rows(1)}, {"me@old.example", "me@young.example"})

    def test_everybodys_a_deactivated_persons_too(self):
        for user in (self.ann, self.ben):
            self.searched(user, "same")
            self.age(user, "same", 100)
        with self.owner() as conn:
            people.set_active(conn, self.ben, False)
        self.assertEqual(self.run_cleanup()["page_texts"], 2)

    def test_not_while_an_unfinished_search_has_the_site(self):
        self.searched(self.ann, "x", "y")
        for name in ("x", "y"):
            self.age(self.ann, name, 200)
        self.start(self.ben, "b1"), self.start(self.cat, "c1")      # both places taken
        waiting = self.start(self.ann, "x")
        self.assertEqual(waiting["state"], "queued")
        self.assertEqual(self.run_cleanup()["page_texts"], 1)
        self.assertIsNotNone(self.site(self.ann, "x")["markdown"])
        self.assertIsNone(self.site(self.ann, "y")["markdown"])
        self.jobs.stop(self.ann, uuid.UUID(waiting["id"]))
        self.assertEqual(self.run_cleanup()["page_texts"], 1)

    def test_not_under_a_container_that_is_reading_it(self):
        self.start(self.ann, "x")
        self.work(self.containers.launched[0])      # crawled, not analysed yet
        self.age(self.ann, "x", 200)
        self.assertEqual(self.run_cleanup()["page_texts"], 0)

    def test_reuse_needs_no_text(self):
        self.searched(self.ann, "x")
        self.age(self.ann, "x", 100)
        self.run_cleanup()
        self.crawled.clear(), self.charged.clear()
        run = self.searched(self.ann, "x")      # a new row for the same site; its result is 100 days old
        self.assertEqual(self.rows(self.ann, "SELECT state FROM app.runs WHERE id = %s", run)[0]["state"], "finished")
        self.assertFalse(self.charged)


class TestReadAgain(CleanupBase):
    """A site that still waited for its analysis is read again, whatever brings it back."""

    def failed_analysis(self, name="x"):
        run = self.searched(self.ann, name)
        self.write(self.ann, "UPDATE app.run_sites SET result_id = NULL")
        self.write(self.ann, "DELETE FROM app.site_results")
        self.write(self.ann, "UPDATE app.sites SET analyze_status = 'failed', analyze_error = 'refused', author_emails = NULL")
        self.age(self.ann, name, 91)
        self.crawled.clear(), self.charged.clear()
        self.containers.launched.clear()
        return run

    def check_read_again(self):
        self.assertEqual([kind for kind, *_ in self.containers.launched], ["crawl"])
        self.settle()
        self.assertEqual((dict(self.crawled), dict(self.charged)), ({"https://x.example": 1}, {"https://x.example": 1}))
        self.assertEqual(self.site(self.ann, "x")["author_emails"], "me@x.example")
        self.clean()

    def test_the_failure_and_its_reason_stay_until_then(self):
        self.failed_analysis()
        self.assertEqual(self.run_cleanup()["page_texts"], 1)
        site = self.site(self.ann, "x")
        self.assertEqual((site["crawl_status"], site["analyze_status"], site["analyze_error"], site["rescanned"]),
                         ("crawled", "failed", "refused", False))

    def test_retry(self):
        run = self.failed_analysis()
        self.run_cleanup()
        self.jobs.retry(self.ann, run, None, "again-0001")
        self.check_read_again()

    def test_retry_with_the_text_still_there_reads_nothing(self):
        run = self.failed_analysis()
        self.jobs.retry(self.ann, run, None, "again-0001")
        self.assertEqual([kind for kind, *_ in self.containers.launched], ["analyze"])

    def test_resume(self):
        run = self.run_of(self.ann, "x")
        job = self.jobs.start(self.ann, run, uuid.uuid4().hex)
        first = self.containers.launched[0]
        claim = self.work(first)
        self.jobs.stop(self.ann, uuid.UUID(job["id"]))
        self.jobs.finish(first[1], first[2], claim["generation"], "stopped")
        self.assertEqual(self.state(self.ann, job)["state"], "stopped")
        self.age(self.ann, "x", 91)
        self.assertEqual(self.run_cleanup()["page_texts"], 1)
        self.crawled.clear()
        self.containers.launched.clear()
        self.jobs.resume(self.ann, run)
        self.check_read_again()

    def test_asking_claude_again(self):
        run = self.failed_analysis()
        self.write(self.ann, "INSERT INTO app.paid_calls (owner_id, run_id, job_id, attempt_id, site_id, state) "
                   "SELECT s.owner_id, %s, a.job_id, a.id, s.id, 'unknown' FROM app.sites s, app.attempts a WHERE a.phase = 'analyze'", run)
        self.run_cleanup()
        self.jobs.retry_unknown(self.ann, run, "agree-0001")
        self.check_read_again()


class TestTheRest(CleanupBase):
    def fill(self, user):
        """For every rule one row just past its limit and one just before."""
        run = self.searched(user, "x")
        for late in (True, False):
            shift = "+ interval '1 minute'" if late else "- interval '1 minute'"
            self.write(user, "INSERT INTO app.export_previews (owner_id, run_id, wanted, addresses, summary, created_at) "
                       f"VALUES (app.current_user_id(), %s, '{{}}', '{{}}', '{{}}', now() - (interval '1 day' {shift}))", run)
            self.write(user, "INSERT INTO app.exports (owner_id, run_id, preview_id, file_name, written, text, expires_at) "
                       f"VALUES (app.current_user_id(), %s, gen_random_uuid(), 'f.csv', 1, 'text', now() {'-' if late else '+'} interval '1 minute')", run)
            self.write(user, "INSERT INTO app.reviews (owner_id, file_name, plan, total, created_at) "
                       f"VALUES (app.current_user_id(), 'f.csv', %s, 1, now() - (interval '30 days' {shift}))", Jsonb({}))
            self.write(user, "INSERT INTO app.discoveries (owner_id, url, name, award_id, state, updated_at) "
                       f"VALUES (app.current_user_id(), 'https://a.example', 'A', 'a', 'failed', now() - (interval '14 days' {shift}))")
        self.write(user, "INSERT INTO app.reviews (owner_id, file_name, total, created_at, started_at, run_id) "
                   "VALUES (app.current_user_id(), 'f.csv', 1, now() - interval '1 year', now(), %s)", run)      # started: kept

    def test_each_limit_for_everybody(self):
        for user in (self.ann, self.ben):
            self.fill(user)
        self.assertEqual(self.run_cleanup(), {**NOTHING, "export_texts": 2, "export_previews": 2, "reviews": 2, "discoveries": 2})
        for user in (self.ann, self.ben):
            left = [self.rows(user, f"SELECT count(*) AS n FROM app.{t}")[0]["n"] for t in ("export_previews", "exports", "reviews", "discoveries")]
            self.assertEqual(left, [1, 2, 2, 1])      # an export's record stays, only its text goes
            self.assertEqual(self.rows(user, "SELECT count(text) AS n FROM app.exports")[0]["n"], 1)
        self.assertEqual(self.run_cleanup(), NOTHING)

    def test_only_sessions_that_no_longer_work(self):
        tokens = {}
        with self.owner() as conn:
            for name, expires, seen in (("good", "1 day", "6 days 23 hours"), ("over", "-1 minute", "0"), ("unused", "5 days", "7 days 1 minute")):
                tokens[name] = auth.token_hash(auth.new_token())
                conn.execute("INSERT INTO app.sessions (token_hash, owner_id, expires_at, last_seen_at) "
                             f"VALUES (%s, %s, now() + interval '{expires}', now() - interval '{seen}')", (tokens[name], self.ann))
        works = {name for name, token in tokens.items() if self.store.session_user(token)}
        self.assertEqual(works, {"good"})
        self.assertEqual(self.run_cleanup()["sessions"], 2)
        with self.owner() as conn:
            self.assertEqual(conn.execute("SELECT token_hash FROM app.sessions").fetchall(), [(tokens["good"],)])

    def test_one_persons_trouble_is_not_the_others(self):
        for user in (self.ann, self.ben, self.cat):
            self.fill(user)
        real = exports._drop_old_previews

        def breaks_for_ben(conn):
            if conn.execute("SELECT app.current_user_id() AS id").fetchone()["id"] == self.ben:
                conn.execute("SELECT 'me@secret.example'::integer")
            return real(conn)
        with patch.dict(cleanup._STEPS, export_previews=breaks_for_ben), self.assertLogs(cleanup.logger, "INFO") as logs:
            with self.assertRaises(RuntimeError):
                self.run_cleanup()
        self.assertEqual([len(self.rows(u, "SELECT 1 FROM app.reviews")) for u in (self.ann, self.ben, self.cat)], [2, 3, 2])
        self.assertNotIn("secret", "\n".join(logs.output))
        self.assertIn("failed=1", logs.output[-1])
        self.assertEqual(self.run_cleanup()["reviews"], 1)

    def test_the_log_holds_numbers_only(self):
        self.fill(self.ann)
        self.age(self.ann, "x", 100)
        with self.assertLogs(cleanup.logger, "INFO") as logs:
            self.run_cleanup()
        self.assertEqual(len(logs.output), 1)
        for private in ("example", "f.csv", str(self.ann)):
            self.assertNotIn(private, logs.output[0])
        self.assertTrue(cleanup.logger.isEnabledFor(logging.INFO))      # the service's root logger is at WARNING


class TestTheRoute(CleanupBase):
    def client(self, **more):
        app = api.create_app(store=self.store, google=None, keys=None, cookie_secret="c" * 40, base_url="https://crawler.example",
                             jobs=self.jobs, watchdog_caller=lambda header: header == "Bearer watchdog", **more)
        return TestClient(app, base_url="https://crawler.example", raise_server_exceptions=False)

    def test_who_may_call_it(self):
        client = self.client(cleanup_caller=lambda header: header == "Bearer cleaner")
        for headers in ({}, {"Authorization": "Bearer watchdog"}, {"Authorization": "Bearer wrong", "X-Requested-With": "author-crawler"}):
            self.assertEqual(client.post("/internal/cleanup", headers=headers).status_code, 401)
        self.assertEqual(client.post("/internal/watchdog", headers={"Authorization": "Bearer cleaner"}).status_code, 401)
        self.assertEqual(client.get("/internal/cleanup", headers={"Authorization": "Bearer cleaner"}).status_code, 405)
        reply = client.post("/internal/cleanup", headers={"Authorization": "Bearer cleaner"})
        self.assertEqual((reply.status_code, reply.json()), (200, {"ok": True, **NOTHING}))

    def test_a_failure_is_an_error_so_it_is_called_again(self):
        client = self.client(cleanup_caller=lambda header: True)
        with patch.dict(cleanup._STEPS, reviews=lambda conn: 1 / 0):
            self.assertEqual(client.post("/internal/cleanup").status_code, 500)

    def test_not_there_unless_set_up(self):
        self.assertIn(self.client().post("/internal/cleanup").status_code, (403, 404))


class TestTheFunctions(CleanupBase):
    def test_ids_and_nothing_else(self):
        with self.store.as_service() as conn:
            rows = conn.execute("SELECT * FROM app.people_ids() AS id").fetchall()
            self.assertEqual({r["id"] for r in rows}, {self.ann, self.ben, self.cat})
            self.assertEqual({len(r) for r in rows}, {1})
        with self.owner() as conn:
            for name in ("app.people_ids()", "app.drop_old_sessions()"):
                self.assertFalse(conn.execute("SELECT has_function_privilege('public', %s, 'execute')", (name,)).fetchone()[0])
