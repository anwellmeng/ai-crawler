import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import requests

from author_crawler.config import CRAWL_PAGE_TIMEOUT
from author_crawler.scrapers import fetch
from author_crawler.scrapers.fetch import (
    BrowserFetcher, FetchError, RequestsFetcher, _PoliteFetcher, make_fetcher,
)


def response(status=200, url="https://award.test/x", text="<html></html>"):
    return SimpleNamespace(status_code=status, url=url, text=text)


class TestRequestsFetcher(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(fetch, "RETRY_DELAY", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, *replies, url="https://award.test/x"):
        """Fetch `url` with Session.get answering `replies` in turn (exceptions are raised)."""
        with patch.object(requests.Session, "get", side_effect=list(replies)) as get:
            async def go():
                async with RequestsFetcher(concurrency=2) as fetcher:
                    return await fetcher.fetch(url)
            try:
                return asyncio.run(go()), get
            except FetchError as exc:
                exc.get = get
                raise

    def test_ok_page_uses_response_url_as_final_url(self):
        page, get = self.fetch(response(url="https://award.test/moved", text="<p>hi</p>"))
        self.assertEqual((page.url, page.final_url, page.status, page.html),
                         ("https://award.test/x", "https://award.test/moved", 200, "<p>hi</p>"))
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs["timeout"], 20.0)

    def test_status_400_and_up_is_a_fetch_error_without_retry(self):
        for status in (400, 403, 404, 410):
            with self.subTest(status=status), self.assertRaises(FetchError) as ctx:
                self.fetch(response(status))
            self.assertEqual(ctx.exception.status, status)
            self.assertEqual(ctx.exception.reason, f"HTTP {status}")
            self.assertEqual(ctx.exception.get.call_count, 1)

    def test_503_is_retried_once_then_succeeds(self):
        page, get = self.fetch(response(503), response(200, text="ok"))
        self.assertEqual(page.html, "ok")
        self.assertEqual(get.call_count, 2)

    def test_429_is_retried(self):
        page, get = self.fetch(response(429), response(200))
        self.assertEqual(page.status, 200)
        self.assertEqual(get.call_count, 2)

    def test_one_retry_only(self):
        with self.assertRaises(FetchError) as ctx:
            self.fetch(response(503), response(503), response(200))
        self.assertEqual(ctx.exception.reason, "HTTP 503")
        self.assertEqual(ctx.exception.get.call_count, 2)

    def test_timeout_retried_then_reported(self):
        with self.assertRaises(FetchError) as ctx:
            self.fetch(requests.Timeout("slow"), requests.Timeout("slow"))
        self.assertIn("Timeout", ctx.exception.reason)
        self.assertIsNone(ctx.exception.status)
        self.assertEqual(ctx.exception.get.call_count, 2)

    def test_connection_error_then_ok(self):
        page, get = self.fetch(requests.ConnectionError("reset"), response(200))
        self.assertEqual(page.status, 200)
        self.assertEqual(get.call_count, 2)

    def test_sends_a_user_agent(self):
        fetcher = RequestsFetcher()
        self.assertIn("author-crawler", fetcher._session.headers["User-Agent"])
        asyncio.run(fetcher.close())


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class Recording(_PoliteFetcher):
    """A polite fetcher whose network is a coroutine; records starts and overlap."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.starts: list[tuple[str, float]] = []
        self.in_flight = 0
        self.peak = 0

    async def _fetch(self, url):
        self.starts.append((url, self._clock()))
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.in_flight -= 1
        return fetch.Page(url, url, 200, "")


class TestPoliteness(unittest.TestCase):
    def fetch_all(self, urls, *, concurrency=10, delay=1.0):
        clock = FakeClock()
        fetcher = Recording(concurrency, delay, clock=clock.clock, sleep=clock.sleep)

        async def go():
            await asyncio.gather(*(fetcher.fetch(u) for u in urls))
        asyncio.run(go())
        return fetcher, clock

    def test_requests_to_one_host_are_spaced_by_delay(self):
        fetcher, clock = self.fetch_all([f"https://award.test/{n}" for n in range(3)])
        self.assertEqual(clock.sleeps, [1.0, 1.0])
        self.assertEqual([t for _, t in fetcher.starts], [0.0, 1.0, 2.0])
        self.assertEqual([u for u, _ in fetcher.starts], [f"https://award.test/{n}" for n in range(3)])

    def test_different_hosts_do_not_wait_for_each_other(self):
        fetcher, clock = self.fetch_all(["https://award.test/1", "https://other.test/1", "https://www.award.test/2"])
        self.assertEqual(clock.sleeps, [1.0])   # www.award.test is the same host as award.test
        self.assertEqual(dict(fetcher.starts)["https://other.test/1"], 0.0)

    def test_zero_delay_never_sleeps(self):
        _, clock = self.fetch_all([f"https://award.test/{n}" for n in range(4)], delay=0)
        self.assertEqual(clock.sleeps, [])

    def test_concurrency_is_bounded(self):
        fetcher, _ = self.fetch_all([f"https://h{n}.test/" for n in range(8)], concurrency=3)
        self.assertEqual(fetcher.peak, 3)

    def test_real_clock_with_a_tiny_delay_keeps_spacing(self):
        fetcher = Recording(5, 0.05)

        async def go():
            await asyncio.gather(*(fetcher.fetch(f"https://award.test/{n}") for n in range(3)))
        asyncio.run(go())
        times = [t for _, t in fetcher.starts]
        self.assertGreaterEqual(times[1] - times[0], 0.045)
        self.assertGreaterEqual(times[2] - times[1], 0.045)


class FakeCrawler:
    """Stands in for crawl4ai's AsyncWebCrawler."""

    instances: list = []
    results: list = []

    def __init__(self, config=None):
        self.config = config
        self.start = AsyncMock()
        self.close = AsyncMock()
        self.arun = AsyncMock(side_effect=self._arun)
        FakeCrawler.instances.append(self)

    async def _arun(self, url, config):
        result = FakeCrawler.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def browser_result(html="<html></html>", status_code=200, redirected_url=None, success=True, error_message=""):
    return SimpleNamespace(html=html, status_code=status_code, redirected_url=redirected_url,
                           success=success, error_message=error_message)


class TestBrowserFetcher(unittest.TestCase):
    def setUp(self):
        FakeCrawler.instances = []
        FakeCrawler.results = []
        patcher = patch.object(fetch, "AsyncWebCrawler", FakeCrawler)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, *results, url="https://award.test/x"):
        FakeCrawler.results = list(results)

        async def go():
            async with BrowserFetcher(concurrency=2) as fetcher:
                return [await fetcher.fetch(url) for _ in results]
        return asyncio.run(go())

    def test_quiet_configs_and_page_timeout(self):
        self.fetch(browser_result())
        crawler, = FakeCrawler.instances
        self.assertIs(crawler.config.verbose, False)
        run_config = crawler.arun.call_args.kwargs["config"]
        self.assertIs(run_config.verbose, False)
        self.assertEqual(run_config.page_timeout, int(CRAWL_PAGE_TIMEOUT * 1000))
        self.assertEqual(crawler.arun.call_args.kwargs["url"], "https://award.test/x")

    def test_one_browser_started_once_and_closed(self):
        self.fetch(browser_result(), browser_result())
        crawler, = FakeCrawler.instances
        crawler.start.assert_awaited_once()
        crawler.close.assert_awaited_once()

    def test_redirected_url_is_the_final_url(self):
        page, = self.fetch(browser_result(html="<p>x</p>", redirected_url="https://award.test/moved"))
        self.assertEqual((page.final_url, page.html), ("https://award.test/moved", "<p>x</p>"))

    def test_no_redirect_keeps_the_requested_url(self):
        page, = self.fetch(browser_result())
        self.assertEqual(page.final_url, "https://award.test/x")

    def test_first_hop_301_is_not_a_failure(self):
        page, = self.fetch(browser_result(status_code=301, redirected_url="https://award.test/y"))
        self.assertEqual(page.status, 301)
        self.assertEqual(page.final_url, "https://award.test/y")

    def test_404_is_a_failure(self):
        with self.assertRaises(FetchError) as ctx:
            self.fetch(browser_result(status_code=404, success=False, error_message="gone"))
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (404, "HTTP 404"))

    def test_unsuccessful_load_is_a_failure_with_its_message(self):
        with self.assertRaisesRegex(FetchError, "net::ERR_X"):
            self.fetch(browser_result(status_code=None, success=False, error_message="net::ERR_X"))

    def test_browser_exception_becomes_fetch_error(self):
        with self.assertRaisesRegex(FetchError, "RuntimeError: boom"):
            self.fetch(RuntimeError("boom"))

    def test_browser_that_cannot_start_is_a_fetch_error_naming_the_fix(self):
        class Broken(FakeCrawler):
            def __init__(self, config=None):
                super().__init__(config)
                self.start = AsyncMock(side_effect=RuntimeError("Executable doesn't exist\nmore lines"))

        with patch.object(fetch, "AsyncWebCrawler", Broken), self.assertRaises(FetchError) as ctx:
            asyncio.run(BrowserFetcher().__aenter__())
        self.assertIn("Executable doesn't exist", ctx.exception.reason)
        self.assertIn("crawl4ai-setup", ctx.exception.reason)
        self.assertNotIn("more lines", ctx.exception.reason)

    def test_close_without_use_does_not_start_a_browser(self):
        asyncio.run(BrowserFetcher().close())
        self.assertEqual(FakeCrawler.instances, [])


class TestMakeFetcher(unittest.TestCase):
    def test_kinds(self):
        self.assertIsInstance(make_fetcher("requests", 3, 0.5), RequestsFetcher)
        self.assertIsInstance(make_fetcher("browser", 3, 0.5), BrowserFetcher)
        self.assertEqual(make_fetcher("requests", 3, 0.5).delay, 0.5)

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            make_fetcher("curl", 1, 0)


if __name__ == "__main__":
    unittest.main()
