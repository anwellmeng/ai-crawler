"""The hosted crawl job: what it sends, how it stops, and that a second attempt only does what is left."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from author_crawler import browser, crawl, db
from author_crawler.web import worker

from tests.unit.test_crawl import WALL, FakeSite, _fake_result

A, B, C = "https://a.example", "https://b.example", "https://c.example"


def _ctx(site):
    class Ctx:
        def __init__(self, config=None, **kwargs):
            site.browsers.append((config, kwargs, browser.isolated()))

        async def __aenter__(self):
            return site

        async def __aexit__(self, *_):
            return False
    return Ctx


class SlowSite(FakeSite):
    """`slow` urls never finish loading."""

    def __init__(self, pages=None, slow=()):
        super().__init__(pages)
        self.slow = set(slow)

    async def arun(self, url, config=None):
        if url in self.slow:
            self.called_urls.append(url)
            await asyncio.sleep(3600)
        return await super().arun(url, config)


class FakeCoordinator:
    """The service's side of a crawl attempt: a site with a result is never handed out again."""

    def __init__(self, urls, *, max_seconds=60, stop_after=None, supersede_after=None, max_bytes=None):
        self.attempt_id = "attempt"
        self.numbers = dict(enumerate(urls, 1))
        self.rows = {u: None for u in urls}
        self.max_seconds, self.max_bytes = max_seconds, max_bytes
        self.stop_after, self.supersede_after = stop_after, supersede_after
        self.generation, self.sends, self.finished, self.beats = 0, [], [], []

    async def claim(self):
        self.generation += 1
        return {"generation": self.generation, "phase": "crawl", "concurrency": 3,
                "seconds_left": self.max_seconds, "max_bytes": self.max_bytes}

    async def all_sites(self):
        return [{"n": n, "url": u} for n, u in self.numbers.items() if self.rows[u] is None]

    async def results(self, results, released=(), probes=()):
        if self.supersede_after is not None and len(self.sends) >= self.supersede_after:
            raise worker.Superseded("taken over")
        for row in results:
            url = self.numbers[row["n"]]
            assert self.rows[url] is None, "sent twice"
            self.rows[url] = dict(row)
            self.sends.append(url)
        return {"stop": self.stop_after is not None and len(self.sends) >= self.stop_after}

    async def heartbeat(self, done, total):
        self.beats.append((done, total))
        return {"stop": False}

    async def finish(self, outcome, error):
        self.finished.append((outcome, error))
        return {"ok": True}


class TestWorker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db_path = db.DB_PATH
        for name, value in (("CRAWL_RETRY_DELAY", 0), ("CRAWL_SECOND_PASS_PAUSE", 0)):
            p = patch.object(crawl, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def go(self, coordinator, site, **kwargs):
        self.said = []
        with patch.object(crawl, "AsyncWebCrawler", site if isinstance(site, type) else _ctx(site)), \
                patch.object(worker, "_say", lambda **line: self.said.append(line)):
            code = await asyncio.wait_for(worker.run_job(coordinator, flush_every=0.01, **kwargs), 20)
        self.assertEqual(db.DB_PATH, self.db_path)      # the process is as it was
        self.assertFalse(browser.isolated())
        return code

    async def test_every_site_is_sent_once(self):
        site = FakeSite({B: _fake_result(success=False, error_message="net::ERR_NAME_NOT_RESOLVED")})
        c = FakeCoordinator([A, B, C])
        self.assertEqual(await self.go(c, site), 0)
        self.assertEqual({u: r["status"] for u, r in c.rows.items()}, {A: "crawled", B: "failed", C: "crawled"})
        self.assertIn("test@example.com", c.rows[A]["markdown"])
        self.assertIsNone(c.rows[B]["markdown"])
        self.assertIn("ERR_NAME_NOT_RESOLVED", c.rows[B]["error"])
        self.assertEqual(c.finished, [("done", None)])
        self.assertEqual(self.said[-1]["stats"]["sites_sent"], 3)
        self.assertTrue(all(isolated and "crawler_strategy" in kwargs for _, kwargs, isolated in site.browsers))

    async def test_a_blocked_site_waits_for_its_second_pass(self):
        c = FakeCoordinator([A, B])
        site = FakeSite({A: [_fake_result(WALL), _fake_result(WALL), _fake_result()]})
        self.assertEqual(await self.go(c, site), 0)
        self.assertEqual(c.sends, [B, A])
        self.assertEqual(c.rows[A]["status"], "crawled")

    async def test_a_site_still_blocked_at_the_end_is_sent_as_failed(self):
        c = FakeCoordinator([A])
        await self.go(c, FakeSite({A: _fake_result(WALL)}))
        self.assertEqual(c.rows[A]["status"], "failed")
        self.assertIn("blocked:", c.rows[A]["error"])
        self.assertEqual(c.finished[0][0], "done")

    async def test_a_dropped_connection_waits_for_its_second_try(self):
        lost = _fake_result(success=False, error_message=f"net::ERR_SOCKET_NOT_CONNECTED at {A}")
        c = FakeCoordinator([A, B])
        self.assertEqual(await self.go(c, FakeSite({A: [lost, _fake_result()]})), 0)
        self.assertEqual(c.sends, [B, A])
        self.assertEqual(c.rows[A]["status"], "crawled")

    async def test_a_blocked_site_is_left_for_the_next_attempt_when_stopped(self):
        c = FakeCoordinator([A, B], stop_after=1)
        with patch.object(crawl, "CRAWL_SECOND_PASS_PAUSE", 60):     # stopped before that pass gets to it
            self.assertEqual(await self.go(c, FakeSite({A: _fake_result(WALL)})), 0)
        self.assertEqual((c.sends, c.finished[0][0]), ([B], "stopped"))
        self.assertIsNone(c.rows[A])

    async def test_stop_keeps_what_finished_and_the_next_attempt_does_the_rest(self):
        c = FakeCoordinator([A, B, C], stop_after=2)
        self.assertEqual(await self.go(c, SlowSite(slow=[C])), 0)
        self.assertEqual(c.finished[0][0], "stopped")
        self.assertIsNone(c.rows[C])
        c.stop_after = None
        again = FakeSite()
        self.assertEqual(await self.go(c, again), 0)
        self.assertEqual(again.called_urls, [C])
        self.assertEqual(c.finished[1][0], "done")
        self.assertTrue(all(c.rows.values()))

    async def test_out_of_time(self):
        c = FakeCoordinator([A, B], max_seconds=1)
        self.assertEqual(await self.go(c, SlowSite(slow=[B])), 0)
        self.assertEqual(c.finished[0][0], "out_of_time")
        self.assertEqual(c.rows[A]["status"], "crawled")

    async def test_past_the_byte_limit_no_failure_is_blamed_on_a_site(self):
        site = FakeSite({B: _fake_result(success=False, error_message="net::ERR_TUNNEL_CONNECTION_FAILED")})
        c = FakeCoordinator([A, B], max_bytes=0)
        self.assertEqual(await self.go(c, site), 1)
        self.assertEqual(c.finished, [("failed", "byte limit reached")])
        self.assertEqual(c.rows, {A: None, B: None})

    async def test_a_superseded_worker_goes_quiet(self):
        c = FakeCoordinator([A, B, C], supersede_after=0)
        self.assertEqual(await self.go(c, SlowSite(slow=[C])), 0)
        self.assertEqual(self.said[-1]["outcome"], "superseded")
        self.assertEqual((c.sends, c.finished), ([], []))

    async def test_a_browser_that_will_not_start_fails_the_attempt(self):
        class Broken:
            def __init__(self, **_):
                pass

            async def __aenter__(self):
                raise RuntimeError("No usable sandbox!\nlong trace")

            async def __aexit__(self, *_):
                return False
        c = FakeCoordinator([A])
        self.assertEqual(await self.go(c, Broken), 1)
        outcome, error = c.finished[0]
        self.assertEqual(outcome, "failed")
        self.assertIn("No usable sandbox!", error)
        self.assertNotIn("long trace", error)
        self.assertIsNone(c.rows[A])

    async def test_nothing_left_opens_no_browser(self):
        c, site = FakeCoordinator([]), FakeSite()
        self.assertEqual(await self.go(c, site), 0)
        self.assertEqual((site.browsers, c.finished[0][0]), ([], "done"))

    async def test_heartbeats_go_out_during_a_long_page(self):
        c = FakeCoordinator([A], max_seconds=1)
        await self.go(c, SlowSite(slow=[A]), heartbeat_every=0.1)
        self.assertGreater(len(c.beats), 2)
        self.assertEqual(c.beats[0], (0, 1))

    async def test_a_heartbeat_that_says_superseded_ends_it_quietly(self):
        class Replaced(FakeCoordinator):
            async def heartbeat(self, done, total):
                raise worker.Superseded("taken over")
        c = Replaced([A])
        self.assertEqual(await self.go(c, SlowSite(slow=[A]), heartbeat_every=0.05), 0)
        self.assertEqual(self.said[-1]["outcome"], "superseded")
        self.assertEqual((c.sends, c.finished), ([], []))

    async def test_the_scratch_file_is_deleted(self):
        made = []
        real = tempfile.mkdtemp

        def note(*a, **k):
            made.append(real(*a, **k))
            return made[-1]
        with patch.object(tempfile, "mkdtemp", note):
            await self.go(FakeCoordinator([A]), FakeSite())
        self.assertFalse([d for d in made if Path(d).exists()])


class TestCoordinator(unittest.IsolatedAsyncioTestCase):
    async def ask(self, *statuses, retry_for=5.0):
        """What one call makes of these replies, and how often it was sent."""
        asked = []

        def reply(request):
            asked.append(request)
            return httpx.Response(statuses[min(len(asked), len(statuses)) - 1], json={"stop": False})
        c = worker.Coordinator("https://service.test/", "attempt", "token", retry_for=retry_for,
                               transport=httpx.MockTransport(reply))
        with patch.object(worker.asyncio, "sleep", AsyncMock()):
            try:
                result = await c.heartbeat(1, 2)
            except Exception as exc:
                result = type(exc)
            finally:
                await c.aclose()
        self.assertEqual(str(asked[0].url), "https://service.test/internal/work/attempt/heartbeat")
        self.assertEqual(asked[0].headers["authorization"], "Bearer token")
        return result, len(asked)

    async def test_what_each_reply_means(self):
        for status, meaning in ((401, worker.Superseded), (409, worker.Superseded), (413, worker.Rejected),
                                (422, worker.Rejected), (404, worker.CoordinatorError)):
            with self.subTest(status):
                self.assertEqual(await self.ask(status), (meaning, 1))      # and it isn't tried again

    async def test_trouble_on_the_way_is_tried_again_for_a_while(self):
        self.assertEqual(await self.ask(503, 429, 200), ({"stop": False}, 3))
        self.assertEqual(await self.ask(503, retry_for=0), (worker.CoordinatorError, 1))


class TestMain(unittest.TestCase):
    def test_missing_settings_exit_2_without_showing_the_token(self):
        import contextlib
        import io
        out = io.StringIO()
        with patch.dict(os.environ, {"ATTEMPT_TOKEN": "s3cret-token"}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            os.environ.pop("COORDINATOR_URL", None)
            try:
                code = worker.main()
            except SystemExit as exc:
                code = exc.code
            self.assertNotIn("ATTEMPT_TOKEN", os.environ)
        self.assertEqual(code, 2)
        self.assertNotIn("s3cret-token", out.getvalue())

    def test_a_hosted_job_never_writes_a_site_address(self):
        """What Cloud Run showed: a cancelled page's address, in asyncio's own error message."""
        script = '''
import asyncio, gc, logging, os, sys, warnings
from author_crawler.web import worker
URL = "https://visited.example/contact"

async def run_job(coordinator):
    failed = asyncio.get_running_loop().create_future()
    failed.set_exception(RuntimeError(f'navigating to "{URL}"'))
    del failed
    gc.collect()
    logging.getLogger("crawl4ai").error("could not read %s", URL)
    warnings.warn(URL)
    print(URL)
    os.write(2, URL.encode())
    worker.logger.warning("our own line")
    worker._say(event="end", outcome="stopped")
    keep.append(asyncio.ensure_future(late()))
    return 0

async def late():
    try:
        await asyncio.sleep(60)
    finally:
        raise RuntimeError(URL)

keep = []
worker.run_job = run_job
worker.main()
raise RuntimeError(URL)
'''
        env = dict(os.environ, PYTHONPATH="src", COORDINATOR_URL="http://127.0.0.1:9", ATTEMPT_ID="x", ATTEMPT_TOKEN="t")
        done = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotIn("visited.example", done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout), {"event": "end", "outcome": "stopped"})
        self.assertIn("our own line", done.stderr)
        self.assertIn("RuntimeError", done.stderr)      # that something failed is still reported
        self.assertNotEqual(done.returncode, 0)
