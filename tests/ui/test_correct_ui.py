"""Correcting a discovered sample in the window: Correct, Check my corrections, the revised sample, stops."""

import html as htmllib

import pytest

from author_crawler.scrapers import discover as dsc
from tests import sites
from tests.fakes import create_of
from tests.unit.test_discovering import Hang

from .harness import launch_chromium
from .test_discovery_ui import fill_and_start, make_ui, open_add, run

SITE = sites.byline_site(books=8)


@pytest.fixture(scope="module")
def browser():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        found = launch_chromium(playwright)
        if found is None:
            pytest.skip("no Chromium to run the page in")
        yield found
        found.close()


def reach_result(harness):
    """Add the byline site, answer its question with the author links, and wait for the result card."""
    harness.site_url = harness.site.start
    open_add(harness)
    fill_and_start(harness)
    harness.page.wait_for_selector("#discovery-question button.primary")
    box = harness.page.locator("#discovery-question")
    lists = box.locator("ul.choices")
    for i in range(lists.count()):
        options = lists.nth(i).locator("li")
        for j in range(options.count()):
            if "-books.test" in options.nth(j).inner_text():
                options.nth(j).locator("input").check()
    box.locator("button.primary").click()
    harness.page.wait_for_selector("#discovery-approve", state="visible")


def first_row_correct(harness):
    harness.page.locator("#discovery-sample tbody tr").first.locator("button", has_text="Correct").click()
    harness.page.wait_for_selector("#discovery-sample ul.choices")


def change_and_back(harness):
    """Choose None of these, then the author's link again: the row is as it was, but it has been answered."""
    pick(harness, "None of these")
    pick(harness, "-books.test")


def pick(harness, text):
    harness.page.locator("#discovery-sample ul.choices li", has_text=text).first.locator("input").check()


def test_correcting_a_row_and_checking_shows_the_revised_sample_with_its_marks(browser):
    harness = make_ui(browser, site=SITE)
    with run(harness):
        reach_result(harness)
        assert harness.page.locator("#discovery-check").is_disabled()
        before = harness.page.locator("#discovery-sample tbody tr").count()
        first_row_correct(harness)
        # the current link is the one chosen, "None of these" is last
        options = harness.page.locator("#discovery-sample ul.choices li")
        assert options.last.inner_text() == "None of these"
        assert options.locator("input:checked").count() == 1
        assert "-books.test" in options.locator("input:checked").locator("xpath=../..").inner_text()
        pick(harness, "None of these")
        first = harness.page.locator("#discovery-sample tbody tr").first.locator("td")
        assert first.nth(1).inner_text() == "(none of these)" and first.nth(2).inner_text() == "Corrected"
        pick(harness, "-books.test")                      # back to the author's link: answered, as it was
        assert first.nth(2).inner_text() == ""
        assert harness.page.locator("#discovery-check").is_enabled()
        harness.page.click("#discovery-check")
        harness.page.wait_for_selector("#discovery-check", state="visible")
        harness.page.wait_for_function("document.getElementById('discovery-title').textContent.includes('Done')")
        assert "Rule:" in harness.page.locator("#discovery-rule").inner_text()
        assert harness.page.locator("#discovery-sample tbody tr").count() >= 1
        assert harness.page.locator("#discovery-approve").is_visible()
        assert harness.page.locator("#discovery-again").is_visible()
        assert any("Your corrections" in t for t in harness.page.locator("#discovery-findings li").all_inner_texts())
        assert create_of(harness.client).await_count == 0
        harness.page.click("#discovery-approve")
        harness.page.wait_for_selector("#discovery", state="hidden")
        assert (harness.tmp / "awards").exists()


def test_none_of_these_stops_with_the_reason_and_the_page_and_correct_again_keeps_the_answer(browser):
    harness = make_ui(browser, site=SITE)
    with run(harness):
        reach_result(harness)
        page = harness.page.locator("#discovery-sample tbody tr").first.locator("td").first.inner_text()
        first_row_correct(harness)
        pick(harness, "None of these")
        harness.page.click("#discovery-check")
        harness.page.wait_for_selector("#discovery-check-box", state="visible")
        assert "No rule fits all your choices." in harness.page.locator("#discovery-check-reason").inner_text()
        conflict = harness.page.locator("#discovery-check-conflicts li").first.inner_text()
        assert conflict.startswith(page) and "Your choice: none of these" in conflict
        assert harness.page.locator("#discovery-again").is_visible()
        harness.page.click("#discovery-again")
        assert harness.page.locator("#discovery-check-box").is_hidden()
        assert harness.page.locator("#discovery-sample tbody tr").first.locator("td").nth(1).inner_text() == "(none of these)"
        assert harness.page.locator("#discovery-check").is_enabled()          # the answer is still there
        assert create_of(harness.client).await_count == 0
        harness.page.click("#discovery-discard")
        harness.page.wait_for_selector("#discovery", state="hidden")
        assert not (harness.tmp / "awards").exists()


def test_candidate_text_with_html_is_shown_as_text(browser):
    hostile = '<img src=x onerror="window.pwned=1"><b>Bold</b>'
    pages = dict(SITE.pages)
    for url, body in SITE.pages.items():
        if "/book/" in url:
            pages[url] = body.replace("Publisher", "Publisher").replace(
                "Red Door Press", htmllib.escape(hostile)).replace("Quill House", htmllib.escape(hostile))
    harness = make_ui(browser, site=SITE)
    harness.site = type(SITE)(pages, SITE.start, SITE.authors)
    with run(harness):
        reach_result(harness)
        first_row_correct(harness)
        text = harness.page.locator("#discovery-sample ul.choices").inner_text()
        assert harness.page.locator("#discovery-sample ul.choices img, #discovery-sample ul.choices b").count() == 0
        assert harness.page.evaluate("window.pwned") is None
        assert "-books.test" in text


def test_stop_during_a_check_keeps_the_earlier_result(browser):
    harness = make_ui(browser, site=SITE)
    with run(harness):
        reach_result(harness)
        row_page = harness.page.locator("#discovery-sample tbody tr").first.locator("td").first.inner_text()
        harness.fetcher = Hang(SITE.pages, hang_on=row_page)
        first_row_correct(harness)
        change_and_back(harness)
        harness.page.click("#discovery-check")
        harness.page.wait_for_selector("#discovery-stop", state="visible")
        assert harness.fetcher.reached.wait(10)
        harness.page.click("#discovery-stop")
        harness.page.wait_for_selector("#discovery-stop", state="hidden")
        assert "earlier result is kept" in harness.page.locator("#discovery-notice").inner_text()
        assert harness.page.locator("#discovery-approve").is_visible()
        assert harness.page.locator("#discovery-check").is_enabled()
