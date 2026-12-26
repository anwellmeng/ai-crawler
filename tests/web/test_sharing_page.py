"""Sharing awards in real browsers against the real service and a real Postgres: import, conflicts, the
shared file, history, restore and remove. Skipped like test_page.py."""

import json
import re

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from playwright.sync_api import expect  # noqa: E402

from tests.unit.test_web_collect import definition  # noqa: E402
from tests.unit.test_web_shelf import ShelfBase  # noqa: E402
from tests.web.test_awards_page import AwardPage  # noqa: E402

CODE = "<img src=x onerror=alert(1)>"


class SharePage(AwardPage, ShelfBase):
    def give(self, page, award, name="demo.award.json"):
        data = award if isinstance(award, bytes) else json.dumps(award).encode()
        page.locator("input[type=file]").set_input_files({"name": name, "mimeType": "application/json", "buffer": data})

    def details(self, page, name="Demo Awards"):
        page.get_by_role("button", name=f"Details of {name}").click()

    def row(self, page, name):
        return page.locator(".library li.award").filter(has_text=name)


class TestSharing(SharePage):
    def test_import_change_history_and_back(self):
        page = self.visit(self.ann, "#/awards")
        page.get_by_role("button", name="Import award").click()
        expect(page.get_by_role("heading", name="Import an award", level=1)).to_be_visible()
        expect(page.get_by_text("An award file shares the setup, not websites or contacts.")).to_be_visible()
        self.give(page, definition())
        expect(page.get_by_text("New to the library.")).to_be_visible()
        expect(page.get_by_text("2 editions: Year 2024, Year 2025")).to_be_visible()
        page.get_by_role("link", name="Settings").click()      # the file waits
        page.get_by_role("navigation").get_by_role("link", name="Award library").click()
        page.get_by_role("button", name="Add to library").dblclick()
        expect(page.get_by_text("Demo Awards was added. Everyone can collect it now.")).to_be_focused()
        self.assertEqual(self.count(), 1)

        page.get_by_role("button", name="Import award").click()
        self.give(page, definition())
        expect(page.get_by_text("Already in the library, exactly like this. Nothing to import.")).to_be_visible()
        self.assertEqual(page.locator(".preview").get_by_role("button").all_inner_texts(), ["Cancel"])

        other = self.visit(self.ben, "#/import")
        self.give(other, definition(editions=("2025", "2026"), name="Demo Prize"))
        expect(other.get_by_text(re.compile("Last changed by Ann on"))).to_be_visible()
        for line in ("Only in the file: Year 2026", "Only in the library: Year 2024", "Reads the site the same way."):
            expect(other.get_by_text(line)).to_be_visible()
        other.get_by_role("button", name="Replace the shared one").click()
        expect(other.get_by_text("Demo Prize was replaced for everyone.")).to_be_visible()

        page.goto(f"{self.address}/#/awards")
        page.reload()
        self.details(page, "Demo Prize")
        page.get_by_role("button", name="History", exact=True).click()
        first = page.locator("#history-demo li").first
        expect(first).to_contain_text("Imported · Ben")
        expect(first).to_contain_text("Current")
        expect(page.locator("#history-demo li").nth(1)).to_contain_text("Imported · you")
        page.get_by_role("button", name="Restore version 1").click()
        expect(page.get_by_text("Restore this version for everyone?")).to_be_visible()
        page.get_by_role("group", name=re.compile("^Restore this version")).get_by_role("button", name="Restore").click()
        expect(page.get_by_text("Restored. Everyone uses this version now.")).to_be_visible()
        expect(self.row(page, "Demo Awards")).to_have_count(1)
        expect(page.locator("#history-demo li")).to_have_count(3)
        with page.expect_download() as download:
            page.get_by_role("link", name="Share award file").click()
        self.assertEqual(download.value.suggested_filename, "demo.award.json")
        with open(download.value.path(), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["name"], "Demo Awards")
        self.assertEqual(self.problems(), [])

    def test_removing_and_bringing_back(self):
        self.one_award()
        done = self.ask("demo", page=self.page).json()["id"]
        self.play()
        page = self.visit(self.ann, "#/awards")
        self.details(page)
        page.get_by_role("button", name="Remove from library").click()
        expect(page.get_by_text("Remove Demo Awards for everyone?")).to_be_visible()
        page.get_by_role("button", name="Cancel").click()
        self.assertEqual(self.count(), 1)
        page.get_by_role("button", name="Remove from library").click()
        page.get_by_role("button", name="Remove", exact=True).click()
        expect(page.get_by_text("Demo Awards was removed for everyone. It can be restored under Removed awards.")).to_be_visible()
        expect(self.row(page, "Demo Awards")).to_have_count(0)
        page.get_by_text("Removed awards (1)").click()
        expect(page.get_by_text(re.compile("^Removed by you, "))).to_be_visible()
        page.get_by_role("button", name="Past collections of Demo Awards").click()
        page.locator(f"main a[href='#/collection/{done}']").click()
        page.get_by_role("button", name="Review websites").click()
        expect(page.get_by_text("3 unique websites")).to_be_visible()
        page.goto(f"{self.address}/#/awards")
        page.get_by_role("button", name="Restore Demo Awards").click()
        expect(page.get_by_text("Demo Awards was restored. Everyone can collect it now.")).to_be_visible()
        expect(self.row(page, "Demo Awards")).to_contain_text("3 websites")
        self.assertEqual(self.problems(), [])

    def test_somebody_removes_one_that_is_being_chosen(self):
        self.one_award()
        self.add(definition("second", ("x",)), {"x": ["z.test"]})
        page = self.visit(self.ann, "#/awards")
        self.tick(page, "Demo Awards", "Second Awards")
        page.get_by_role("button", name=re.compile("^Choose editions")).click()
        expect(page.get_by_text("3 editions selected")).to_be_visible()
        page.wait_for_load_state("networkidle")
        self.assertEqual(self.remove("demo", 1, self.other).status_code, 200)
        page.get_by_role("button", name="Collect 3 editions").click()
        expect(page.get_by_text("Demo Awards was removed from the library by somebody.")).to_be_visible()
        expect(page.get_by_text("Nothing was started. Press Collect again for the others.")).to_be_visible()
        self.assertEqual(self.containers.launched, [])
        page.get_by_role("button", name="Collect 1 edition").click()
        expect(page.get_by_role("heading", name="Collecting websites")).to_be_visible()
        self.assertEqual(len(self.containers.launched), 1)

    def test_the_only_chosen_one_goes(self):
        self.one_award()
        page = self.visit(self.ann, "#/awards")
        self.tick(page, "Demo Awards")
        page.get_by_role("button", name=re.compile("^Choose editions")).click()
        expect(page.get_by_text("2 editions selected")).to_be_visible()
        page.get_by_role("link", name="Settings").click()
        self.remove("demo", 1, self.other)
        page.get_by_role("navigation").get_by_role("link", name="Award library").click()
        expect(page.get_by_role("heading", name="Award library", level=1)).to_be_visible()
        expect(page.get_by_text("Demo Awards was removed from the library by somebody.")).to_be_visible()

    def test_two_people_and_one_file(self):
        page = self.visit(self.ann, "#/import")
        self.give(page, definition())
        expect(page.get_by_role("button", name="Add to library")).to_be_visible()
        self.bring(definition(editions=("2030",)), page=self.other)
        page.get_by_role("button", name="Add to library").click()
        expect(page.get_by_text(re.compile("The library has changed since you looked. Nothing was saved."))).to_be_visible()
        page.get_by_role("button", name="Keep both").click()
        expect(page.get_by_text("Demo Awards (imported) was added.")).to_be_visible()
        page.get_by_role("button", name="Import award").click()
        self.give(page, definition())
        expect(page.get_by_text("This file is already in the library as Demo Awards (imported).")).to_be_visible()
        expect(page.get_by_role("button", name="Keep both")).to_have_count(0)

    def test_a_lost_reply_is_looked_into(self):
        page = self.visit(self.ann, "#/import")
        self.give(page, definition())
        page.route("**/api/awards/import?*", lambda route: (route.fetch(), route.abort()))
        page.get_by_role("button", name="Add to library").click()
        expect(page.get_by_text(re.compile("It isn’t known whether it was saved, so the file was checked again."))).to_be_visible()
        expect(page.get_by_text("Already in the library, exactly like this.")).to_be_visible()
        self.assertEqual(self.count(), 1)

    def test_strange_files_and_strange_words(self):
        page = self.visit(self.ann, "#/import")
        self.give(page, b"not an award", "holiday.json")
        expect(page.get_by_text("holiday.json: This is not an award file.")).to_be_visible()
        self.give(page, definition("odd", name=f"A {CODE}"), f"{CODE}.json")
        expect(page.get_by_role("heading", name=f"A {CODE}")).to_be_visible()
        page.get_by_role("button", name="Add to library").click()
        expect(page.get_by_text(f"A {CODE} was added.")).to_be_visible()
        page.get_by_role("button", name="History", exact=True).click()
        expect(page.locator("#history-odd")).to_contain_text(CODE)
        self.assertEqual(page.locator("main img").count(), 0)
        self.assertEqual([t for t in self.trouble if "422" not in t], [])

    def test_a_built_in_back_as_it_was(self):
        file = self.shared("bookfest").json()
        page = self.visit(self.ann, "#/import")
        self.give(page, {**file, "name": "Our BookFest"})
        expect(page.get_by_text("The library has a built-in award like this one, and it differs.")).to_be_visible()
        page.get_by_role("button", name="Replace the built-in one").click()
        expect(page.get_by_text("Our BookFest was replaced for everyone.")).to_be_visible()
        expect(page.get_by_role("button", name="Remove from library")).to_have_count(0)
        page.get_by_role("button", name="History", exact=True).click()
        page.get_by_role("button", name="Restore the built-in version").click()
        page.get_by_role("group", name=re.compile("^Restore this version")).get_by_role("button", name="Restore").click()
        expect(self.row(page, "The BookFest")).to_have_count(1)
        expect(page.locator("#history-bookfest")).to_contain_text("Went back to the built-in version")

    def test_the_sizes_and_both_colours(self):
        long = "The Exceptionally Long Name Of An Independent Publishers And Librarians Award"
        self.add(definition("long", tuple(f"{y}" for y in range(2000, 2026)), name=long))
        self.add(definition())
        self.remove("demo", 1)
        for scheme in ("light", "dark"):
            page = self.visit(self.ann, "#/awards", color_scheme=scheme)
            self.details(page, long)
            page.get_by_role("button", name="History", exact=True).click()
            page.get_by_text("Removed awards (1)").click()
            page.get_by_role("button", name="Import award").click()
            self.give(page, definition("long", ("2001", "2040"), name=long + " 2"))
            expect(page.get_by_role("button", name="Keep both")).to_be_visible()
            for width, height in ((1000, 700), (720, 520), (390, 800)):
                page.set_viewport_size({"width": width, "height": height})
                for hash in ("#/import", "#/awards"):
                    with self.subTest(f"{scheme} {width} {hash}"):
                        page.evaluate("hash => { location.hash = hash; }", hash)
                        page.get_by_role("heading", level=1, name="Import an award" if hash == "#/import" else "Award library").wait_for()
                        page.wait_for_load_state("networkidle")
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)


class TestSharingSafari(SharePage):
    engine = "webkit"
    test_import_change_history_and_back = TestSharing.test_import_change_history_and_back
    test_removing_and_bringing_back = TestSharing.test_removing_and_bringing_back
    test_the_sizes_and_both_colours = TestSharing.test_the_sizes_and_both_colours


class TestSharingFirefox(TestSharingSafari):
    engine = "firefox"
