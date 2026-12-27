"""Jobs against a real Postgres: two places, claims, leases, stopping and recovery. Containers are
threads or are played by hand; the browser and Claude are fakes. Skipped without TEST_DATABASE_URL."""

import asyncio
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from author_crawler import analyze, crawl, db  # noqa: E402
from author_crawler.utils import page_key  # noqa: E402
from author_crawler.web import api, auth, jobs, launch, people, phases, workspace  # noqa: E402
from tests.fakes import fake_anthropic  # noqa: E402
from tests.unit.test_web_workspace import Hosted  # noqa: E402


class Containers:
    """Records launches. `run` plays one container; `auto` starts each in a thread."""

    def __init__(self):
        self.launched, self.cancelled, self.threads, self.auto, self.fail = [], [], [], None, False

    def launch(self, kind, attempt_id, token, key_slot):
        if self.fail:
            raise launch.LaunchError("launch: HTTP 503")
        self.launched.append((kind, uuid.UUID(attempt_id), token, key_slot))
        if self.auto:
            thread = threading.Thread(target=self.auto, args=self.launched[-1][:3])
            self.threads.append(thread)
            thread.start()
        return f"ref-{len(self.launched)}"

    def cancel(self, reference):
        self.cancelled.append(reference)


class Alarm:
    def __init__(self):
        self.calls, self.fail = [], False

    def schedule(self, key, delay):
        if self.fail:
            raise launch.LaunchError("schedule: HTTP 503")
        self.calls.append(delay)


class JobsBase(Hosted):
    def setUp(self):
        super().setUp()
        with self.owner() as conn:
            conn.execute("DELETE FROM app.users")
        self.ann, self.ben, self.cat = (self.member(n) for n in ("ann", "ben", "cat"))
        self.user = self.ann
        self.containers, self.alarm = Containers(), Alarm()
        self.jobs = jobs.Jobs(self.store, self.containers, self.alarm)
        self.crawled, self.charged = Counter(), Counter()

    def member(self, name):
        with self.owner() as conn:
            user = people.add_person(conn, f"{name}@people.example", name)["id"]
        with self.store.as_user(user) as conn:
            conn.execute("INSERT INTO app.key_refs (owner_id, version) VALUES (%s, '1')", (user,))
        return user

    def run_of(self, user, *names, **options):
        with self.store.as_user(user) as conn:
            return workspace.create_run(conn, self.plan([f"https://{n}.example" for n in names]), **options)

    def start(self, user, *names):
        return self.jobs.start(user, self.run_of(user, *names), uuid.uuid4().hex)

    def state(self, user, job):
        return self.jobs.status(user, uuid.UUID(job["id"]))

    def rows(self, user, sql, *params):
        with self.store.as_user(user) as conn:
            return conn.execute(sql, params).fetchall()

    # ── A container, by hand ──

    def work(self, container, *, limit=None, version=""):
        """Do the attempt's phase for (at most `limit`) sites and save. Returns the claim."""
        _, attempt, token = container[:3]
        claim = self.jobs.claim(attempt, token)
        self.do(attempt, token, claim, limit, version)
        return claim

    def do(self, attempt, token, claim, limit=None, version=""):
        with self.jobs.as_attempt(attempt, token, claim["generation"]) as conn:
            ws = self.jobs.workspace_for(conn, attempt)
        with ws:
            for url in list(ws.site_ids)[:limit]:
                if claim["phase"] == "crawl":
                    self.crawled[url] += 1
                    crawl._mark_crawled(url, f"text {version}", None)
                else:
                    self.charged[url] += 1
                    name = url.split("//")[1]
                    analyze._mark_done(url, [f"me{version}@{name}"], [], [], [], "ok", "", [url])
            with self.jobs.as_attempt(attempt, token, claim["generation"]) as conn:
                self.jobs.save(conn, ws, attempt)

    def container(self, kind, attempt, token):
        """A whole container that behaves."""
        try:
            claim = self.jobs.claim(attempt, token)
            self.do(attempt, token, claim)
            self.jobs.finish(attempt, token, claim["generation"], "done")
        except jobs.Refused:
            pass

    def settle(self):
        """Run containers, one after the other, until none is left to run."""
        seen = 0
        while seen < len(self.containers.launched):
            self.container(*self.containers.launched[seen][:3])
            seen += 1

    def expire(self):
        with self.owner() as conn:
            conn.execute("ALTER TABLE app.attempts NO FORCE ROW LEVEL SECURITY")
            conn.execute("UPDATE app.attempts SET lease_until = now() - interval '5 minutes' WHERE state IN ('new', 'claimed')")
            conn.execute("ALTER TABLE app.attempts FORCE ROW LEVEL SECURITY")
            conn.execute("UPDATE app.job_queue SET due_at = now() - interval '5 minutes' WHERE due_at IS NOT NULL")

    def clean(self):
        """Nothing held by anyone."""
        with self.owner() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM app.job_queue").fetchone()[0], 0)
        for user in (self.ann, self.ben, self.cat):
            self.assertEqual(self.rows(user, "SELECT 1 FROM app.site_claims"), [])


class TestPlaces(JobsBase):
    def test_two_at_a_time_oldest_first(self):
        first, second, third, fourth = self.start(self.ann, "a"), self.start(self.ben, "b"), self.start(self.cat, "c"), self.start(self.ann, "d")
        self.assertEqual([j["state"] for j in (first, second, third, fourth)], ["running", "running", "queued", "queued"])
        self.assertEqual((third["position"], fourth["position"]), (1, 2))
        self.assertEqual(len(self.containers.launched), 2)
        self.jobs.stop(self.ben, uuid.UUID(second["id"]))
        self.assertEqual(self.state(self.cat, third)["state"], "running")
        self.assertEqual(self.state(self.ann, fourth)["position"], 1)
        self.settle()
        for user, job in ((self.ann, first), (self.cat, third), (self.ann, fourth)):
            self.assertEqual(self.state(user, job)["state"], "done")
        self.clean()

    def test_twenty_starts_at_once(self):
        runs = [(user, self.run_of(user, f"s{n}")) for n, user in enumerate((self.ann, self.ben, self.cat, self.ann, self.ben))]
        barrier, results, errors = threading.Barrier(20), [], []

        def go(n):
            user, run = runs[n % 5]
            barrier.wait()
            try:
                results.append((run, self.jobs.start(user, run, f"key-{run}")["id"]))      # a double click: the same key
            except Exception as exc:
                errors.append(repr(exc))
        threads = [threading.Thread(target=go, args=(n,)) for n in range(20)]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 5)
        self.assertEqual(len(self.containers.launched), 2)
        with self.owner() as conn:
            self.assertEqual(conn.execute("SELECT count(slot), count(*) FROM app.job_queue").fetchone(), (2, 5))
        self.settle()
        self.clean()

    def test_a_run_has_one_job_at_a_time(self):
        run = self.run_of(self.ann, "a")
        self.jobs.start(self.ann, run, "key-one-1")
        with self.assertRaises(jobs.Conflict):
            self.jobs.start(self.ann, run, "key-two-2")

    def test_another_persons_job_does_not_exist(self):
        run, job = self.run_of(self.ann, "a"), self.start(self.ann, "b")
        for call in (lambda: self.jobs.start(self.ben, run, "key-ben-1"), lambda: self.jobs.stop(self.ben, uuid.UUID(job["id"])),
                     lambda: self.jobs.status(self.ben, uuid.UUID(job["id"]))):
            with self.assertRaises(jobs.NotFound):
                call()
        self.assertEqual(self.jobs.list(self.ben), [])


class TestSharedSites(JobsBase):
    def test_two_searches_share_the_work_and_the_charge(self):
        one, two = self.start(self.ann, "x", "y", "z"), self.start(self.ann, "y", "z", "own")
        other = self.start(self.ben, "y")      # waits for a place, and shares nothing with Ann
        self.settle()
        for user, job in ((self.ann, one), (self.ann, two), (self.ben, other)):
            self.assertEqual(self.state(user, job)["state"], "done")
        expected = {f"https://{n}.example": 1 for n in ("x", "z", "own")} | {"https://y.example": 2}      # Ann's and Ben's
        self.assertEqual((dict(self.crawled), dict(self.charged)), (expected, expected))
        pins = self.rows(self.ann, "SELECT count(*) AS n, count(result_id) AS pinned FROM app.run_sites")[0]
        self.assertEqual((pins["n"], pins["pinned"]), (6, 6))
        self.clean()

    def test_waiting_gives_the_place_to_someone_else(self):
        self.start(self.ann, "x")
        waiting = self.start(self.ann, "x")
        self.assertEqual(waiting["state"], "waiting")
        self.assertEqual(self.start(self.ben, "b")["state"], "running")
        self.settle()
        self.assertEqual(self.state(self.ann, waiting)["state"], "done")
        self.assertEqual(self.charged["https://x.example"], 1)

    def test_a_stopped_search_hands_its_sites_over(self):
        first, second = self.start(self.ann, "x"), self.start(self.ann, "x")
        self.jobs.stop(self.ann, uuid.UUID(first["id"]))
        self.assertEqual(self.state(self.ann, second)["state"], "running")
        self.settle()
        self.assertEqual(self.state(self.ann, second)["state"], "done")

    def test_a_refresh_is_not_satisfied_by_an_older_crawl(self):
        self.start(self.ann, "x")
        self.settle()
        again = dict(kinds={page_key("https://x.example"): "outdated"}, refresh=["https://x.example"])
        self.jobs.start(self.ann, self.run_of(self.ann, "x", **again), "refresh-0")      # its crawl begins before the other refresh is asked for
        older = self.containers.launched[-1]
        claim = self.jobs.claim(*older[1:3])
        run = self.run_of(self.ann, "x", **again)
        self.assertEqual(self.jobs.start(self.ann, run, "refresh-1")["state"], "waiting")
        self.do(*older[1:3], claim, version="old")
        self.jobs.finish(*older[1:3], claim["generation"], "done")
        before = self.crawled["https://x.example"]
        seen = len(self.containers.launched) - 1
        while seen < len(self.containers.launched):
            self.work(self.containers.launched[seen], version="new")
            kind, attempt, token, _ = self.containers.launched[seen]
            self.jobs.finish(attempt, token, self.generation(attempt), "done")
            seen += 1
        self.assertGreater(self.crawled["https://x.example"], before)
        self.assertEqual(self.look(run)["rows"][0]["author_emails"], "menew@x.example")

    def generation(self, attempt):
        return self.rows(self.ann, "SELECT generation FROM app.attempts WHERE id = %s", attempt)[0]["generation"]


class TestRecovery(JobsBase):
    def test_a_replaced_worker_can_change_nothing(self):
        job = self.start(self.ann, "x", "y")
        _, attempt, token, _ = self.containers.launched[0]
        claim = self.jobs.claim(attempt, token)
        with self.jobs.as_attempt(attempt, token, claim["generation"]) as conn:
            ws = self.jobs.workspace_for(conn, attempt)
        self.expire()
        refused = [lambda: self.jobs.heartbeat(attempt, token, claim["generation"]), lambda: self.jobs.claim(attempt, token),
                   lambda: self.jobs.finish(attempt, token, claim["generation"], "done"), lambda: self.jobs.as_attempt(attempt, token, claim["generation"]).__enter__()]
        for call in refused:      # even before the watchdog has looked
            with self.assertRaises(jobs.Refused):
                call()
        self.jobs.sweep()
        self.assertEqual(len(self.containers.launched), 2)
        self.assertIn("ref-1", self.containers.cancelled)
        with ws:
            crawl._mark_crawled("https://x.example", "from the dead", None)
            with self.assertRaises(jobs.Refused), self.jobs.as_attempt(attempt, token, claim["generation"]) as conn:
                self.jobs.save(conn, ws, attempt)
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.sites WHERE markdown IS NOT NULL"), [])
        self.settle()
        self.assertEqual(self.state(self.ann, job)["state"], "done")

    def test_a_second_claim_locks_out_the_first(self):
        self.start(self.ann, "x")
        _, attempt, token, _ = self.containers.launched[0]
        first, second = self.jobs.claim(attempt, token), self.jobs.claim(attempt, token)
        with self.assertRaises(jobs.Refused):
            self.jobs.heartbeat(attempt, token, first["generation"])
        self.assertEqual(self.jobs.heartbeat(attempt, token, second["generation"]), {"stop": False})
        with self.assertRaises(jobs.Refused):
            self.jobs.heartbeat(attempt, "wrong", second["generation"])

    def test_a_death_halfway_keeps_what_was_saved(self):
        job = self.start(self.ann, "a", "b", "c", "d")
        self.work(self.containers.launched[0], limit=3)
        self.expire()
        self.jobs.sweep()
        self.settle()
        self.assertEqual(self.state(self.ann, job)["state"], "done")
        self.assertEqual(set(self.crawled.values()), {1})

    def test_a_lost_launch_is_tried_again(self):
        self.containers.fail = True
        job = self.start(self.ann, "x")
        self.assertEqual(job["state"], "running")
        self.containers.fail = False
        self.expire()
        self.jobs.sweep()
        self.settle()
        self.assertEqual(self.state(self.ann, job)["state"], "done")
        self.clean()

    def test_three_deaths_with_nothing_done_end_it(self):
        job = self.start(self.ann, "x")
        for _ in range(5):
            self.expire()
            self.jobs.sweep()
        self.assertEqual(len(self.containers.launched), 3)
        ended = self.state(self.ann, job)
        self.assertEqual(ended["state"], "failed")
        self.assertIn("three tries", ended["error"])
        self.clean()
        again = self.jobs.resume(self.ann, uuid.UUID(job["run_id"]))
        self.settle()
        self.assertEqual(self.state(self.ann, again)["state"], "done")

    def test_a_job_that_cannot_be_prepared_ends_and_the_alarm_goes_quiet(self):
        with patch.object(workspace, "open_run", side_effect=RuntimeError("broken")):
            job = self.start(self.ann, "x")
            for _ in range(12):
                with self.owner() as conn:      # as if the time between tries had passed
                    conn.execute("UPDATE app.job_queue SET due_at = now() - interval '1 minute' WHERE due_at IS NOT NULL")
                self.jobs.sweep()
            self.assertEqual(self.state(self.ann, job)["state"], "failed")
            self.clean()
            asked = len(self.alarm.calls)
            self.jobs.sweep()
        self.assertEqual(len(self.alarm.calls), asked)

    def test_sweeping_with_nothing_to_do_changes_nothing(self):
        self.jobs.sweep()
        self.assertEqual((self.alarm.calls, self.containers.launched), ([], []))      # an idle app stays asleep
        self.start(self.ann, "x")
        for _ in range(3):
            self.jobs.sweep()
        self.assertEqual(len(self.containers.launched), 1)

    def test_a_broken_alarm_does_not_look_like_a_failed_start(self):
        self.alarm.fail = True
        job = self.start(self.ann, "x")
        self.assertEqual(job["state"], "running")
        with self.assertRaises(launch.LaunchError):      # Cloud Tasks then calls again
            self.jobs.sweep()
        self.alarm.fail = False
        self.expire()
        self.jobs.list(self.ann)      # opening the page is enough to notice
        self.assertEqual(len(self.containers.launched), 2)

    def test_the_alarm_is_set_before_a_container_is_started(self):
        order = []
        with patch.object(self.alarm, "schedule", lambda *a: order.append("alarm")), \
                patch.object(self.containers, "launch", lambda *a: order.append("launch") or "ref"):
            self.start(self.ann, "x")
        self.assertEqual(order[0], "alarm")

    def test_the_time_limit(self):
        self.jobs.limit = 0
        job = self.start(self.ann, "x")
        if self.containers.launched:
            _, attempt, token, _ = self.containers.launched[0]
            claim = self.jobs.claim(attempt, token)
            self.assertEqual(self.jobs.heartbeat(attempt, token, claim["generation"]), {"stop": True})
            self.jobs.finish(attempt, token, claim["generation"], "stopped")
        ended = self.state(self.ann, job)
        self.assertEqual(ended["state"], "stopped")
        self.assertIn("2-hour", ended["error"])


class TestStopping(JobsBase):
    def test_a_working_job_is_asked_and_then_ends(self):
        job = self.start(self.ann, "a", "b", "c")
        container = self.containers.launched[0]
        claim = self.work(container, limit=1)
        self.assertEqual(self.jobs.stop(self.ann, uuid.UUID(job["id"]))["state"], "stopping")
        self.assertEqual(self.jobs.heartbeat(*container[1:3], claim["generation"]), {"stop": True})
        self.jobs.finish(*container[1:3], claim["generation"], "stopped")
        self.assertEqual(self.state(self.ann, job)["state"], "stopped")
        self.assertEqual(self.rows(self.ann, "SELECT state FROM app.runs")[0]["state"], "stopped")
        self.clean()
        again = self.jobs.resume(self.ann, uuid.UUID(job["run_id"]))
        self.settle()
        self.assertEqual(self.state(self.ann, again)["state"], "done")
        self.assertEqual(set(self.crawled.values()), {1})

    def test_a_silent_worker_does_not_hold_up_a_stop(self):
        job = self.start(self.ann, "a")
        self.jobs.claim(*self.containers.launched[0][1:3])
        self.jobs.stop(self.ann, uuid.UUID(job["id"]))
        self.expire()
        self.jobs.sweep()
        self.assertEqual(self.state(self.ann, job)["state"], "stopped")
        self.assertEqual(len(self.containers.launched), 1)
        self.clean()

    def test_stopping_twice_or_after_the_end(self):
        job = self.start(self.ann, "a")
        for _ in range(2):
            self.assertEqual(self.jobs.stop(self.ann, uuid.UUID(job["id"]))["state"], "stopped")
        with self.assertRaises(jobs.Refused):      # a container that was still starting
            self.jobs.claim(*self.containers.launched[0][1:3])

    def test_stopping_a_queued_search_that_cannot_be_prepared(self):
        self.start(self.ben, "b"), self.start(self.cat, "c")      # both places taken
        for broken in (RuntimeError("broken me@x.example"), psycopg.errors.InvalidTextRepresentation("bad")):
            job = self.start(self.ann, "x")
            self.assertEqual(job["state"], "queued")
            with patch.object(workspace, "open_run", side_effect=broken), self.assertLogs(jobs.logger, "ERROR") as logs:
                self.assertEqual(self.jobs.stop(self.ann, uuid.UUID(job["id"]))["state"], "stopped")
            self.assertNotIn("me@", "\n".join(logs.output))
            self.assertEqual(self.rows(self.ann, "SELECT state FROM app.runs WHERE id = %s", job["run_id"])[0]["state"], "stopped")
        with self.owner() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM app.job_queue").fetchone()[0], 2)

    def test_a_statement_that_fails_while_stopping_spoils_nothing(self):
        self.start(self.ben, "b"), self.start(self.cat, "c")
        job = self.start(self.ann, "x")

        def bad_sql(conn, *_, **__):
            conn.execute("SELECT 'x'::integer")
        with patch.object(workspace, "open_run", side_effect=bad_sql):
            self.assertEqual(self.jobs.stop(self.ann, uuid.UUID(job["id"]))["state"], "stopped")

    def test_a_stop_without_a_database_still_says_so(self):
        self.start(self.ben, "b"), self.start(self.cat, "c")
        job = self.start(self.ann, "x")
        with patch.object(workspace, "open_run", side_effect=psycopg.OperationalError("gone")):
            with self.assertRaises(psycopg.OperationalError):
                self.jobs.stop(self.ann, uuid.UUID(job["id"]))
        self.assertEqual(self.state(self.ann, job)["state"], "queued")

    def test_switching_someone_off_ends_their_work(self):
        self.start(self.ann, "a")
        self.start(self.ben, "b")
        waiting = self.start(self.cat, "c")
        claim = self.jobs.claim(*self.containers.launched[0][1:3])
        with self.owner() as conn:
            people.set_active(conn, self.ann, False)
        with self.assertRaises(jobs.Refused):
            self.jobs.heartbeat(*self.containers.launched[0][1:3], claim["generation"])
        self.jobs.list(self.cat)
        self.assertEqual(self.state(self.cat, waiting)["state"], "running")

    def test_switching_off_waits_for_a_job_that_is_being_saved(self):
        """In the other order each would hold what the other needs."""
        run, errors = self.run_of(self.ann, "x"), []

        def switch_off():
            try:
                with self.owner() as conn:
                    people.set_active(conn, self.ann, False)
            except psycopg.Error as exc:
                errors.append(repr(exc))
        thread = threading.Thread(target=switch_off)
        with self.jobs._locked(self.ann) as conn:
            thread.start()
            with self.owner() as watch:      # until it waits for a lock
                for _ in range(200):
                    if watch.execute("SELECT 1 FROM pg_locks WHERE NOT granted AND database = (SELECT oid FROM pg_database "
                                     "WHERE datname = current_database())").fetchone():
                        break
                    time.sleep(0.02)
                else:
                    self.fail("it did not wait")
            conn.execute("INSERT INTO app.jobs (owner_id, run_id, idempotency_key) VALUES (%s, %s, 'k')", (self.ann, run))
        thread.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(self.rows(self.ann, "SELECT state FROM app.jobs")[0]["state"], "stopped")


class TestRealStages(JobsBase):
    def test_overlapping_searches_with_the_real_stages(self):
        world = self.world(5, count=14)
        world.next_pass()
        visits, asked = Counter(), Counter()
        real_visit, real_ask = world.arun, world.claude

        async def visit(url, config=None):
            visits[url] += 1
            return await real_visit(url, config)

        async def ask(**request):
            asked[request["messages"][0]["content"]] += 1
            return await real_ask(**request)
        world.arun = visit
        patcher = patch.object(analyze, "AsyncAnthropic", fake_anthropic(side_effect=ask))
        patcher.start()
        self.addCleanup(patcher.stop)

        def container(kind, attempt, token):
            try:
                claim = self.jobs.claim(attempt, token)
                with self.jobs.as_attempt(attempt, token, claim["generation"]) as conn:
                    ws = self.jobs.workspace_for(conn, attempt)
                with ws:
                    asyncio.run(phases.run_phase(ws, claim["phase"]))
                    with self.jobs.as_attempt(attempt, token, claim["generation"]) as conn:
                        self.jobs.save(conn, ws, attempt)
                self.jobs.finish(attempt, token, claim["generation"], "done")
            except jobs.Refused:
                pass
        self.containers.auto = container
        plans = [self.plan(world.sites[:9]), self.plan(world.sites[5:])]
        runs = []
        for plan in plans:
            with self.store.as_user(self.ann) as conn:
                runs.append(workspace.create_run(conn, plan))
        started = [self.jobs.start(self.ann, run, f"start-{run}") for run in runs]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not all(self.state(self.ann, j)["state"] in ("done", "failed") for j in started):
            time.sleep(0.1)
        [t.join(10) for t in list(self.containers.threads)]
        self.assertEqual([self.state(self.ann, j)["state"] for j in started], ["done", "done"])
        self.assertEqual({n for n in asked.values()}, {1})      # no page was paid for twice
        for run, plan in zip(runs, plans):
            alone = self.desktop_fresh(world, plan)
            self.assertEqual(self.look(run)["rows"], alone["rows"])
        self.clean()

    def desktop_fresh(self, world, plan):
        self.desktop = Path(self.desktop).with_name(f"{uuid.uuid4().hex}.db")
        with db.using(self.desktop):
            db.init_db()
        return self.desktop_run(plan, False)


class TestRoutes(JobsBase):
    def client(self, user):
        token = auth.new_token()
        app = api.create_app(store=self.store, google=None, keys=None, cookie_secret="c" * 40, base_url="https://crawler.example",
                             jobs=self.jobs, watchdog_caller=lambda header: header == "Bearer right")
        with self.owner() as conn:
            conn.execute("INSERT INTO app.sessions (token_hash, owner_id, expires_at) VALUES (%s, %s, now() + interval '1 day')", (auth.token_hash(token), user))
        client = TestClient(app, base_url="https://crawler.example", headers={"X-Requested-With": "author-crawler"})
        client.cookies.set("__Host-session", auth.session_cookie("c" * 40, token))
        return client

    def test_starting_stopping_and_resuming(self):
        ann, ben, run = self.client(self.ann), self.client(self.ben), self.run_of(self.ann, "x")
        key = {"Idempotency-Key": "click-0001"}
        self.assertEqual(ann.post(f"/api/runs/{run}/start").status_code, 422)
        job = ann.post(f"/api/runs/{run}/start", headers=key).json()
        self.assertEqual(ann.post(f"/api/runs/{run}/start", headers=key).json()["id"], job["id"])
        self.assertEqual(ann.post(f"/api/runs/{run}/start", headers={"Idempotency-Key": "click-0002"}).status_code, 409)
        for path in (f"/api/runs/{run}/start", f"/api/runs/{run}/resume", f"/api/jobs/{job['id']}/stop", f"/api/jobs/{uuid.uuid4()}/stop", "/api/jobs/7/stop"):
            reply = ben.post(path, headers=key)
            self.assertEqual((reply.status_code, reply.json()), (404, {"detail": "not found"}), path)
        self.assertEqual(ben.get("/api/jobs").json(), {"jobs": []})
        self.assertEqual(ann.post(f"/api/jobs/{job['id']}/stop").json()["state"], "stopped")
        self.assertEqual(ann.post(f"/api/runs/{run}/resume").json()["state"], "running")

    def test_no_search_without_a_working_key(self):
        run, ann = self.run_of(self.ann, "x"), self.client(self.ann)
        for sql in ("UPDATE app.key_refs SET state = 'rejected'", "DELETE FROM app.key_refs"):
            self.rows_write(sql)
            reply = ann.post(f"/api/runs/{run}/start", headers={"Idempotency-Key": "click-0003"})
            self.assertEqual(reply.status_code, 409)
            self.assertIn("key", reply.json()["detail"])

    def rows_write(self, sql):
        with self.store.as_user(self.ann) as conn:
            conn.execute(sql)

    def test_only_the_watchdog_may_sweep(self):
        client = self.client(self.ann)
        client.headers.pop("X-Requested-With")
        self.assertEqual(client.post("/internal/watchdog").status_code, 401)
        self.assertEqual(client.post("/internal/watchdog", headers={"Authorization": "Bearer wrong"}).status_code, 401)
        self.assertEqual(client.post("/internal/watchdog", headers={"Authorization": "Bearer right"}).status_code, 200)


class TestGoogle(JobsBase):
    def test_the_requests_and_the_errors(self):
        sent = []

        class Session:
            status = 200

            def request(self, method, url, json=None, timeout=None):
                sent.append((method, url, json))
                reply = type("Reply", (), {})()
                reply.status_code, reply.json = self.status, lambda: {"metadata": {"name": "projects/p/locations/r/jobs/crawl/executions/e1"}}
                return reply
        cloud = launch.CloudRunJobs("p", "r", session=Session())
        self.assertEqual(cloud.launch("crawl", "attempt", "secret-token", None), "projects/p/locations/r/jobs/crawl/executions/e1")
        cloud.launch("analyze", "attempt", "secret-token", 2)
        self.assertTrue(sent[0][1].endswith("/jobs/crawl:run"))
        self.assertTrue(sent[1][1].endswith("/jobs/analyze-2:run"))
        Session.status = 500
        with self.assertRaises(launch.LaunchError) as caught:
            cloud.launch("crawl", "attempt", "secret-token", None)
        self.assertNotIn("secret-token", repr(caught.exception) + repr(caught.exception.__context__))

    def test_who_the_watchdog_is(self):
        good = {"iss": "https://accounts.google.com", "email": "dog@p.example", "email_verified": True}
        for claims, expected in ((good, True), ({**good, "email": "cat@p.example"}, False), ({**good, "email_verified": False}, False), ({**good, "iss": "x"}, False)):
            check = launch.google_caller("https://x/internal/watchdog", "dog@p.example", verify=lambda token, audience, c=claims: c)
            self.assertEqual(check("Bearer t"), expected)
            self.assertFalse(check("t"))
            self.assertFalse(check(""))
