import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from author_crawler import db
from author_crawler import crawl

TEST_URL = "https://example.com"
FAKE_MARKDOWN = "Contact me at test@example.com or use my contact form."
PROSE = "I write novels about the sea and the people who live beside it. " * 3
WALL = "# Checking your browser\nThis will only take a few seconds..."

# What WordPress.com shows after the first wall. We stop here.
CAPTCHA = "# Confirm you are human\nWe need to check you're not a robot before you can enter this site. I am human"


def _fake_result(markdown=FAKE_MARKDOWN, links=None, status_code=200, redirected_url=None,
                 success=True, error_message=""):
    """Build a SimpleNamespace that matches crawl4ai's CrawlResult shape."""
    return SimpleNamespace(
        success=success,
        markdown=markdown,
        links={"internal": [{"href": h, "text": ""} for h in links or []], "external": []},
        status_code=status_code,
        redirected_url=redirected_url,
        error_message=error_message,
    )


class FakeSite:
    """Serves `pages`: url -> result, exception, or a list of them (one per visit)."""

    def __init__(self, pages=None):
        self.pages = pages or {}
        self.called_urls: list[str] = []
        self.delays: list[float] = []
        self.browsers: list = []
        self.configs: list = []

    async def arun(self, url, config=None):
        self.called_urls.append(url)
        self.delays.append(config.delay_before_return_html)
        self.configs.append(config)
        page = self.pages.get(url, _fake_result())
        if isinstance(page, list):
            page = page.pop(0)
        if isinstance(page, Exception):
            raise page
        return page


def _make_crawler_ctx(crawler_instance):
    """Wrap a crawler in a fake async context manager. Notes each browser's config."""
    class FakeCtx:
        def __init__(self, config=None):
            crawler_instance.browsers.append(config)

        async def __aenter__(self):
            return crawler_instance

        async def __aexit__(self, *_):
            return False

    return FakeCtx


class TestContactLinks(unittest.TestCase):
    """Unit tests for the pure _contact_links helper."""

    def _result(self, links):
        return SimpleNamespace(links={"internal": links, "external": []})

    def test_returns_keyword_matched_links(self):
        # Only CRAWL_KEYWORDS ("contact", "email") are matched — "about" is not
        result = self._result([
            {"href": "https://example.com/contact", "text": "Contact Us"},
            {"href": "https://example.com/email-me", "text": "Drop me a line"},
            {"href": "https://example.com/about", "text": "About"},
            {"href": "https://example.com/blog", "text": "Blog"},
        ])
        links = crawl._contact_links(result, "https://example.com", limit=10)
        self.assertIn("https://example.com/contact", links)
        self.assertIn("https://example.com/email-me", links)
        self.assertNotIn("https://example.com/about", links)
        self.assertNotIn("https://example.com/blog", links)

    def test_filters_external_links(self):
        result = self._result([
            {"href": "https://other.com/contact", "text": "Contact"},
        ])
        links = crawl._contact_links(result, "https://example.com", limit=10)
        self.assertEqual(links, [])

    def test_deduplicates(self):
        result = self._result([
            {"href": "https://example.com/contact", "text": "Contact"},
            {"href": "https://example.com/contact", "text": "Contact"},
        ])
        links = crawl._contact_links(result, "https://example.com", limit=10)
        self.assertEqual(links.count("https://example.com/contact"), 1)

    def test_respects_limit(self):
        result = self._result([
            {"href": f"https://example.com/contact-{i}", "text": "Contact"}
            for i in range(10)
        ])
        links = crawl._contact_links(result, "https://example.com", limit=3)
        self.assertEqual(len(links), 3)

    def test_matches_on_link_text(self):
        result = self._result([
            {"href": "https://example.com/reach-us", "text": "Email us"},
        ])
        links = crawl._contact_links(result, "https://example.com", limit=10)
        # "email" appears in text → should be included
        self.assertIn("https://example.com/reach-us", links)

    def test_skips_base_url_itself(self):
        result = self._result([
            {"href": "https://example.com/", "text": "Contact home"},
        ])
        links = crawl._contact_links(result, "https://example.com/", limit=10)
        self.assertEqual(links, [])

    def test_www_is_the_same_site(self):
        for base, href in (("https://example.com", "https://www.example.com/contact"),
                           ("https://www.example.com", "https://example.com/contact"),
                           ("https://Example.com", "https://example.com/contact")):
            with self.subTest(base=base):
                result = self._result([{"href": href, "text": "Contact"}])
                self.assertEqual(crawl._contact_links(result, base, limit=10), [href])

    def test_www_and_bare_links_count_once(self):
        result = self._result([
            {"href": "https://example.com/contact", "text": ""},
            {"href": "https://www.example.com/contact/", "text": ""},
            {"href": "https://www.example.com/", "text": "Contact home"},
        ])
        self.assertEqual(crawl._contact_links(result, "https://example.com", limit=10),
                         ["https://example.com/contact"])

    def test_lookalike_hosts_are_other_sites(self):
        result = self._result([
            {"href": "https://notexample.com/contact", "text": ""},
            {"href": "https://shop.example.com/contact", "text": ""},
        ])
        self.assertEqual(crawl._contact_links(result, "https://example.com", limit=10), [])


class TestCheckPage(unittest.TestCase):
    def test_verdicts(self):
        wix = "[ ![](https://static.parastorage.com/services/wix-public/1.7/images/error-pages/logo.png) ] " * 5
        cases = [
            (None, PROSE, 200),
            (None, PROSE, None),
            (None, PROSE, 301),
            ("blank", "", 200),
            ("blank", "  \n ", 200),
            ("blocked", WALL, 200),
            ("blocked", WALL, 503),
            ("blocked", PROSE, 403),
            ("error_page", wix, 200),
            ("error_page", PROSE, 404),
            ("parked", "Squarespace - Website Expired. This account has expired. Please log in.", 200),
            ("parked", "# This domain isn't connected to a site\nIf this domain is yours, go to Domains.", 200),
            ("parked", "# This domain isn\u2019t connected to a site\nIf this domain is yours, go to Domains.", 200),
            ("blocked", CAPTCHA, 200),
            ("blocked", CAPTCHA.replace("'", "\u2019"), 200),
            # An image name is not an address, but may sit next to one.
            ("error_page", PROSE + "![](https://a.test/logo@2x.png)", 404),
            (None, PROSE + "![](https://a.test/logo@2x.png) jane@janedoe.test", 404),
            # A short contact page is real if it has an address on it.
            (None, "jane@janedoe.test", 200),
            (None, "Write to jane@janedoe.test", 404),
            # The same phrases inside a full page are ordinary text.
            (None, PROSE * 8 + "Checking your browser", 200),
            (None, PROSE * 8 + "Buy this domain", 200),
            (None, "My new novel is coming soon! Sign up and I will let you know the day.", 200),
        ]
        for expected, markdown, status in cases:
            with self.subTest(markdown=markdown[:40], status=status):
                self.assertEqual(crawl.check_page(markdown, status), expected)


CONTACT = "https://example.com/contact"


class _CrawlCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.object(db, "DB_PATH", Path(self._tmp.name) / "test.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        pause = patch.object(crawl, "CRAWL_SECOND_PASS_PAUSE", 0)
        pause.start()
        self.addCleanup(pause.stop)
        db.init_db()

    def _insert(self, url=TEST_URL, **columns):
        row = {"url": url, **columns}
        with db.get_conn() as conn:
            conn.execute(
                f"INSERT INTO authors ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                tuple(row.values()),
            )

    def _row(self, url=TEST_URL):
        with db.get_conn() as conn:
            return dict(conn.execute("SELECT * FROM authors WHERE url = ?", (url,)).fetchone())

    def _run(self, site, stage=None):
        with patch.object(crawl, "AsyncWebCrawler", _make_crawler_ctx(site)):
            return asyncio.run((stage or crawl.crawl)())


class TestCrawl(_CrawlCase):
    def test_stores_each_page_under_its_url(self):
        self._insert()
        site = FakeSite({
            TEST_URL: _fake_result("Home page. " + PROSE, [CONTACT, "https://example.com/blog"]),
            CONTACT: _fake_result("Contact page. " + PROSE),
        })
        self.assertEqual(self._run(site), 0)
        row = self._row()
        self.assertEqual((row["crawl_status"], row["crawl_error"]), ("crawled", None))
        self.assertEqual(site.called_urls, [TEST_URL, CONTACT])
        self.assertIn(f"<!-- page: {TEST_URL} -->\nHome page.", row["markdown"])
        self.assertIn(f"<!-- page: {CONTACT} -->\nContact page.", row["markdown"])

    def test_follows_contact_links_on_the_redirected_host(self):
        self._insert()
        contact = "https://www.janedoe.test/contact"
        site = FakeSite({
            TEST_URL: _fake_result(PROSE, [contact], 301, "https://www.janedoe.test/"),
            contact: _fake_result("Contact page. " + PROSE),
        })
        self._run(site)
        self.assertIn("Contact page.", self._row()["markdown"])

    def test_waits_and_retries_a_bot_wall_once(self):
        self._insert()
        site = FakeSite({TEST_URL: [_fake_result(WALL), _fake_result(PROSE)]})
        self._run(site)
        row = self._row()
        self.assertEqual(row["crawl_status"], "crawled")
        self.assertIn(PROSE.strip(), row["markdown"])
        self.assertNotIn("Checking your browser", row["markdown"])
        self.assertEqual(len(site.delays), 2)
        self.assertGreaterEqual(site.delays[1], 5)
        self.assertLess(site.delays[0], 1)

    def test_gives_up_at_a_captcha(self):
        self._insert()
        site = FakeSite({TEST_URL: [_fake_result(WALL)] + [_fake_result(CAPTCHA)] * 9})
        self.assertEqual(self._run(site), 1)
        self.assertEqual(self._row()["crawl_error"], f"blocked: {TEST_URL}")
        self.assertEqual(len(site.called_urls), 4)  # two tries in each pass, then no more

    def test_junk_homepage_fails_with_the_reason(self):
        cases = {
            "blocked": _fake_result(WALL),
            "blank": _fake_result(""),
            "error_page": _fake_result(PROSE, status_code=404),
        }
        for kind, page in cases.items():
            with self.subTest(kind):
                url = f"https://{kind.replace('_', '')}.test"
                self._insert(url)
                self.assertEqual(self._run(FakeSite({url: [page, page]})), 1)
                row = self._row(url)
                self.assertEqual(row["crawl_status"], "failed")
                self.assertTrue(row["crawl_error"].startswith(f"{kind}: "), row["crawl_error"])
                self.assertIsNone(row["markdown"])

    def test_error_pages_are_not_retried(self):
        self._insert()
        site = FakeSite({TEST_URL: _fake_result(PROSE, status_code=404)})
        self._run(site)
        self.assertEqual(len(site.called_urls), 1)

    def test_unreachable_site_keeps_the_network_error(self):
        long = "Unexpected error in _crawl_web\nPage.goto: net::ERR_NAME_NOT_RESOLVED at https://x\nCall log"
        for n, page in enumerate((RuntimeError(long), _fake_result(None, success=False, error_message=long))):
            with self.subTest(n):
                url = f"https://dead{n}.test"
                self._insert(url)
                self._run(FakeSite({url: page}))
                error = self._row(url)["crawl_error"]
                self.assertTrue(error.startswith("unreachable: "), error)
                self.assertIn("ERR_NAME_NOT_RESOLVED", error)
                self.assertNotIn("\n", error)

    def test_unreachable_reason_is_the_real_one(self):
        error = ("Unexpected error in _crawl_web at line 558 in wrap_api_call (../../../Library/Frameworks/x.py):\n"
                 "Error: Page.content: Target closed\n\nCode context:\n 553  ...")
        self._insert()
        self._run(FakeSite({TEST_URL: RuntimeError(error)}))
        self.assertEqual(self._row()["crawl_error"], f"unreachable: Page.content: Target closed: {TEST_URL}")

    def test_a_bad_contact_page_does_not_lose_the_site(self):
        problems = {
            "blocked": [_fake_result(WALL), _fake_result(WALL)],
            "unreachable": RuntimeError("boom"),
        }
        for kind, page in problems.items():
            with self.subTest(kind):
                url = f"https://{kind}.test"
                contact = url + "/contact"
                self._insert(url)
                self.assertEqual(self._run(FakeSite({url: _fake_result(PROSE, [contact]), contact: page})), 0)
                row = self._row(url)
                self.assertEqual(row["crawl_status"], "crawled")
                self.assertTrue(row["crawl_error"].startswith(f"{kind}: "))
                self.assertIn(contact, row["crawl_error"])
                self.assertNotIn("Checking your browser", row["markdown"])
                self.assertNotIn(contact + " -->", row["markdown"])

    def test_contact_link_that_redirects_home_is_not_stored_twice(self):
        self._insert()
        site = FakeSite({
            TEST_URL: _fake_result(PROSE, [CONTACT]),
            CONTACT: _fake_result(PROSE, redirected_url="https://www.example.com/"),
        })
        self._run(site)
        self.assertEqual(self._row()["markdown"].count("<!-- page:"), 1)

    def test_recrawled_site_is_analyzed_again_and_keeps_results_until_then(self):
        self._insert(analyze_status="done", analyze_error="old", author_emails="jane@janedoe.test", rescanned=1)
        self._run(FakeSite())
        row = self._row()
        self.assertEqual(row["analyze_status"], "pending")
        self.assertIsNone(row["analyze_error"])
        self.assertEqual(row["rescanned"], 0)
        self.assertEqual(row["author_emails"], "jane@janedoe.test")

    def test_failed_recrawl_keeps_old_text_and_results(self):
        self._insert(markdown="old text", author_emails="jane@janedoe.test")
        self._run(FakeSite({TEST_URL: RuntimeError("down")}))
        row = self._row()
        self.assertEqual((row["markdown"], row["author_emails"]), ("old text", "jane@janedoe.test"))

    def test_only_takes_pending_rows(self):
        self._insert(crawl_status="crawled")
        site = FakeSite()
        self.assertEqual(self._run(site), 0)
        self.assertEqual(site.called_urls, [])

    def test_interrupt_survives_a_failing_browser_close(self):
        class ClosingFails:
            def __init__(self, config=None):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                raise RuntimeError("Browser.close: Connection closed")

            async def arun(self, url, config=None):
                await asyncio.sleep(10)

        async def interrupt():
            task = asyncio.create_task(crawl.crawl())
            await asyncio.sleep(0.05)
            task.cancel()
            await task

        self._insert()
        with patch.object(crawl, "AsyncWebCrawler", ClosingFails), \
             self.assertRaises(asyncio.CancelledError):
            asyncio.run(interrupt())


class TestTimeLimits(_CrawlCase):
    LINKS = [f"{TEST_URL}/contact-{n}" for n in range(3)]

    def _site(self, seconds_per_page):
        """A site where every page load moves the clock on."""
        case = self
        self.now = 1000.0

        class SlowSite(FakeSite):
            async def arun(self, url, config=None):
                case.now += seconds_per_page
                return await super().arun(url, config)

        return SlowSite({TEST_URL: _fake_result("Home page. " + PROSE, self.LINKS),
                         **{u: _fake_result("Contact page. " + PROSE) for u in self.LINKS}})

    def _run_timed(self, site):
        with patch.object(crawl.time, "monotonic", lambda: self.now):
            return self._run(site)

    def test_slow_site_keeps_what_was_read(self):
        self._insert()
        site = self._site(crawl.CRAWL_SITE_BUDGET / 2 + 1)
        self.assertEqual(self._run_timed(site), 0)
        row = self._row()
        self.assertEqual(site.called_urls, [TEST_URL, self.LINKS[0]])
        self.assertEqual(row["markdown"].count("<!-- page:"), 2)
        self.assertEqual(row["crawl_error"], "; ".join(f"out of time: {u}" for u in self.LINKS[1:]))

    def test_waiting_in_the_queue_does_not_count(self):
        for n in range(4):
            self._insert(f"https://queued{n}.test", crawl_status="pending")
        self._insert()
        site = self._site(crawl.CRAWL_SITE_BUDGET / 5)
        with patch.object(crawl, "CRAWL_CONCURRENCY", 1):
            self._run_timed(site)
        self.assertIsNone(self._row()["crawl_error"])

    def test_second_pass_has_the_same_limit(self):
        blocked = "; ".join(f"blocked: {u}" for u in self.LINKS)
        site = self._site(crawl.CRAWL_SITE_BUDGET + 1)
        with patch.object(crawl.time, "monotonic", lambda: self.now):
            _, markdown, note = asyncio.run(crawl._second_look(
                site, (TEST_URL, f"<!-- page: {TEST_URL} -->\n{PROSE}", blocked),
                crawl.CrawlerRunConfig(), asyncio.Semaphore(1)))
        self.assertEqual(site.called_urls, self.LINKS[:1])
        self.assertIn("Contact page.", markdown)
        self.assertEqual(note, "; ".join(f"blocked: {u}" for u in self.LINKS[1:]))

    def test_every_load_is_quiet_and_has_the_page_timeout(self):
        self._insert()
        site = FakeSite({TEST_URL: _fake_result(WALL)})  # covers the retry and the second pass too
        self._run(site)
        self.assertEqual(len(site.configs), 4)
        self.assertEqual({c.page_timeout for c in site.configs}, {crawl.CRAWL_PAGE_TIMEOUT * 1000})
        self.assertFalse(any(c.verbose for c in site.configs + site.browsers))

    def test_logs_one_line_per_site(self):
        self._insert()
        self._insert("https://dead.test")
        with self.assertLogs("author_crawler.crawl", "INFO") as logs:
            self._run(FakeSite({"https://dead.test": RuntimeError("net::ERR_NAME_NOT_RESOLVED")}))
        lines = [r.getMessage() for r in logs.records]
        self.assertEqual(len(lines), 2)
        self.assertTrue(any(TEST_URL in m and "1 page" in m for m in lines), lines)
        self.assertTrue(any("dead.test" in m and "ERR_NAME_NOT_RESOLVED" in m for m in lines), lines)


class TestSecondPass(_CrawlCase):
    EMAIL = f"{TEST_URL}/email"

    def test_only_blocked_sites_get_one(self):
        self._insert()
        for n, page in enumerate((_fake_result(""), _fake_result(PROSE, status_code=404), RuntimeError("down"))):
            self._insert(f"https://bad{n}.test")
            site = FakeSite({f"https://bad{n}.test": [page, page]})
            self._run(site)
            self.assertEqual(len(site.browsers), 1)

    def test_uses_the_browsers_own_identity(self):
        self._insert()
        site = FakeSite({TEST_URL: [_fake_result(WALL)] * 2 + [_fake_result(PROSE)]})
        self._run(site)
        first, second = site.browsers
        self.assertTrue(first.user_agent)
        self.assertIsNone(second.user_agent)
        self.assertNotIn("sec-ch-ua", second.headers)
        self.assertFalse(second.enable_stealth)

    def test_blocked_homepage_is_crawled_in_full(self):
        self._insert()
        site = FakeSite({
            TEST_URL: [_fake_result(WALL)] * 2 + [_fake_result(PROSE, [CONTACT])],
            CONTACT: _fake_result("Contact page. " + PROSE),
        })
        self.assertEqual(self._run(site), 0)  # the only site succeeded after all
        row = self._row()
        self.assertEqual((row["crawl_status"], row["crawl_error"]), ("crawled", None))
        self.assertIn("Contact page.", row["markdown"])

    def test_blocked_contact_page_is_added_without_reloading_the_rest(self):
        self._insert()
        site = FakeSite({
            TEST_URL: _fake_result("Home page. " + PROSE, [CONTACT, self.EMAIL]),
            CONTACT: [_fake_result(WALL)] * 2 + [_fake_result("Contact page. " + PROSE)],
            self.EMAIL: RuntimeError("boom"),
        })
        self._run(site)
        row = self._row()
        self.assertEqual(site.called_urls.count(TEST_URL), 1)
        self.assertEqual(site.called_urls.count(self.EMAIL), 1)
        self.assertIn("Home page.", row["markdown"])
        self.assertIn(f"<!-- page: {CONTACT} -->\nContact page.", row["markdown"])
        self.assertTrue(row["crawl_error"].startswith("unreachable: "), row["crawl_error"])
        self.assertNotIn("blocked", row["crawl_error"])
        self.assertEqual((row["analyze_status"], row["rescanned"]), ("pending", 0))

    def test_two_blocked_links_to_the_same_page(self):
        twin = CONTACT + "/"
        note = f"blocked: {CONTACT}; blocked: {twin}"
        site = FakeSite({CONTACT: _fake_result("Contact page. " + PROSE), twin: _fake_result("Contact page. " + PROSE)})
        home = f"<!-- page: {TEST_URL} -->\n{PROSE}"
        _, markdown, left = asyncio.run(crawl._second_look(
            site, (TEST_URL, home, note), crawl.CrawlerRunConfig(), asyncio.Semaphore(1)))
        self.assertIsNone(left)
        self.assertEqual(markdown.count("Contact page."), 1)

    def test_still_blocked_changes_nothing(self):
        self._insert()
        site = FakeSite({TEST_URL: _fake_result(PROSE, [CONTACT]), CONTACT: _fake_result(WALL)})
        self.assertEqual(self._run(site), 0)
        row = self._row()
        self.assertEqual(row["crawl_error"], f"blocked: {CONTACT}")
        self.assertEqual(row["markdown"].count("<!-- page:"), 1)

    def test_one_site_at_a_time_with_a_pause_before_each(self):
        events = []
        real_sleep = asyncio.sleep

        class Slow(FakeSite):
            async def arun(self, url, config=None):
                if len(self.browsers) == 2:
                    events.append(("start", url))
                    await real_sleep(0.01)
                    events.append(("end", url))
                return _fake_result(CAPTCHA)

        async def note_sleep(seconds):
            events.append(("pause", seconds))
            await real_sleep(0)

        for n in range(3):
            self._insert(f"https://walled{n}.test")
        with patch.object(crawl, "CRAWL_SECOND_PASS_PAUSE", 5), patch.object(crawl.asyncio, "sleep", note_sleep):
            self._run(Slow())
        kinds = [kind for kind, _ in events]
        self.assertEqual(kinds, ["pause", "start", "end", "start", "end"] * 3)
        self.assertEqual({s for kind, s in events if kind == "pause"}, {5})

    def test_a_crash_keeps_the_first_pass(self):
        self._insert()
        self._insert("https://good.test")
        site = FakeSite({TEST_URL: _fake_result(WALL), "https://good.test": _fake_result(PROSE)})
        with patch.object(crawl, "_own_identity", side_effect=RuntimeError("no browser")):
            self.assertEqual(self._run(site), 0)
        self.assertEqual(self._row("https://good.test")["crawl_status"], "crawled")
        self.assertEqual(self._row()["crawl_error"], f"blocked: {TEST_URL}")


class TestRescan(_CrawlCase):
    HOME = f"<!-- page: {TEST_URL}/ -->\n{PROSE} [Say hello]({TEST_URL}/hello)"
    HELLO = f"{TEST_URL}/hello"

    def _candidate(self, **columns):
        self._insert(**{
            "crawl_status": "crawled", "analyze_status": "done", "markdown": self.HOME,
            "author_emails": "", "rep_emails": "", "check_emails": "", "contact_links": "",
            "page_status": "contact_page_missing", "contact_page_url": self.HELLO, **columns,
        })

    def _rescan(self, pages=None):
        site = FakeSite(pages)
        return self._run(site, crawl.rescan), site

    def test_adds_the_page_and_asks_for_a_new_analysis(self):
        self._candidate()
        gained, site = self._rescan({self.HELLO: _fake_result("Write to jane@janedoe.test")})
        row = self._row()
        self.assertEqual((gained, site.called_urls), (1, [self.HELLO]))
        self.assertTrue(row["markdown"].startswith(self.HOME))
        self.assertIn(f"<!-- page: {self.HELLO} -->\nWrite to jane@janedoe.test", row["markdown"])
        self.assertEqual((row["analyze_status"], row["rescanned"]), ("pending", 1))

    def test_bad_page_changes_nothing_but_the_note(self):
        self._candidate()
        gained, _ = self._rescan({self.HELLO: RuntimeError("boom")})
        row = self._row()
        self.assertEqual(gained, 0)
        self.assertEqual((row["markdown"], row["analyze_status"], row["rescanned"]), (self.HOME, "done", 1))
        self.assertIn("unreachable: ", row["crawl_error"])

    def test_a_page_that_loads_this_time_is_no_longer_a_problem(self):
        page = {self.HELLO: _fake_result("Write to jane@janedoe.test")}
        self._candidate(crawl_error=f"unreachable: timeout: {self.HELLO}/")
        self._rescan(page)
        self.assertIsNone(self._row()["crawl_error"])

    def test_other_problems_stay_noted(self):
        other = f"unreachable: timeout: {TEST_URL}/email"
        self._candidate(crawl_error=f"{other}; blank: {self.HELLO}")
        self._rescan({self.HELLO: _fake_result("Write to jane@janedoe.test")})
        self.assertEqual(self._row()["crawl_error"], other)

    def test_leaves_a_page_that_is_still_blocked_alone(self):
        self._candidate(crawl_error=f"blocked: {self.HELLO}/")
        self.assertEqual(self._rescan()[1].called_urls, [])

    def test_happens_once(self):
        self._candidate(rescanned=1)
        self.assertEqual(self._rescan()[1].called_urls, [])

    def test_skips_sites_that_do_not_need_it(self):
        cases = {
            "a": {"author_emails": "jane@janedoe.test"}, "b": {"rep_emails": "sam@agency.test"},
            "c": {"check_emails": "x@y.test"}, "d": {"page_status": "ok"},
            "e": {"contact_page_url": ""}, "f": {"analyze_status": "failed"},
            "g": {"analyze_status": "pending"}, "h": {"crawl_status": "failed"},
        }
        for name, columns in cases.items():
            self._candidate(url=f"https://example.com/{name}", **columns)
        self.assertEqual(self._rescan()[1].called_urls, [])

    def test_never_fetches_a_url_the_model_should_not_have_given(self):
        # The page text is untrusted, so the URL is too.
        for n, url in enumerate((
            "https://evil.test/contact",                  # another site
            "https://example.com.evil.test/contact",
            "https://example.com@evil.test/",
            "file:///etc/passwd",
            "javascript:alert(1)",
            f"{TEST_URL}/invented",                       # not in the text
            f"{TEST_URL}/",                               # already read
            "https://www.example.com",
        )):
            text = self.HOME if "invented" in url else f"{self.HOME} [x]({url})"
            self._candidate(url=f"https://example.com/{n}", contact_page_url=url, markdown=text)
        gained, site = self._rescan()
        self.assertEqual((gained, site.called_urls), (0, []))

    def test_redirect_to_another_site_is_not_stored(self):
        self._candidate()
        gained, _ = self._rescan({self.HELLO: _fake_result(PROSE, redirected_url="https://forms.test/x")})
        row = self._row()
        self.assertEqual((gained, row["markdown"], row["analyze_status"]), (0, self.HOME, "done"))
        self.assertEqual(row["rescanned"], 1)

    def test_same_site_includes_where_the_homepage_redirected(self):
        hello = "https://newname.test/hello"
        self._candidate(
            markdown=f"<!-- page: https://www.newname.test/ -->\n{PROSE} [hi]({hello})",
            contact_page_url=hello,
        )
        self.assertEqual(self._rescan()[0], 1)


class TestProgressAndScope(_CrawlCase):
    def test_crawl_reports_progress_and_only_takes_its_batch(self):
        self._insert("https://a.test/", batch_id=1)
        self._insert("https://b.test/", batch_id=1)
        self._insert("https://other.test/", batch_id=2)
        calls = []
        site = FakeSite()
        with patch.object(crawl, "AsyncWebCrawler", _make_crawler_ctx(site)):
            asyncio.run(crawl.crawl(on_progress=lambda *a: calls.append(a), batch_id=1))
        self.assertEqual(calls, [("crawl", 0, 2), ("crawl", 1, 2), ("crawl", 2, 2)])
        self.assertEqual(self._row("https://other.test/")["crawl_status"], "pending")
        self.assertEqual(self._row("https://a.test/")["crawl_status"], "crawled")

    def test_rescan_reports_progress_and_only_takes_its_batch(self):
        home = TestRescan.HOME
        for url, batch in (("https://a.test/", 1), ("https://b.test/", 2)):
            self._insert(url, crawl_status="crawled", analyze_status="done", markdown=home, batch_id=batch,
                         author_emails="", rep_emails="", check_emails="", contact_links="",
                         page_status="contact_page_missing", contact_page_url=TestRescan.HELLO)
        calls = []
        with patch.object(crawl, "AsyncWebCrawler", _make_crawler_ctx(FakeSite())):
            asyncio.run(crawl.rescan(on_progress=lambda *a: calls.append(a), batch_id=1))
        self.assertEqual(calls, [("rescan", 0, 1), ("rescan", 1, 1)])
        self.assertEqual(self._row("https://b.test/")["rescanned"], 0)


class TestCheckBrowser(unittest.TestCase):
    def _check(self, error=None):
        class Ctx:
            def __init__(self, config=None):
                pass

            async def __aenter__(self):
                if error:
                    raise error

            async def __aexit__(self, *_):
                return False

        with patch.object(crawl, "AsyncWebCrawler", Ctx):
            return asyncio.run(crawl.check_browser())

    def test_ok(self):
        self.assertIsNone(self._check())

    def test_missing_browser_says_how_to_install(self):
        self.assertIn("crawl4ai-setup", self._check(Exception("Executable doesn't exist at /x")))


if __name__ == "__main__":
    unittest.main()
