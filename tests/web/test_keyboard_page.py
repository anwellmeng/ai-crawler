"""The ways through the app with the keyboard alone: nothing here clicks. Every stop must be on
screen, not under the header, and show where it is. As tests/web/test_page.py."""

from playwright.sync_api import expect

from tests.unit.test_web_screens import csv
from tests.web.test_blocks_page import BlocksPage
from tests.web.test_page import PageBase
from tests.web.test_results_page import ResultsPage

SEEN = """() => {
    const e = document.activeElement, r = e.getBoundingClientRect(), s = getComputedStyle(e);
    const file = e.type === 'file' ? getComputedStyle(e.closest('.file') || e) : s;
    const inHeader = !!e.closest('header'), head = document.querySelector('header').getBoundingClientRect().bottom;
    return {name: e.tagName + ' ' + (e.getAttribute('aria-label') || e.innerText || e.type || '').slice(0, 60),
            ring: (s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) >= 2) || (file.outlineStyle !== 'none' && parseFloat(file.outlineWidth) >= 2),
            hidden: !inHeader && r.height > 0 && (r.bottom <= head || r.top >= innerHeight)};
}"""


class Keys:
    TAB = "Tab"

    def reach(self, page, target, *, back=False, most=120):
        """Tab until this has the focus, looking at every stop on the way."""
        target.wait_for(state="attached")
        for _ in range(most):
            if target.evaluate("e => e === document.activeElement"):
                return
            page.keyboard.press(f"Shift+{self.TAB}" if back else self.TAB)
            stop = page.evaluate(SEEN)
            if stop["hidden"]:      # WebKit scrolls a moment after the focus has moved
                page.wait_for_timeout(300)
                stop = page.evaluate(SEEN)
            if not stop["name"].startswith("BODY"):
                self.assertTrue(stop["ring"], f"nothing shows that this has the focus: {stop['name']}")
                self.assertFalse(stop["hidden"], f"out of sight: {stop['name']}")
        self.fail(f"not reached with Tab: {target}")

    def key(self, page, target, key="Enter", **more):
        self.reach(page, target, **more)
        page.keyboard.press(key)

    def focus_kept(self, page):
        """After something was pressed: a person must not be thrown back to the top."""
        page.wait_for_timeout(150)
        self.assertNotEqual(page.evaluate("document.activeElement.tagName"), "BODY")


class TestSearchByKeyboard(Keys, PageBase):
    def test_from_a_list_to_the_results(self):
        page = self.visit(self.ann)
        file = page.locator("input[type=file]")
        self.reach(page, file)
        file.set_input_files({"name": "authors.csv", "mimeType": "text/csv", "buffer": csv("a", "b")})      # the system's own window
        page.get_by_role("heading", name="Check your list").wait_for()
        self.focus_kept(page)
        self.key(page, page.get_by_role("button", name="Find contacts"))
        page.get_by_role("heading", name="Starting…").wait_for()
        self.focus_kept(page)
        self.settle()
        strip = page.get_by_label("Your searches")
        expect(strip.get_by_text("Search finished")).to_be_visible()
        self.key(page, strip.get_by_role("link", name="View results"))
        expect(page.get_by_text("me@a.example")).to_be_visible()
        self.focus_kept(page)
        for name, title in (("Award library", "Award library"), ("Settings", "Settings")):
            link = page.get_by_label("Main").get_by_role("link", name=name)
            self.key(page, link, back=True)
            page.get_by_role("heading", level=1, name=title).wait_for()
            self.focus_kept(page)
        self.assertEqual(self.trouble, [])


class TestResultsByKeyboard(Keys, ResultsPage):
    def test_excluding_jumping_and_exporting(self):
        run = self.finish_search("a", "b", "c")["run_id"]
        page = self.visit(self.ann, f"#/results/{run}")
        main = page.locator("main")
        self.key(page, main.get_by_role("button", name="Mailing list", exact=True))
        expect(main.get_by_role("checkbox", name="me@a.example")).to_be_checked()
        self.key(page, main.get_by_role("checkbox", name="me@a.example"), "Space")
        expect(main.get_by_role("checkbox", name="me@a.example")).not_to_be_checked()
        self.key(page, main.get_by_role("button", name="Exclude me@b.example"))
        expect(main.get_by_role("button", name="Include me@b.example")).to_be_visible()
        self.focus_kept(page)
        self.key(page, main.get_by_role("button", name="View website of me@c.example"))
        expect(main.get_by_role("button", name="Websites", exact=True)).to_have_attribute("aria-pressed", "true")
        self.focus_kept(page)
        self.key(page, main.get_by_role("button", name="Back"), back=True)
        expect(main.get_by_role("button", name="Mailing list", exact=True)).to_have_attribute("aria-pressed", "true")
        self.focus_kept(page)
        export = main.get_by_role("button", name="Export mailing list…")
        self.key(page, export, back=not export.evaluate("e => !!(document.activeElement.compareDocumentPosition(e) & 4)"))
        card = page.get_by_role("group", name="Export preview")
        card.wait_for()
        self.focus_kept(page)
        with page.expect_download() as download:
            self.key(page, card.get_by_role("button").first)
        self.assertIn("me@c.example", open(download.value.path()).read())
        self.focus_kept(page)
        self.assertEqual(self.trouble, [])

    def test_the_focus_survives_what_was_pressed(self):
        """Each of these takes away or switches off the very button that was pressed."""
        run = self.finish_search("a", "b", "c", "d")["run_id"]
        page = self.visit(self.ann, f"#/results/{run}")
        main = page.locator("main")
        main.get_by_role("heading", name="https://a.example").wait_for()

        def step(name, target, key="Enter", after=None):
            with self.subTest(name):
                page.locator("h1").focus()
                self.key(page, target, key)
                if after is not None:
                    expect(after).to_be_visible()
                self.focus_kept(page)
        step("refresh asks", main.get_by_role("button", name="Refresh all…"), after=main.get_by_role("group", name="Refresh"))
        step("and is cancelled", main.get_by_role("group", name="Refresh").get_by_role("button", name="Cancel"))
        step("rename", main.get_by_role("button", name="Rename"))
        page.keyboard.type("Spring")
        page.keyboard.press("Enter")
        expect(main.get_by_role("button", name="Rename")).to_be_visible()
        expect(main.get_by_text("Spring", exact=False).first).to_be_attached()
        self.focus_kept(page)
        step("the mailing list", main.get_by_role("button", name="Mailing list", exact=True), after=main.get_by_role("checkbox", name="me@a.example"))
        step("exclude all ticked", main.get_by_role("button", name="Exclude", exact=True), after=page.get_by_text("Excluded 4.", exact=False))
        step("include one", main.get_by_role("button", name="Include me@a.example"), after=main.get_by_role("button", name="Exclude me@a.example"))
        step("close the message", page.get_by_role("button", name="Close"))
        expect(main.get_by_role("checkbox", name="me@a.example")).to_be_checked()      # including ticks it again
        step("export", main.get_by_role("button", name="Export mailing list…"), after=page.get_by_role("group", name="Export preview"))
        step("cancel it", page.get_by_role("group", name="Export preview").get_by_role("button", name="Cancel"))
        step("block a domain", main.locator("[data-key='me@b.example']").get_by_role("button", name="domain"), after=main.get_by_role("button", name="Block domain"))
        step("think again", main.get_by_role("button", name="Cancel"))
        step("block a domain after all", main.locator("[data-key='me@b.example']").get_by_role("button", name="domain"), after=main.get_by_role("button", name="Block domain"))
        step("yes", main.get_by_role("button", name="Block domain"), after=page.get_by_text("b.example", exact=False).last)
        expect(main.locator("[data-key='me@b.example']")).to_have_count(0)      # its row has gone, and the focus went somewhere sensible
        self.focus_kept(page)


class TestBlockingByKeyboard(Keys, BlocksPage):
    def test_adding_showing_and_removing(self):
        page = self.visit(self.ann, "#/settings")
        box = self.section(page)
        entry = box.locator("textarea").or_(box.locator("input:not([type=file]):not([type=checkbox])")).first
        self.reach(page, entry)
        page.keyboard.type("stop@site.example")
        self.key(page, box.get_by_role("button", name="Add", exact=False).first)
        expect(box.get_by_text("Added", exact=False).first).to_be_visible()
        self.focus_kept(page)
        self.key(page, box.get_by_role("button", name="Show entries"), back=not box.get_by_role("button", name="Show entries").evaluate(
            "e => !!(document.activeElement.compareDocumentPosition(e) & 4)"))
        self.focus_kept(page)
        tick = box.get_by_role("checkbox", name="stop@site.example")
        self.key(page, tick, "Space")
        expect(tick).to_be_checked()
        self.key(page, box.get_by_role("button", name="Remove selected (1)…"))
        self.focus_kept(page)
        self.key(page, box.get_by_role("button", name="Remove", exact=True))
        expect(box.get_by_text("Removed 1.")).to_be_visible()
        self.focus_kept(page)
        self.assertEqual(self.trouble, [])


class SafariKeys:
    engine = "webkit"
    TAB = "Alt+Tab"      # Safari's own: Tab alone stops at fields only, unless its settings say otherwise


class TestSearchByKeyboardSafari(SafariKeys, TestSearchByKeyboard):
    pass


class TestResultsByKeyboardSafari(SafariKeys, TestResultsByKeyboard):
    pass


class TestBlockingByKeyboardSafari(SafariKeys, TestBlockingByKeyboard):
    pass


class TestSearchByKeyboardFirefox(TestSearchByKeyboard):
    engine = "firefox"


class TestResultsByKeyboardFirefox(TestResultsByKeyboard):
    engine = "firefox"


class TestBlockingByKeyboardFirefox(TestBlockingByKeyboard):
    engine = "firefox"
