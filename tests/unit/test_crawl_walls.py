"""Bot walls met in the live comparison of December 2026, and the extra try an isolated crawl gives
a homepage whose connection failed."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import browser, crawl, db
from tests.unit.test_crawl import FakeSite, _fake_result

# As stored by the crawler, with the site's own name replaced.
WALLS = {
    "Cloudflare": "![Icon for janedoe.example](https://janedoe.example/favicon.ico)\n# janedoe.example\n"
                  "## Performing security verification\nThis website uses a security service to protect against "
                  "malicious bots. This page is displayed while the website verifies you are not a bot.",
    "hosting company": "![Robot](https://captcha.host.example/robot-suspicion.svg)\n# janedoe.example\n"
                       "Checking the site connection security\nThis page requires cookies to be enabled in your "
                       "browser settings. Please check this setting and enable cookies (if disabled)",
    "loader": "Loader\nPlease wait while your request is being verified...",
}


class TestNewWalls(unittest.TestCase):
    def test_they_are_blocked_not_the_authors_page(self):
        for name, text in WALLS.items():
            with self.subTest(name):
                self.assertEqual(crawl.check_page(text, 200), "blocked")

    def test_a_real_page_that_mentions_one_is_kept(self):
        story = "The clerk said the form was slow because each request is being verified by hand. " * 20
        self.assertIsNone(crawl.check_page(story, 200))
        self.assertIsNone(crawl.check_page(WALLS["loader"] + " Write to jane@janedoe.example", 200))


class TestConnectionRetry(unittest.IsolatedAsyncioTestCase):
    URL = "https://a.example"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for p in (patch.object(db, "DB_PATH", Path(folder.name) / "x.db"),
                  patch.object(crawl, "CRAWL_RETRY_DELAY", 0), patch.object(crawl, "CRAWL_SECOND_PASS_PAUSE", 0)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(browser.reset)
        db.init_db()
        with db.get_conn() as conn:
            conn.execute("INSERT INTO authors (url, batch_id) VALUES (?, 1)", (self.URL,))

    async def go(self, first_error, *, isolated=True):
        site = FakeSite({self.URL: [_fake_result(success=False, error_message=first_error),
                                    _fake_result(), _fake_result()]})

        class Ctx:
            def __init__(self, **_):
                pass

            async def __aenter__(self):
                return site

            async def __aexit__(self, *_):
                return False
        if isolated:
            browser.isolate("http://127.0.0.1:9")
        with patch.object(crawl, "AsyncWebCrawler", Ctx):
            await crawl.crawl()
        with db.get_conn() as conn:
            row = conn.execute("SELECT crawl_status, crawl_error FROM authors").fetchone()
        return len(site.called_urls), row["crawl_status"]

    async def test_a_dropped_connection_gets_one_more_try(self):
        for error in ("SOCKET_NOT_CONNECTED", "CONNECTION_CLOSED", "CONNECTION_RESET", "TUNNEL_CONNECTION_FAILED"):
            with self.subTest(error):
                with db.get_conn() as conn:
                    conn.execute("UPDATE authors SET crawl_status = 'pending'")
                self.assertEqual(await self.go(f"net::ERR_{error} at {self.URL}"), (2, "crawled"))

    async def test_a_name_that_does_not_exist_does_not(self):
        self.assertEqual(await self.go("net::ERR_NAME_NOT_RESOLVED"), (1, "failed"))

    async def test_the_desktop_and_the_terminal_are_as_before(self):
        self.assertEqual(await self.go("net::ERR_SOCKET_NOT_CONNECTED", isolated=False), (1, "failed"))
