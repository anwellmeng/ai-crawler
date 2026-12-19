"""Sharing an award by file in the window: Share…, Import award file…, the import card."""

import json

import pytest

from author_crawler import awards
from author_crawler.awards import load_award

from .harness import Harness, launch_chromium
from tests.unit.test_sharing import urls_award


@pytest.fixture(scope="module")
def browser():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        found = launch_chromium(playwright)
        if found is None:
            pytest.skip("no Chromium to run the page in")
        yield found
        found.close()


@pytest.fixture
def ui(browser):
    harness = Harness(browser)
    (harness.tmp / "awards").mkdir()
    (harness.tmp / "desk").mkdir()
    awards.save_award(urls_award(), harness.tmp / "awards" / "mine.award.json")
    with harness.running():
        harness.page.wait_for_function("document.querySelectorAll('#award-list > li').length === 7")
        yield harness


def row(ui, name):
    return ui.page.locator("#award-list > li", has_text=name).first


def offer(ui, award, name="incoming.award.json"):
    path = ui.tmp / "desk" / name
    path.write_text(json.dumps(awards.award_to_dict(award)), encoding="utf-8")
    ui.award_file = path
    ui.page.click("#import-award")
    ui.page.wait_for_selector("#import-card", state="visible")


def test_share_on_a_builtin_award_saves_one_file_and_says_how_to_add_it(ui):
    ui.save_to = ui.tmp / "desk" / "bookfest.award.json"
    row(ui, "The BookFest").locator("button.share-open").click()
    ui.wait("document.getElementById('share-note').textContent.startsWith('Saved')")
    assert ui.page.locator("#share-note").inner_text() == (
        "Saved bookfest.award.json. Anyone with the app can add it with Import award file….")
    assert [p.name for p in (ui.tmp / "desk").iterdir()] == ["bookfest.award.json"]
    assert load_award(ui.save_to).id == "bookfest"
    assert ui.page.locator("#award-list > li button.share-open").count() == 7


def test_a_cancelled_share_says_nothing_and_writes_nothing(ui):
    ui.save_to = None
    row(ui, "The BookFest").locator("button.share-open").click()
    ui.page.wait_for_timeout(300)
    assert ui.page.locator("#share-note").inner_text() == ""
    assert list((ui.tmp / "desk").iterdir()) == []


def test_importing_a_new_award_adds_it_to_the_library_as_yours(ui):
    offer(ui, urls_award(award_id="fresh", keys=("x", "y"), name="Fresh Awards"))
    card = ui.page.locator("#import-card")
    text = card.inner_text()
    assert "Fresh Awards" in text and "2 editions: Year x, Year y" in text and "This award is new to the app." in text
    assert card.locator("button").all_inner_texts() == ["Add to library", "Cancel"]
    assert not (ui.tmp / "awards" / "fresh.award.json").exists()          # nothing is written before the click
    card.locator("button", has_text="Add to library").click()
    ui.page.wait_for_selector("#import-card", state="hidden")
    added = row(ui, "Fresh Awards")
    added.wait_for()
    assert "yours" in added.inner_text() and added.locator("button.collect-open").is_enabled()
    assert (ui.tmp / "awards" / "fresh.award.json").exists()
    assert "Added Fresh Awards (yours)." in ui.page.locator("#share-note").inner_text()


def test_the_same_as_the_builtin_has_nothing_to_import(ui):
    offer(ui, ui.api._award("bookfest"))
    card = ui.page.locator("#import-card")
    assert "already in the app as it is" in card.inner_text()
    assert card.locator("button").all_inner_texts() == ["Close"]
    card.locator("button").click()
    ui.page.wait_for_selector("#import-card", state="hidden")
    assert ui.api._import_preview is None


def test_a_clash_shows_the_differences_and_replace_mine_says_what_goes(ui):
    offer(ui, urls_award(keys=("b", "c", "d"), name="My Awards v2"))
    card = ui.page.locator("#import-card")
    text = card.inner_text()
    assert "Only in the file (1): Year d" in text and "Only in yours (1): Year a" in text
    assert "In both (2): Year b, Year c" in text and "Recipe: different" in text and "Name: different" in text
    assert "1 edition you have aren't in the file and won't be listed any more (their collected sites stay in past runs)." in text
    assert card.locator("button").all_inner_texts() == ["Replace mine", "Keep both", "Cancel"]
    card.locator("button", has_text="Replace mine").click()
    ui.page.wait_for_selector("#import-card", state="hidden")
    mine = row(ui, "My Awards v2")
    mine.wait_for()
    mine.locator("button", has_text="Editions").click()
    assert [t.split(":")[0] for t in mine.locator("ul.editions li").all_inner_texts()] == ["Year b", "Year c", "Year d"]


def test_keep_both_adds_the_file_next_to_mine(ui):
    offer(ui, urls_award(keys=("b", "c"), name="My Awards"))
    ui.page.locator("#import-card button", has_text="Keep both").click()
    ui.page.wait_for_selector("#import-card", state="hidden")
    both = ui.page.locator("#award-list > li", has_text="My Awards (imported)")
    both.wait_for()
    assert (ui.tmp / "awards" / "mine_2.award.json").exists() and (ui.tmp / "awards" / "mine.award.json").exists()


def test_a_refused_file_is_shown_in_the_note_and_nothing_is_written(ui):
    path = ui.tmp / "desk" / "broken.award.json"
    path.write_text("{nope", encoding="utf-8")
    ui.award_file = path
    ui.page.click("#import-award")
    ui.wait("document.getElementById('share-note').textContent.startsWith('broken.award.json')")
    assert ui.page.locator("#import-card").is_hidden()
    assert sorted(p.name for p in (ui.tmp / "awards").iterdir()) == ["mine.award.json"]


def test_an_award_name_holding_html_is_text_in_the_card_and_the_library(ui):
    hostile = '<img src=x onerror="window.pwned=1"><b>Bold</b>'
    offer(ui, urls_award(award_id="sneaky", name=hostile))
    card = ui.page.locator("#import-card")
    assert hostile in card.inner_text()
    assert card.locator("img, b").count() == 0
    card.locator("button", has_text="Add to library").click()
    ui.page.wait_for_selector("#import-card", state="hidden")
    shown = ui.page.locator("#award-list > li").nth(7)
    shown.wait_for()
    assert hostile in shown.inner_text()
    assert shown.locator("img, b").count() == 0
    assert ui.page.evaluate("window.pwned") is None
