"""The do-not-email list in real browsers against the real service and a real Postgres: one person adds,
another sees it, results follow, nothing whole is on screen before it is asked for. Skipped like test_page.py."""

import os
from pathlib import Path

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from playwright.sync_api import expect  # noqa: E402

from tests.unit.test_web_blocks import BlocksBase  # noqa: E402
from tests.web.test_page import PageBase  # noqa: E402

SHOTS = os.environ.get("BLOCKS_SCREENSHOTS")      # a folder: screenshots for looking at by hand


class BlocksPage(PageBase, BlocksBase):
    def section(self, page):
        return page.get_by_role("region", name="Do-not-email list")


class TestBlocks(BlocksPage):
    def test_shared_applied_and_hidden(self):
        run = self.finish_search("a", "b")["run_id"]
        ann = self.visit(self.ann, "#/settings")
        box = self.section(ann)
        expect(box.get_by_text("Nobody is on the list yet.")).to_be_visible()
        box.get_by_label("Email addresses or @domains").fill("me@a.example, @other.example")
        box.get_by_role("button", name="Add to list").click()
        expect(box.get_by_role("group", name="Block everyone at other.example, for all three of you?")).to_be_visible()
        box.get_by_role("button", name="Yes, block").click()
        expect(box.get_by_text("Added 2.")).to_be_visible()
        expect(box.get_by_text("1 address and 1 whole domain.")).to_be_visible()
        self.assertNotIn("me@a.example", box.inner_text())

        ben = self.visit(self.ben, "#/settings")
        theirs = self.section(ben)
        expect(theirs.get_by_text("1 address and 1 whole domain.")).to_be_visible()
        expect(theirs.get_by_text("On the list, partly hidden: @other.example, m•••@a.example")).to_be_visible()
        self.assertNotIn("me@a.example", ben.content())
        theirs.get_by_role("button", name="Show entries").click()
        expect(theirs.get_by_role("listitem").get_by_text("me@a.example", exact=True)).to_be_visible()
        expect(theirs.get_by_text("Added by Ann", exact=False).first).to_be_visible()
        theirs.get_by_text("Changes").click()
        expect(theirs.get_by_text("Ann added 2 entries", exact=False)).to_be_visible()

        ann.goto(f"{self.address}/#/results/{run}")
        main = ann.locator("main")
        expect(main.get_by_text("On the do-not-email list", exact=True)).to_be_visible()
        expect(main.get_by_text("me@b.example")).to_be_visible()

        theirs.get_by_label("me@a.example", exact=False).check()
        theirs.get_by_role("button", name="Remove selected (1)…").click()
        theirs.get_by_role("button", name="Remove", exact=True).click()
        expect(theirs.get_by_text("Removed 1.")).to_be_visible()
        ann.reload()
        expect(ann.locator("main").get_by_text("me@a.example")).to_be_visible()
        expect(ann.locator("main").get_by_text("On the do-not-email list", exact=True)).to_have_count(0)
        self.assertEqual(self.trouble, [])

    def test_a_file_and_leaving_settings(self):
        page = self.visit(self.ann, "#/settings")
        box = self.section(page)
        box.locator("input[type=file]").set_input_files({"name": "opt outs.csv", "mimeType": "text/csv",
                                                         "buffer": b"name,email\nJane,jane@site.example\nG,@gmail.com\n"})
        expect(box.get_by_text("opt outs.csv: 1 new address.")).to_be_visible()
        expect(box.get_by_text("Left out, because many people share them: gmail.com.")).to_be_visible()
        box.get_by_role("button", name="Add 1 entry").click()
        expect(box.get_by_text("Added 1.")).to_be_visible()
        box.get_by_role("button", name="Show entries").click()
        expect(box.get_by_role("listitem").get_by_text("jane@site.example", exact=True)).to_be_visible()
        box.get_by_label("Email addresses or @domains").fill("typed@site.example")
        page.get_by_role("link", name="Award library").click()
        page.get_by_role("link", name="Settings").click()
        box = self.section(page)
        expect(box.get_by_role("button", name="Show entries")).to_be_visible()      # hidden again
        self.assertNotIn("jane@site.example", box.inner_text())
        expect(box.get_by_label("Email addresses or @domains")).to_have_value("typed@site.example")
        self.assertEqual(self.trouble, [])

    def test_the_sizes_and_both_colours(self):
        self.added(" ".join(f"person{n}@a-rather-long-domain-name.example" for n in range(12)) + " @site.example")
        for scheme in ("light", "dark"):
            page = self.visit(self.ann, "#/settings", color_scheme=scheme)
            for width, height in ((1000, 700), (720, 520), (390, 800)):
                with self.subTest(f"{scheme} {width}"):
                    page.set_viewport_size({"width": width, "height": height})
                    box = self.section(page)
                    toggle = box.get_by_role("button", name="Show entries").or_(box.get_by_role("button", name="Hide entries"))
                    if toggle.inner_text() == "Show entries":
                        toggle.click()
                    expect(box.get_by_role("listitem").get_by_text("person0@a-rather-long-domain-name.example", exact=True)).to_be_visible()
                    page.wait_for_load_state("networkidle")
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                    if SHOTS:
                        box.scroll_into_view_if_needed()
                        page.screenshot(path=str(Path(SHOTS) / f"blocks-{self.engine}-{scheme}-{width}.png"), full_page=True)


class TestBlocksSafari(BlocksPage):
    engine = "webkit"
    test_shared_applied_and_hidden = TestBlocks.test_shared_applied_and_hidden
    test_the_sizes_and_both_colours = TestBlocks.test_the_sizes_and_both_colours


class TestBlocksFirefox(TestBlocksSafari):
    engine = "firefox"
