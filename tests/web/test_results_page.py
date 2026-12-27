"""Results, 4.2 and 4.3, in real browsers against the real service and a real Postgres: both views, a jump and Back,
ticks kept across tabs, exclusion, a retry with its question, the websites that refused our server, and exports.
Skipped like test_page.py. Screenshots go to $RESULTS_SCREENSHOTS when it is set."""

import os
from pathlib import Path

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from playwright.sync_api import expect  # noqa: E402

from tests.unit.test_web_results import ResultsBase  # noqa: E402
from tests.web.test_page import PageBase  # noqa: E402

SHOTS = os.environ.get("RESULTS_SCREENSHOTS")


class ResultsPage(PageBase, ResultsBase):
    export_key = "made-up-export-key-for-tests-" + "k" * 20

    def setUp(self):
        super().setUp()
        with self.owner() as conn:
            conn.execute("TRUNCATE app.export_digests")


class TestResults(ResultsPage):
    def test_two_views_ticks_and_exclusion(self):
        run = self.finish_search("a", "b", "c")["run_id"]
        page = self.visit(self.ann, f"#/results/{run}")
        main = page.locator("main")
        expect(main.get_by_role("heading", name="https://a.example")).to_be_visible()
        expect(main.get_by_text("Exporting comes with the next version.")).to_have_count(0)

        main.get_by_role("button", name="View emails of https://b.example").click()
        expect(main.get_by_role("button", name="Mailing list", exact=True)).to_have_attribute("aria-pressed", "true")
        expect(main.locator("[data-hit]").first).to_contain_text("me@b.example")
        main.get_by_role("checkbox", name="me@b.example").uncheck()
        expect(main.get_by_text("2 selected")).to_be_visible()
        main.get_by_role("button", name="← Back").click()
        expect(main.get_by_role("button", name="Websites")).to_have_attribute("aria-pressed", "true")

        page.get_by_role("link", name="Settings").click()
        page.get_by_role("heading", name="Settings").wait_for()
        page.get_by_role("link", name="Results", exact=True).first.click()
        main.get_by_role("button", name="Mailing list", exact=True).click()
        expect(main.get_by_role("checkbox", name="me@b.example")).not_to_be_checked()     # kept
        expect(main.get_by_role("checkbox", name="me@a.example")).to_be_checked()

        page.mouse.move(500, 400)
        page.mouse.wheel(0, 5000)      # as a person does: in WebKit a row takes its real height
        page.wait_for_timeout(500)     # once it is in sight, and a click aimed before that misses
        main.get_by_role("button", name="Exclude me@c.example").click()
        expect(page.get_by_text("Excluded 1. Include to undo.")).to_be_visible()
        expect(main.get_by_role("checkbox", name="me@c.example")).not_to_be_checked()
        expect(main.get_by_text("Excluded from this search", exact=True).last).to_be_visible()
        self.assertEqual([r["address"] for r in self.rows(self.ann, "SELECT address FROM app.run_exclusions")], ["me@c.example"])
        self.assertEqual(self.trouble, [])

    def test_a_retry_and_the_refused(self):
        run = self.finish_search("a", "b")["run_id"]
        self.crawl_failed("a")
        page = self.visit(self.ann, f"#/results/{run}")
        main = page.locator("main")
        expect(main.get_by_text("1 website refused our server.")).to_be_visible()
        with page.expect_download() as saving:
            main.get_by_role("button", name="Save these websites").click()
        self.assertTrue(saving.value.suggested_filename.startswith("refused-"))
        self.assertIn("https://a.example", Path(saving.value.path()).read_text())

        main.get_by_role("button", name="Retry failed (1)").click()
        ask = main.get_by_role("group", name="Retry 1 website?", exact=False)
        expect(ask).to_be_visible()
        before = self.crawled["https://a.example"]
        ask.get_by_role("button", name="Start").click()
        page.wait_for_url(f"**/#/run/{run}")
        self.settle()
        self.assertEqual(self.crawled["https://a.example"], before + 1)
        page.goto(f"{self.address}/#/results/{run}")
        expect(main.get_by_role("button", name="Retry failed (1)")).to_have_count(0)
        expect(main.get_by_text("me@a.example").first).to_be_visible()
        self.assertEqual(self.trouble, [])

    def test_an_export_and_a_file_withdrawn(self):
        run = self.finish_search("a", "b", "c")["run_id"]
        page = self.visit(self.ann, f"#/results/{run}")
        main = page.locator("main")
        main.get_by_role("button", name="Mailing list", exact=True).click()
        main.get_by_role("checkbox", name="me@c.example").uncheck()
        main.get_by_role("button", name="Export mailing list…").click()
        card = main.get_by_role("group", name="Export preview")
        expect(card).to_contain_text("Export 2 addresses: 2 authors")
        expect(card).to_contain_text("Not included: 1 unticked.")
        with page.expect_download() as saving:
            card.get_by_role("button", name="Save CSV").click()
        self.assertEqual(saving.value.suggested_filename, "mailing-list-authors.csv")
        lines = Path(saving.value.path()).read_text().splitlines()
        self.assertEqual([line.split(",")[0] for line in lines[1:]], ["me@a.example", "me@b.example"])
        expect(page.get_by_text("Saved mailing-list-authors.csv: 2 addresses.")).to_be_visible()
        expect(main.get_by_text("Exported on:", exact=False)).to_have_count(2)
        expect(main.get_by_role("checkbox", name="me@a.example")).not_to_be_checked()
        expect(main.get_by_role("checkbox", name="me@c.example")).not_to_be_checked()

        with self.store.as_user(self.ben) as conn:                                        # someone else blocks it
            conn.execute("SELECT * FROM app.change_blocks(%s, %s)", (["me@b.example"], []))
        main.get_by_role("button", name="Download mailing-list-authors.csv", exact=False).click()
        expect(main.get_by_text("so the file was withdrawn", exact=False)).to_be_visible()
        expect(main.get_by_text("No longer available")).to_be_visible()

        main.get_by_role("button", name="Websites", exact=True).click()
        with page.expect_download() as saving:
            main.get_by_role("button", name="Export website report").click()
        self.assertEqual(saving.value.suggested_filename, "websites-authors.csv")
        report = Path(saving.value.path()).read_text()
        self.assertIn("https://c.example", report)
        self.assertNotIn("me@b.example", report)
        self.assertEqual([t for t in self.trouble if "status of 410" not in t], [])

    def test_the_sizes_and_both_colours(self):
        names = [f"author-with-a-long-name-{n}" for n in range(6)]
        run = self.finish_search(*names)["run_id"]
        self.crawl_failed(names[0])
        for scheme in ("light", "dark"):
            page = self.visit(self.ann, f"#/results/{run}", color_scheme=scheme)
            main = page.locator("main")
            for width, height in ((1000, 700), (720, 520), (390, 800)):
                for view in ("Websites", "Mailing list"):
                    with self.subTest(f"{scheme} {width} {view}"):
                        page.set_viewport_size({"width": width, "height": height})
                        main.get_by_role("button", name=view, exact=True).click()
                        expect(main.get_by_role("button", name=view, exact=True)).to_have_attribute("aria-pressed", "true")
                        page.wait_for_load_state("networkidle")
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                        if SHOTS:   # at the list: rows out of sight aren't laid out, so a full-page shot shows them empty
                            main.locator(".sites > li").first.scroll_into_view_if_needed()
                            page.screenshot(path=str(Path(SHOTS) / f"results-{scheme}-{width}-{view[0]}.png"))
        self.assertEqual(self.trouble, [])


class TestResultsSafari(ResultsPage):
    engine = "webkit"
    test_two_views_ticks_and_exclusion = TestResults.test_two_views_ticks_and_exclusion
    test_a_retry_and_the_refused = TestResults.test_a_retry_and_the_refused
    test_an_export_and_a_file_withdrawn = TestResults.test_an_export_and_a_file_withdrawn


class TestResultsFirefox(TestResultsSafari):
    engine = "firefox"
