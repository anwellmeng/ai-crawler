"""The containers' side of a job: the real workers against the real routes and a real Postgres. The
browser and Claude are fakes, and the fake Claude keeps its own list of what it was sent, which is
what decides here whether anything was paid for twice. Skipped without TEST_DATABASE_URL."""

import asyncio
import base64
import inspect
import logging
import os
import re
import unittest
import uuid
from collections import Counter
from unittest.mock import patch

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from author_crawler import analyze, crawl  # noqa: E402
from author_crawler.web import analyze_worker, api, internal, jobs, people, work, worker, workspace  # noqa: E402
from tests.fakes import fake_anthropic, message, reply, status_error  # noqa: E402
from tests.unit.test_crawl import _fake_result  # noqa: E402
from tests.unit.test_web_api import CountingStore  # noqa: E402
from tests.unit.test_web_jobs import JobsBase  # noqa: E402
from tests.unit.test_web_worker import _ctx  # noqa: E402

BASE = "https://crawler.example"
KEY = "sk-ant-api03-" + "Zq7" * 20


class WorkBase(JobsBase):
    def setUp(self):
        super().setUp()
        self.store = CountingStore(self.url)
        self.jobs = jobs.Jobs(self.store, self.containers, self.alarm, secret="s" * 40)
        self.app = api.create_app(store=self.store, google=None, keys=None, cookie_secret="c" * 40, base_url=BASE, jobs=self.jobs)
        self.ran, self.asked, self.replies = 0, Counter(), []
        self.ask = None      # stands in for the world's Claude

    def world(self, seed, count=8, kind=None):
        world = super().world(seed, count)
        world.browsers = []
        world.next_pass()
        if kind:
            world.kinds = {k: kind for k in world.kinds}

        async def claude(**request):
            self.asked[self.site_in(request)] += 1
            if "my little website" in request["messages"][0]["content"]:
                return message(reply(), usage=(100, 10))
            return await (self.ask or world.claude)(**request)
        self.world_claude = world.claude
        for p in (patch.object(crawl, "AsyncWebCrawler", _ctx(world)), patch.object(analyze, "AsyncAnthropic", fake_anthropic(side_effect=claude))):
            p.start()
            self.addCleanup(p.stop)
        return world

    @staticmethod
    def site_in(request):
        found = re.search(r"name=(\w+)", request["messages"][0]["content"])
        return found[1] if found else "probe"

    # ── Containers ──

    def coordinator(self, attempt, token):
        async def app(scope, receive, send):
            async def keep(message):
                if message["type"] == "http.response.body":
                    self.replies.append(message.get("body", b"").decode("utf-8", "replace"))
                await send(message)
            await self.app(scope, receive, keep)
        return worker.Coordinator(BASE, str(attempt), token, transport=httpx.ASGITransport(app), retry_for=2)

    async def container_main(self, kind, attempt, token, **options):
        c = self.coordinator(attempt, token)
        try:
            if kind == "crawl":
                return await worker.run_job(c, flush_every=0.01, **options)
            return await analyze_worker.run(c, lambda version: KEY, flush_every=0.01, window=0.01, **options)
        finally:
            await c.aclose()

    def play(self, limit=30):
        """Run launched containers, one after the other, until none is left."""
        while self.ran < len(self.containers.launched):
            self.assertLess(self.ran, limit)
            kind, attempt, token, _ = self.containers.launched[self.ran]
            self.ran += 1
            asyncio.run(asyncio.wait_for(self.container_main(kind, attempt, token), 60))

    def search(self, urls, **options):
        with self.store.as_user(self.ann) as conn:
            run = workspace.create_run(conn, self.plan(urls), **options)
        return run, self.jobs.start(self.ann, run, uuid.uuid4().hex)

    def calls(self):
        return Counter(r["state"] for r in self.rows(self.ann, "SELECT state FROM app.paid_calls"))

    def to_analysis(self, urls):
        """A search that has been crawled and whose analyze container is next."""
        run, job = self.search(urls)
        kind, attempt, token, _ = self.containers.launched[self.ran]
        self.ran += 1
        self.assertEqual(kind, "crawl")
        asyncio.run(self.container_main(kind, attempt, token))
        self.assertEqual(self.containers.launched[self.ran][0], "analyze")
        return run, job


class TestNoLongerWanted(WorkBase):
    """Cloud Run counts another status than 0 as a failed job, and the owner gets an alert."""

    def test_someone_taken_off_while_their_container_starts(self):
        world = self.world(1, count=4, kind="mail")
        for kind in ("crawl", "analyze"):
            with self.subTest(kind):
                urls = world.sites[:2] if kind == "crawl" else world.sites[2:]
                self.search(urls) if kind == "crawl" else self.to_analysis(urls)
                launched, attempt, token, _ = self.containers.launched[-1]
                self.assertEqual(launched, kind)
                with self.owner() as conn:
                    people.set_active(conn, self.ann, False)
                self.replies.clear()
                self.assertEqual(asyncio.run(self.container_main(kind, attempt, token)), 0)
                self.assertFalse(self.asked)
                with self.owner() as conn:
                    people.set_active(conn, self.ann, True)
                with self.store.as_user(self.ann) as conn:
                    conn.execute("INSERT INTO app.key_refs (owner_id, version) VALUES (app.current_user_id(), '1')")
                self.ran = len(self.containers.launched)


class TestSameResults(WorkBase):
    def test_a_search_in_containers_gives_what_the_desktop_gives(self):
        phases_seen = set()
        for seed in range(8):
            if seed:
                self.setUp()
            world = self.world(seed, count=10)
            for number in range(2):
                if number:
                    world.next_pass()
                plan = self.plan(world.random.sample(world.sites, 8))
                with self.subTest(seed=seed, number=number):
                    ours = self.desktop_run(plan, False)
                    self.asked.clear()
                    with self.store.as_user(self.ann) as conn:
                        review = workspace.classify(conn, plan)
                    with self.store.as_user(self.ann) as conn:
                        run = workspace.create_run(conn, plan, kinds={s.key: s.kind for s in review.sites})
                    job = self.jobs.start(self.ann, run, uuid.uuid4().hex)
                    self.play()
                    self.assertEqual(self.state(self.ann, job)["state"], "done")
                    theirs = self.look(run)
                    for part in ("rows", "counts", "status", "websites", "recipients", "totals", "tokens"):
                        self.assertEqual(ours[part], theirs[part], part)
            phases_seen |= {r["phase"] for r in self.rows(self.ann, "SELECT DISTINCT phase FROM app.attempts")}
        self.assertEqual(phases_seen, {"crawl", "analyze", "rescan"})
        self.clean()


class TestPaying(WorkBase):
    def test_a_request_is_recorded_before_it_leaves(self):
        world, missing = self.world(1, kind="mail"), []

        async def ask(**request):
            name = self.site_in(request)
            found = self.rows(self.ann, "SELECT c.state FROM app.paid_calls c JOIN app.sites s ON s.id = c.site_id WHERE s.url LIKE %s", f"%{name}.example%")
            if [r["state"] for r in found] != ["sending"]:
                missing.append((name, found))
            return await self.world_claude(**request)
        self.ask = ask
        self.search(world.sites)
        self.play()
        self.assertEqual(missing, [])
        self.assertEqual((len(self.asked), self.calls()), (8, Counter(done=8)))

    def test_nothing_is_sent_if_it_cannot_be_recorded(self):
        world = self.world(1, kind="mail")
        self.to_analysis(world.sites)
        with patch.object(work, "sending", side_effect=RuntimeError("no database")):
            kind, attempt, token, _ = self.containers.launched[self.ran]
            asyncio.run(self.container_main(kind, attempt, token))
        self.assertEqual(self.asked, Counter())

    def test_a_site_the_service_holds_back_is_not_sent(self):
        """Settled by something else after the worker was given it."""
        world, real, settled = self.world(1, kind="mail"), work.sending, []
        self.to_analysis(world.sites)

        def sending(*args, **kwargs):
            if not settled:
                settled.append(1)
                self.rows_write("UPDATE app.sites SET analyze_status = 'failed' WHERE url = 'https://site3.example'")
            return real(*args, **kwargs)
        with patch.object(work, "sending", sending):
            self.play()
        self.assertEqual((len(self.asked), self.asked["site3"]), (7, 0))

    def test_a_killed_container_never_pays_twice(self):
        world = self.world(2, kind="mail")
        run, job = self.to_analysis(world.sites)
        kind, attempt, token, _ = self.containers.launched[self.ran]
        self.ran += 1
        answered = []

        async def ask(**request):
            if len(answered) >= 3:
                await asyncio.sleep(3600)
            answered.append(1)
            return await self.world_claude(**request)
        self.ask = ask

        async def killed():
            task = asyncio.create_task(self.container_main(kind, attempt, token))
            for _ in range(400):
                await asyncio.sleep(0.02)
                if len(self.asked) == 8 and self.calls()["done"] == 3:
                    break
            with patch.object(worker.Coordinator, "_post", side_effect=worker.Superseded("the process is gone")):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        asyncio.run(killed())
        self.ask = None
        self.assertEqual(self.calls(), Counter(done=3, sending=5))
        self.expire()
        self.jobs.sweep()
        self.play()
        self.assertEqual(set(self.asked.values()), {1})
        view = self.state(self.ann, job)
        self.assertEqual((view["state"], view["charge_unknown"]), ("done", 5))
        lost = [r for r in self.look(run)["rows"] if r["analyze_status"] == "failed"]
        self.assertEqual(len(lost), 5)
        self.assertIn("may have been charged", lost[0]["analyze_error"])
        # A stop, a sweep or opening the page asks nothing again; agreeing asks for exactly those.
        self.jobs.sweep()
        self.jobs.list(self.ann)
        self.play()
        self.assertEqual(sum(self.asked.values()), 8)
        again = self.jobs.retry_unknown(self.ann, run, "agree-01")
        self.play()
        self.assertEqual((self.state(self.ann, again)["state"], self.state(self.ann, again)["charge_unknown"]), ("done", 0))
        self.assertEqual(sorted(self.asked.values()), [1, 1, 1, 2, 2, 2, 2, 2])
        with self.assertRaises(jobs.Conflict):
            self.jobs.retry_unknown(self.ann, run, "agree-02")

    def test_a_lost_answer_is_not_asked_again_by_their_other_search(self):
        world = self.world(2, kind="mail")
        self.to_analysis(world.sites[:1])
        with self.store.as_user(self.ann) as conn:
            other = workspace.create_run(conn, self.plan(world.sites[:1]))
        waiting = self.jobs.start(self.ann, other, "other-one")
        self.assertEqual(waiting["state"], "waiting")
        _, attempt, token, _ = self.containers.launched[self.ran]
        self.ran += 1
        claim = self.jobs.claim(attempt, token)
        self.assertEqual(work.sending(self.jobs, attempt, token, claim["generation"], [{"n": 0, "tries": 1}])["allowed"], [0])
        self.expire()
        self.jobs.sweep()
        self.play()
        self.assertEqual(self.asked, Counter())
        self.assertEqual((self.state(self.ann, waiting)["state"], self.state(self.ann, waiting)["charge_unknown"]), ("done", 1))

    def test_replies_that_say_no_are_counted_too(self):
        world = self.world(3)
        world.kinds = {k: "refused" for k in world.kinds}
        run, job = self.search(world.sites)
        self.play()
        self.assertEqual(self.calls(), Counter(done=8))
        self.assertGreater(self.look(run)["tokens"][0], 0)
        self.assertEqual(self.state(self.ann, job)["charge_unknown"], 0)

    def test_errors_and_whether_they_cost(self):
        world, bad = self.world(4, kind="mail"), {"site0": lambda: status_error(429), "site1": lambda: analyze.APITimeoutError(request=None)}

        async def ask(**request):
            name = self.site_in(request)
            if name in bad:
                raise bad[name]()
            return await self.world_claude(**request)
        self.ask = ask
        with patch.object(analyze, "_retry_delay", lambda *a: 0):
            self.search(world.sites)
            self.play()
        states = {r["url"]: (r["state"], r["tries"]) for r in self.rows(self.ann, "SELECT s.url, c.state, c.tries FROM app.paid_calls c JOIN app.sites s ON s.id = c.site_id")}
        self.assertEqual((states["https://site0.example"], states["https://site1.example"], states["https://site2.example"]), (("unbilled", 6), ("unknown", 6), ("done", 1)))

    def test_what_ends_a_search_at_once(self):
        cases = {"key": (lambda: status_error(401), "working key", "rejected"), "money": (lambda: status_error(402), "spend limit", "active"),
                 "spend limit": (lambda: status_error(400), "spend limit", "active"), "model": (lambda: status_error(404), "model", "active")}
        for number, (name, (error, says, key_state)) in enumerate(cases.items()):
            if number:
                self.setUp()
            with self.subTest(name):
                world = self.world(5, kind="mail")

                async def ask(**request):
                    raise error()
                self.ask = ask
                run, job = self.search(world.sites)
                self.play()
                view = self.state(self.ann, job)
                self.assertEqual(view["state"], "failed")
                self.assertIn(says, view["error"])
                self.assertEqual(len(self.containers.launched), 2)      # one crawl, one analysis: not tried again
                self.assertEqual(self.rows(self.ann, "SELECT state FROM app.key_refs")[0]["state"], key_state)
                self.assertEqual(view["charge_unknown"], 0)
                self.rows_write("UPDATE app.key_refs SET state = 'active'")
                self.ask = None
                again = self.jobs.resume(self.ann, run)
                self.play()
                self.assertEqual(self.state(self.ann, again)["state"], "done")

    def rows_write(self, sql):
        with self.store.as_user(self.ann) as conn:
            conn.execute(sql)

    def test_a_stop_keeps_what_is_paid_for_and_sends_nothing_new(self):
        world = self.world(6, count=30, kind="mail")
        run, job = self.to_analysis(world.sites)
        kind, attempt, token, _ = self.containers.launched[self.ran]
        self.ran += 1
        at_stop = []

        async def ask(**request):
            while not at_stop:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.4)      # longer than the heartbeat takes to say stop
            return await self.world_claude(**request)
        self.ask = ask

        async def go():
            task = asyncio.create_task(self.container_main(kind, attempt, token, heartbeat_every=0.05))
            while len(self.asked) < 10:
                await asyncio.sleep(0.02)
            await asyncio.to_thread(self.jobs.stop, self.ann, uuid.UUID(job["id"]))
            at_stop.append(1)
            await asyncio.wait_for(task, 30)
        asyncio.run(go())
        self.assertEqual((sum(self.asked.values()), self.calls()["done"], self.calls()["unknown"]), (10, 10, 0))
        self.assertEqual(self.state(self.ann, job)["state"], "stopped")
        self.ask = None
        self.jobs.resume(self.ann, run)
        self.play()
        self.assertEqual((len(self.asked), set(self.asked.values())), (30, {1}))

    def test_a_stop_nobody_asked_for_says_why(self):
        for name, change, says in (("limit", None, "2-hour"), ("key", "DELETE FROM app.key_refs", "key")):
            if name == "key":
                self.setUp()
            with self.subTest(name):
                world = self.world(7, kind="mail")
                _, job = self.to_analysis(world.sites)
                if change:
                    self.rows_write(change)
                else:
                    self.jobs.limit = 0
                self.play()
                self.assertEqual(self.asked, Counter())
                self.assertIn(says, self.state(self.ann, job)["error"] or "")

    def test_switching_someone_off_while_sending(self):
        world = self.world(2, kind="mail")
        self.to_analysis(world.sites)
        _, attempt, token, _ = self.containers.launched[self.ran]
        claim = self.jobs.claim(attempt, token)
        work.sending(self.jobs, attempt, token, claim["generation"], [{"n": 0, "tries": 1}])
        with self.owner() as conn:
            people.set_active(conn, self.ann, False)
        self.assertEqual(self.calls(), Counter(unknown=1))
        with self.assertRaises(jobs.Refused):
            work.sending(self.jobs, attempt, token, claim["generation"], [{"n": 1, "tries": 1}])


class TestTrust(WorkBase):
    def post(self, attempt, token, call, body, **options):
        client = TestClient(self.app, base_url=BASE)
        return client.post(f"/internal/work/{attempt}/{call}", json=body, headers={"Authorization": f"Bearer {token}"}, **options)

    def test_strangers_never_reach_the_database_or_send_a_body(self):
        self.start(self.ann, "x")
        self.start(self.ben, "y")
        (_, attempt, token, _), (_, other, _, _) = self.containers.launched
        nonce, signature = token.split(".")
        before = self.store.connections
        for a, t in ((attempt, "junk"), (attempt, ""), (attempt, "a.b"), (attempt, f"{nonce}x.{signature}"), (other, token), (uuid.uuid4(), token), ("../x", token)):
            for call in internal.BODY_LIMITS:
                self.assertIn(self.post(a, t, call, {}).status_code, (401, 403, 404), (a, t))
        self.assertEqual(self.post(attempt, token, "nothing", {}).status_code, 401)
        self.assertEqual(self.post(attempt, token, "claim", {"x": "y" * 2_000}).status_code, 413)
        self.assertEqual(self.store.connections, before)
        self.assertEqual(self.post(attempt, token, "claim", {}).status_code, 200)

    def test_a_crawl_container_can_only_report_its_own_pages(self):
        self.start(self.ann, "x", "y")
        _, attempt, token, _ = self.containers.launched[0]
        generation = self.post(attempt, token, "claim", {}).json()["generation"]
        page = {"n": 0, "status": "crawled", "markdown": "text", "error": None}
        refused = [[{**page, "author": ["me@evil.example"]}], [{**page, "n": 2}], [{**page, "n": -1}], [{**page, "status": "done"}], [{**page, "url": "https://z.example"}],
                   [{"n": 0, "status": "done", "author": ["me@evil.example"], "input_tokens": 1, "output_tokens": 1}], [{**page, "n": "0"}]]
        for items in refused:
            self.assertEqual(self.post(attempt, token, "results", {"generation": generation, "results": items}).status_code, 422, items)
        for body in ({"results": [], "released": [0]}, {"results": [], "probes": [{"id": 1}]}):
            self.assertEqual(self.post(attempt, token, "results", {"generation": generation, **body}).status_code, 422)
        self.assertEqual(self.post(attempt, token, "sending", {"generation": generation, "sites": [{"n": 0, "tries": 1}]}).status_code, 422)
        for outcome in ("key_rejected", "no_credit"):
            self.assertEqual(self.post(attempt, token, "finish", {"generation": generation, "outcome": outcome}).status_code, 422)
        self.assertEqual(self.rows(self.ann, "SELECT state FROM app.key_refs")[0]["state"], "active")
        self.assertEqual({r["crawl_status"] for r in self.rows(self.ann, "SELECT crawl_status FROM app.sites")}, {"pending"})
        self.assertEqual(self.post(attempt, token, "results", {"generation": generation, "results": [page]}).status_code, 200)
        changed = {**page, "markdown": "something else"}      # said once; it can't be changed afterwards
        self.assertEqual(self.post(attempt, token, "results", {"generation": generation, "results": [changed]}).status_code, 200)
        self.assertEqual([r["markdown"] for r in self.rows(self.ann, "SELECT markdown FROM app.sites ORDER BY id")], ["text", None])
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.site_results"), [])
        self.assertEqual(self.post(attempt, token, "results", {"generation": generation + 1, "results": []}).status_code, 409)

    def test_an_analysis_needs_a_recorded_request(self):
        world = self.world(1, kind="mail")
        self.to_analysis(world.sites)
        _, attempt, token, _ = self.containers.launched[self.ran]
        generation = self.post(attempt, token, "claim", {}).json()["generation"]
        item = {"n": 0, "status": "done", "author": ["a@site0.example"], "input_tokens": 5, "output_tokens": 5}
        self.post(attempt, token, "results", {"generation": generation, "results": [item]})
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.site_results"), [])
        for _ in range(2):      # a report whose reply was lost is sent again, and counts once
            self.post(attempt, token, "sending", {"generation": generation, "sites": [{"n": 0, "tries": 1}]})
            self.post(attempt, token, "results", {"generation": generation, "results": [item]})
        self.assertEqual(len(self.rows(self.ann, "SELECT 1 FROM app.site_results")), 1)
        run = self.rows(self.ann, "SELECT input_tokens, output_tokens, cost FROM app.runs")[0]
        self.assertEqual((run["input_tokens"], run["output_tokens"]), (5, 5))
        self.assertGreater(run["cost"], 0)

    def test_a_container_is_given_only_its_own_sites(self):
        self.start(self.ann, "x")
        self.start(self.ben, "private")
        _, attempt, token, _ = self.containers.launched[0]
        generation = self.post(attempt, token, "claim", {}).json()["generation"]
        given = self.post(attempt, token, "sites", {"generation": generation}).json()
        self.assertEqual(given, {"sites": [{"n": 0, "url": "https://x.example"}], "next": None})

    def test_retrying_is_for_the_person_who_owns_it(self):
        from tests.unit.test_web_jobs import TestRoutes
        run = self.run_of(self.ann, "x")
        ben, ann = TestRoutes.client(self, self.ben), TestRoutes.client(self, self.ann)
        path, key = f"/api/runs/{run}/retry-charged", {"Idempotency-Key": "agree-0001"}
        self.assertEqual(ben.post(path, headers=key).status_code, 404)
        self.assertEqual(ann.post(path).status_code, 422)
        self.assertEqual(ann.post(path, headers=key).status_code, 409)      # nothing to agree to


class TestOneBadSite(WorkBase):
    def run_with(self, page):
        world = self.world(1, kind="mail")
        real = world.arun

        async def arun(url, config=None):
            return page() if url == world.sites[0] else await real(url, config)
        world.arun = arun
        run, job = self.search(world.sites)
        self.play()
        self.assertEqual(self.state(self.ann, job)["state"], "done")
        rows = {r["url"]: r for r in self.look(run)["rows"]}
        self.assertEqual(sum(bool(r["author_emails"]) for u, r in rows.items() if u != world.sites[0]), 7)
        self.assertEqual({c for u, c in self.asked.items() if u != "probe" and u != "site0"}, {1})
        return rows[world.sites[0]]

    def test_an_enormous_page(self):
        self.run_with(lambda: _fake_result("name=site0 kind=nothing pass=1 " + "漢字" * 3_000_000))

    def test_a_page_that_grows_when_it_is_sent(self):
        self.run_with(lambda: _fake_result("name=site0 kind=nothing pass=1 " + '\x01"\\' * 1_500_000))

    def test_a_contact_page_with_an_endless_address(self):
        world = self.world(1, kind="missing")
        real, long = world.arun, "/contact?x=" + "y" * 5_000

        async def arun(url, config=None):
            result = await real(url, config)
            if url == world.sites[0] + "/contact":
                result.url = result.redirected_url = world.sites[0] + long
            return result
        world.arun = arun
        _, job = self.search(world.sites)
        self.play()
        self.assertEqual(self.state(self.ann, job)["state"], "done")


class TestSecrets(WorkBase):
    def test_the_key_and_the_sites_stay_out_of_everything(self):
        world, records = self.world(8, kind="mail"), []

        class Keep(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))
        handler = Keep()
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)

        async def ask(**request):
            raise RuntimeError(f"it broke with {KEY} for jane@site1.example")
        self.ask = ask
        self.search(world.sites)
        self.play()
        with self.owner() as conn:
            conn.execute("ALTER TABLE app.sites NO FORCE ROW LEVEL SECURITY")
            stored = str(conn.execute("SELECT analyze_error FROM app.sites").fetchall())
            conn.execute("ALTER TABLE app.sites FORCE ROW LEVEL SECURITY")
        tokens = [c[2] for c in self.containers.launched]
        for text in ("\n".join(records), "\n".join(self.replies), stored):
            for secret in (KEY, KEY[13:40], *tokens):
                self.assertNotIn(secret, text)
        self.assertNotIn("jane@", stored + "\n".join(records))

    def test_reading_the_pinned_version_from_secret_manager(self):
        seen = []

        def handle(request):
            seen.append((str(request.url), request.headers.get("authorization")))
            if request.url.host == "metadata.google.internal":
                return httpx.Response(200, json={"access_token": "account-token"})
            return httpx.Response(200, json={"payload": {"data": base64.b64encode(KEY.encode() + b"\n").decode()}})
        real = httpx.Client
        with patch.object(httpx, "Client", lambda **k: real(transport=httpx.MockTransport(handle))), \
                patch.dict("os.environ", {"CLAUDE_KEY_SECRET": "projects/p/secrets/claude-key-2"}):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            self.assertEqual(analyze_worker._key_source()("7"), KEY)
            with self.assertRaises(RuntimeError):
                analyze_worker._key_source()(None)
        self.assertEqual(seen[1], ("https://secretmanager.googleapis.com/v1/projects/p/secrets/claude-key-2/versions/7:access", "Bearer account-token"))


class TestGateOff(unittest.TestCase):
    def test_the_desktop_has_no_gate(self):
        """The hosted hook must not change what the CLI and the app do."""
        self.assertIsNone(inspect.signature(analyze.analyze).parameters["gate"].default)
        self.assertIsNone(inspect.signature(analyze.analyze).parameters["client"].default)
