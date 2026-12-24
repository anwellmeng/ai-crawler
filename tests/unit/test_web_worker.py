"""The hosted crawl job: what it sends, how it stops, and that a second attempt only does what is left."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
    """Keeps the attempt as the real one does: final rows are never handed out or overwritten."""

    def __init__(self, urls, *, max_seconds=60, stop_after=None, supersede_after=None):
        self.rows = {u: None for u in urls}
        self.max_seconds, self.stop_after, self.supersede_after = max_seconds, stop_after, supersede_after
        self.generation, self.sends, self.finished, self.beats = 0, [], [], 0

    async def claim(self):
        self.generation += 1
        left = [u for u, r in self.rows.items() if not (r and r["final"])]
        return {"generation": self.generation, "sites": [{"url": u} for u in left], "concurrency": 3,
                "max_seconds": self.max_seconds, "max_bytes": None}

    async def sites(self, rows):
        if self.supersede_after is not None and len(self.sends) >= self.supersede_after:
            raise worker.Superseded("taken over")
        for row in rows:
            self.sends.append(dict(row))
            old = self.rows[row["url"]]
            if not (old and old["final"]):
                self.rows[row["url"]] = dict(row)
        return {"stop": self.stop_after is not None and len(self.sends) >= self.stop_after}

    async def heartbeat(self, stats):
        self.beats += 1
        return {"stop": False}

    async def finish(self, outcome, error, stats):
        self.finished.append((outcome, error, stats))
        return {"ok": True}


class TestWorker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db_path = db.DB_PATH
        for name, value in (("CRAWL_RETRY_DELAY", 0), ("CRAWL_SECOND_PASS_PAUSE", 0)):
            p = patch.object(crawl, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def go(self, coordinator, site, **kwargs):
        with patch.object(crawl, "AsyncWebCrawler", _ctx(site)):
            code = await asyncio.wait_for(worker.run(coordinator, **kwargs), 20)
        self.assertEqual(db.DB_PATH, self.db_path)      # the process is as it was
        self.assertFalse(browser.isolated())
        return code

    async def test_every_site_is_sent_once_and_final(self):
        site = FakeSite({B: _fake_result(success=False, error_message="net::ERR_NAME_NOT_RESOLVED")})
        c = FakeCoordinator([A, B, C])
        self.assertEqual(await self.go(c, site), 0)
        self.assertEqual({u: r["status"] for u, r in c.rows.items()}, {A: "crawled", B: "failed", C: "crawled"})
        self.assertEqual(len(c.sends), 3)
        self.assertTrue(all(r["final"] for r in c.rows.values()))
        self.assertIn("test@example.com", c.rows[A]["markdown"])
        self.assertIsNone(c.rows[B]["markdown"])
        self.assertIn("ERR_NAME_NOT_RESOLVED", c.rows[B]["error"])
        (outcome, error, stats), = c.finished
        self.assertEqual((outcome, error), ("done", None))
        self.assertEqual(stats["sites_sent"], 3)
        self.assertTrue(all(isolated and "crawler_strategy" in kwargs for _, kwargs, isolated in site.browsers))

    async def test_a_blocked_site_is_not_final_until_its_second_pass(self):
        c = FakeCoordinator([A, B])
        site = FakeSite({A: [_fake_result(WALL), _fake_result(WALL), _fake_result()]})
        self.assertEqual(await self.go(c, site), 0)
        sends = [s for s in c.sends if s["url"] == A]
        self.assertEqual(sends[-1]["status"], "crawled")
        self.assertTrue(sends[-1]["final"])
        self.assertTrue(all(not s["final"] for s in sends[:-1]))

    async def test_a_site_still_blocked_at_the_end_becomes_final(self):
        c = FakeCoordinator([A])
        await self.go(c, FakeSite({A: _fake_result(WALL)}))
        self.assertEqual((c.rows[A]["status"], c.rows[A]["final"]), ("failed", True))
        self.assertIn("blocked:", c.rows[A]["error"])
        self.assertEqual(c.finished[0][0], "done")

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
        self.assertTrue(all(r["final"] for r in c.rows.values()))

    async def test_out_of_time(self):
        c = FakeCoordinator([A, B], max_seconds=1)
        self.assertEqual(await self.go(c, SlowSite(slow=[B])), 0)
        self.assertEqual(c.finished[0][0], "out_of_time")
        self.assertTrue(c.rows[A]["final"])

    async def test_a_superseded_worker_goes_quiet(self):
        c = FakeCoordinator([A, B, C], supersede_after=0)
        self.assertEqual(await self.go(c, SlowSite(slow=[C])), 3)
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
        with patch.object(crawl, "AsyncWebCrawler", Broken):
            self.assertEqual(await asyncio.wait_for(worker.run(c), 20), 1)
        outcome, error, _ = c.finished[0]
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
        self.assertGreater(c.beats, 2)

    async def test_the_scratch_file_is_deleted(self):
        made = []
        real = tempfile.mkdtemp

        def note(*a, **k):
            made.append(real(*a, **k))
            return made[-1]
        with patch.object(tempfile, "mkdtemp", note):
            await self.go(FakeCoordinator([A]), FakeSite())
        self.assertFalse([d for d in made if Path(d).exists()])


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
