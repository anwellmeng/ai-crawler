"""The built page in real browsers against the real service and a real Postgres. Containers are played by
hand, so nothing is visited and nobody is charged. Skipped without TEST_DATABASE_URL or without the built
page (`npm ci --ignore-scripts && npm run build` in webui/), and for each browser that isn't installed."""

import re
import socket
import threading
import time
import unittest
from pathlib import Path

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
uvicorn = pytest.importorskip("uvicorn")
from playwright.sync_api import Error, expect, sync_playwright  # noqa: E402

from author_crawler.web import api, auth  # noqa: E402
from tests.unit.test_web_screens import ScreensBase, csv, xlsx  # noqa: E402

SECRET = "c" * 40
AXE = Path(__file__).resolve().parents[2] / "webui" / "node_modules" / "axe-core" / "axe.min.js"      # npm ci puts it there
CHROMIUM_FALLBACK = "/opt/pw-browsers/chromium"      # as tests/ui/harness.py
expect.set_options(timeout=12_000)      # the page asks for news every 5 seconds


def under_its_real_name(app):
    """The session cookie is for https only, which a test server isn't, so the browser holds it as
    "test-session"."""
    async def wrapped(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "headers": [(k, v.replace(b"test-session=", b"__Host-session=") if k == b"cookie" else v) for k, v in scope["headers"]]}
        await app(scope, receive, send)
    return wrapped


@unittest.skipUnless((api.APP / "index.html").is_file(), "the page isn't built")
class PageBase(ScreensBase):
    engine = "chromium"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        try:
            cls.browser = getattr(playwright, cls.engine).launch(timeout=20_000)
        except Error:
            try:      # Playwright's own Chromium can't be downloaded everywhere; the desktop UI tests' fallback
                if cls.engine != "chromium":
                    raise
                cls.browser = playwright.chromium.launch(timeout=20_000, executable_path=CHROMIUM_FALLBACK)
            except Error:
                raise unittest.SkipTest(f"{cls.engine} isn't installed or doesn't open here") from None
        cls.addClassCleanup(cls.browser.close)

    export_key = None

    def setUp(self):
        super().setUp()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.address = f"http://127.0.0.1:{port}"
        app = api.create_app(store=self.store, google=None, keys=None, cookie_secret=SECRET, base_url=self.address, jobs=self.jobs,
                             export_key=self.export_key)
        server = uvicorn.Server(uvicorn.Config(under_its_real_name(app), host="127.0.0.1", port=port, log_level="critical", access_log=False))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.02)

        def stop():
            server.should_exit = True
            thread.join(10)
        self.addCleanup(stop)
        self.trouble = []

    def visit(self, user, hash="", **options):
        """A browser of its own, signed in as this person."""
        token = auth.new_token()
        with self.owner() as conn:
            conn.execute("INSERT INTO app.sessions (token_hash, owner_id, expires_at) VALUES (%s, %s, now() + interval '1 day')", (auth.token_hash(token), user))
        cookie = auth.session_cookie(SECRET, token)
        context = self.browser.new_context(viewport={"width": 1000, "height": 700}, **options)
        self.addCleanup(context.close)
        context.add_cookies([{"name": "test-session", "value": cookie, "url": self.address}])
        return self.tab(context, hash)

    def tab(self, context, hash=""):
        page = context.new_page()
        page.set_default_timeout(10_000)
        page.on("console", lambda m: self.trouble.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: self.trouble.append(str(e)))
        page.goto(self.address + "/" + hash)
        if self.engine == "chromium":      # wherever the test leaves the page
            self.addCleanup(lambda: page.is_closed() or self.looks_right(page, "at the end"))
        return page

    def looks_right(self, page, where=""):
        """Nothing wider than the window, and what axe can judge by itself: contrast, names of
        controls, labels, order of headings, sizes of targets."""
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), page.viewport_size["width"], where)
        if not page.evaluate("typeof axe === 'object'"):
            page.evaluate(AXE.read_text() + "; null")
        found = page.evaluate("""async () => (await axe.run(document, {resultTypes: ["violations"],
            runOnly: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"]})).violations.map(v => ({
                rule: v.id, help: v.help, nodes: v.nodes.map(n => n.target.join(" ") + ": " + (n.any[0] || n.all[0] || n.none[0] || {}).message)}))""")
        self.assertEqual([], [f"{v['rule']} ({v['help']}): {n}" for v in found for n in v["nodes"][:4]], where or page.url.split("/")[-1])

    def choose(self, page, data, name="authors.csv"):
        page.locator("input[type=file]").set_input_files({"name": name, "mimeType": "application/octet-stream", "buffer": data})
        page.get_by_role("heading", name="Check your list").wait_for()

    def play(self, n):
        self.container(*self.containers.launched[n][:3])


class TestChromium(PageBase):
    def test_from_a_file_to_the_results(self):
        page = self.visit(self.ann)
        self.choose(page, csv("a", "b", "a", extra="nonsense\n"), "Spring winners.csv")
        expect(page.get_by_text("2 unique websites")).to_be_visible()
        expect(page.get_by_text("1 repeated link was combined")).to_be_visible()
        expect(page.get_by_text("There isn't enough past usage to estimate")).to_be_visible()
        page.get_by_role("button", name="Find contacts").dblclick()
        strip = page.get_by_label("Your searches")
        expect(page.get_by_role("heading", name="Starting…")).to_be_visible()      # what the owner asked for
        expect(strip.get_by_text("This usually takes one to two minutes.")).to_be_visible()
        self.assertEqual(len(self.rows(self.ann, "SELECT 1 FROM app.runs")), 1)
        claim = self.jobs.claim(*self.containers.launched[0][1:3])
        expect(page.get_by_role("heading", name="Visiting websites")).to_be_visible()
        self.do(*self.containers.launched[0][1:3], claim)
        self.jobs.finish(*self.containers.launched[0][1:3], claim["generation"], "done")
        expect(page.get_by_role("heading", name="Starting the next step: asking Claude…")).to_be_visible()
        self.play(1)
        expect(strip.get_by_text("Search finished")).to_be_visible()
        strip.get_by_role("link", name="View results").click()
        expect(page.get_by_text("me@a.example")).to_be_visible()
        expect(page.get_by_text("2 addresses")).to_be_visible()
        self.assertEqual(self.trouble, [])      # nothing broke, and the content policy refused nothing

    def test_closing_the_browser_changes_nothing(self):
        page = self.visit(self.ann)
        self.choose(page, xlsx([["name", "website"], ["Ann", "https://c.example"]]), "list.xlsx")
        page.get_by_role("button", name="Find contacts").click()
        page.get_by_role("heading", name="Starting…").wait_for()
        page.context.close()
        self.settle()
        page = self.visit(self.ann)
        row = page.get_by_role("listitem").filter(has_text="list.xlsx")
        expect(row.get_by_text("Finished")).to_be_visible()
        row.get_by_role("link", name="View results").click()
        expect(page.get_by_text("me@c.example")).to_be_visible()

    def test_two_tabs_keep_their_own_lists(self):
        one = self.visit(self.ann)
        two = self.tab(one.context)
        self.choose(one, csv("a"), "first.csv")
        self.choose(two, csv("b", "c"), "second.csv")
        one.reload()
        expect(one.get_by_text("first.csv").first).to_be_visible()
        expect(one.get_by_text("1 unique website", exact=True)).to_be_visible()
        two.reload()
        expect(two.get_by_text("2 unique websites")).to_be_visible()

    def test_a_new_reuse_age_keeps_the_list_and_starts_nothing(self):
        self.finish_search("a", "b")
        self.write("UPDATE app.site_results SET crawled_at = crawled_at - interval '100 days'")
        page = self.visit(self.ann)
        self.choose(page, csv("a", "b", "c"))
        launched = len(self.containers.launched)
        page.get_by_role("link", name="Settings").click()
        page.get_by_label("Reuse a result for this many days").fill("30")
        page.get_by_role("button", name="Save settings").click()
        page.get_by_text("Settings saved.").wait_for()
        page.get_by_role("link", name="Find contacts").click()
        expect(page.get_by_text("2 websites have an older result")).to_be_visible()
        expect(page.get_by_text("3 unique websites")).to_be_visible()
        page.get_by_role("button", name="Find contacts").click()
        expect(page.get_by_text("Choose what to do with the older results.")).to_be_visible()
        self.assertEqual(len(self.containers.launched), launched)

    def test_three_people_two_places(self):
        pages = {u: self.visit(u) for u in (self.ann, self.ben, self.cat)}
        for n, page in enumerate(pages.values()):
            self.choose(page, csv(f"p{n}"), f"person{n}.csv")
            page.get_by_role("button", name="Find contacts").click()
            page.get_by_label("Your searches").wait_for()
        third = pages[self.cat].get_by_label("Your searches")
        expect(third.get_by_text("Waiting for a free place · 1st in line")).to_be_visible()
        pages[self.ann].get_by_label("Your searches").get_by_role("button", name=re.compile("^Stop")).click()
        expect(pages[self.ann].get_by_label("Your searches").get_by_text("Search stopped")).to_be_visible()
        expect(third.get_by_text("Starting…")).to_be_visible(timeout=15_000)
        for n, page in enumerate(pages.values()):
            text = page.inner_text("body")
            self.assertEqual([m for m in range(3) if f"person{m}.csv" in text], [n])

    def test_an_unclear_charge_is_asked_about_in_the_page(self):
        self.lost_answer_for_page()
        page = self.visit(self.ann)
        self.choose(page, csv("a", "b"))
        expect(page.get_by_text("Claude may already have charged you for 1 of these websites")).to_be_visible()
        page.get_by_role("button", name="Find contacts").click()
        expect(page.get_by_text("Choose whether to ask Claude about these websites again.")).to_be_visible()
        page.get_by_label("Leave them out").check()
        page.get_by_role("button", name="Find contacts").click()
        page.get_by_role("heading", name="Search progress").wait_for()
        self.settle()
        self.assertEqual(self.charged["https://a.example"], 1)

    def lost_answer_for_page(self):
        from tests.unit.test_web_screens import TestStart
        TestStart.lost_answer(self)
        with self.store.as_user(self.ann) as conn:
            conn.execute("DELETE FROM app.reviews WHERE run_id IS NULL")

    def test_an_idle_page_asks_nothing(self):
        page = self.visit(self.ann)
        page.get_by_text("No searches yet.").wait_for()
        asked = []
        page.on("request", lambda r: asked.append(r.url))
        page.wait_for_timeout(11_000)
        self.assertEqual(asked, [])

    def test_the_sizes_and_both_colours(self):
        self.finish_search("a", "a-very-long-author-website-name-that-has-to-wrap-somewhere-on-a-narrow-screen-indeed")
        run = self.page.get("/api/runs").json()["runs"][0]["id"]
        for scheme in ("light", "dark"):
            page = self.visit(self.ann, color_scheme=scheme)
            for width, height in ((1000, 700), (720, 520), (390, 800)):
                page.set_viewport_size({"width": width, "height": height})
                for hash in ("#/find", f"#/run/{run}", f"#/results/{run}", "#/settings"):
                    with self.subTest(f"{scheme} {width} {hash[:9]}"):
                        page.goto(f"{self.address}/{hash}")
                        page.get_by_role("heading", level=1).wait_for()
                        page.wait_for_load_state("networkidle")
                        self.looks_right(page)
                        self.assertLess(page.locator("header").bounding_box()["height"], height * 0.45)


class TestFirefox(PageBase):
    engine = "firefox"
    test_from_a_file_to_the_results = TestChromium.test_from_a_file_to_the_results
    test_a_new_reuse_age_keeps_the_list_and_starts_nothing = TestChromium.test_a_new_reuse_age_keeps_the_list_and_starts_nothing
    test_the_sizes_and_both_colours = TestChromium.test_the_sizes_and_both_colours


class TestSafari(TestFirefox):
    engine = "webkit"
