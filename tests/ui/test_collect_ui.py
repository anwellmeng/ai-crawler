"""Collecting from an award in the window: the panel, the card, Stop, the review's "From:" and the estimate."""

from unittest.mock import patch

import pytest

from author_crawler import awards, db
from author_crawler.scrapers import engine
from tests.fakes import FakeFetcher
from tests.unit.test_collect import SITE, Hang, make_award, pages

from .harness import Harness, launch_chromium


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
    harness.fetcher = FakeFetcher(pages())
    (harness.tmp / "awards").mkdir()
    awards.save_award(make_award(), harness.tmp / "awards" / "demo.award.json")
    with patch.object(engine, "make_fetcher", side_effect=lambda *a: harness.fetcher):
        with harness.running():
            yield harness


def row(ui, name="Demo Awards"):
    return ui.page.locator("#award-list > li", has_text=name).first


def open_panel(ui):
    ui.wait("document.querySelectorAll('#award-list > li').length === 7")
    row(ui).locator("button.collect-open").click()
    ui.page.wait_for_selector(".collect-panel")


def collect_everything(ui):
    open_panel(ui)
    ui.page.locator(".collect-panel button", has_text="All").click()
    ui.page.locator(".collect-panel button.primary").click()
    ui.page.wait_for_selector("#collection-review", state="visible")


def test_the_collect_panel_says_it_is_free_and_needs_a_choice(ui):
    open_panel(ui)
    panel = ui.page.locator(".collect-panel")
    assert "free (no Claude cost)" in panel.inner_text()
    assert panel.locator("li").all_inner_texts() == ["Year 2024", "Year 2025"]
    panel.locator("button.primary").click()
    assert "Tick at least one edition." in panel.inner_text()
    assert ui.count("collect") == 0
    panel.locator("button", has_text="Cancel").click()
    assert ui.page.locator(".collect-panel").count() == 0


def test_collect_shows_progress_then_review_websites_opens_the_review_card(ui):
    collect_everything(ui)
    card = ui.page.locator("#collection")
    assert "Demo Awards: Finished" in ui.page.locator("#collection-title").inner_text()
    items = ui.page.locator("#collection-editions li").all_inner_texts()
    assert [i.split(" ")[1] for i in items] == ["2024", "2025"]
    assert all("Complete" in i and "2 websites" in i for i in items)
    assert "3 websites found." in ui.page.locator("#collection-summary").inner_text()
    assert ui.page.locator("#collection-stop").is_hidden()
    assert "Last collection:" in row(ui).inner_text() and "3 websites" in row(ui).inner_text()

    ui.small_window()
    ui.page.locator("#collection-review").scroll_into_view_if_needed()
    ui.page.locator("#collection-review").click()
    ui.page.wait_for_selector("#review", state="visible")
    ui.wait("document.getElementById('review-summary').textContent !== ''")
    assert ui.in_view("#review")                    # the card is at the top: the page must scroll up to it
    assert ui.page.evaluate("document.activeElement.id") == "review-summary"
    assert ui.page.locator("#review-from").inner_text() == (
        "From: Demo Awards: Year 2024 (complete, 2 websites); Year 2025 (complete, 2 websites)")
    assert ui.page.locator("#file-name").inner_text() == "Demo Awards: Year 2024, Year 2025"
    assert "3 websites: 3 new" in ui.page.locator("#review-summary").inner_text()
    assert ui.page.locator("#review-estimate").inner_text() == "No estimate yet"
    ui.wait("!document.getElementById('start').disabled")
    assert card.is_visible()


def test_the_estimate_shows_a_range_and_follows_the_choice_about_older_results(ui):
    with db.get_conn() as conn:
        for i in range(1, 26):
            conn.execute("INSERT INTO site_results (url, input_tokens, output_tokens) VALUES (?, ?, 0)",
                         (f"https://s{i}.test/", i * 100000))
    collect_everything(ui)
    ui.page.locator("#collection-review").click()
    ui.page.wait_for_selector("#review", state="visible")
    # 3 new websites, 25th-75th percentile of 0.01 * i dollars: 7 and 19 cents
    assert ui.page.locator("#review-estimate").inner_text() == (
        "About $0.21\u2013$0.57 for 3 websites (estimate; the run shows the actual cost).")


def test_stop_marks_the_current_edition_and_keeps_the_earlier_one(ui):
    ui.fetcher = Hang(pages(), hang_on=f"{SITE}/2025")
    open_panel(ui)
    ui.page.locator(".collect-panel button", has_text="All").click()
    ui.page.locator(".collect-panel button.primary").click()
    ui.page.wait_for_selector("#collection-stop", state="visible")
    assert ui.fetcher.reached.wait(10)
    ui.wait("document.querySelector('#collection-editions li:nth-child(2)').textContent.includes('Collecting')")
    ui.page.click("#collection-stop")
    ui.page.wait_for_selector("#collection-stop", state="hidden")
    items = ui.page.locator("#collection-editions li").all_inner_texts()
    assert "Complete" in items[0] and "Stopped" in items[1]
    assert "Stopped" in ui.page.locator("#collection-title").inner_text()
    # the stopped edition cannot be reviewed; the finished one can
    assert ui.page.locator("#collection-review").is_visible()
    ui.page.locator("#collection-review").click()
    ui.page.wait_for_selector("#review", state="visible")
    assert "Year 2025" not in ui.page.locator("#review-from").inner_text()


def test_a_sample_shows_its_pairs_and_offers_no_review(ui):
    open_panel(ui)
    ui.page.locator(".collect-panel li input").nth(1).check()
    ui.page.locator(".collect-panel button", has_text="Try a sample").click()
    ui.page.wait_for_selector("#collection-pairs li")
    assert "(sample)" in ui.page.locator("#collection-title").inner_text()
    ui.wait("document.getElementById('collection-stop').hidden")
    pairs = ui.page.locator("#collection-pairs li").all_inner_texts()
    assert pairs == [f"https://jane-doe-books.test/ (found on {SITE}/p3)", f"https://lin-park.test/ (found on {SITE}/p4)"]
    assert "Nothing was saved for review" in ui.page.locator("#collection-summary").inner_text()
    assert ui.page.locator("#collection-review").is_hidden() and ui.page.locator("#collection-export").is_hidden()
    assert row(ui).locator("button.review-again").count() == 0


def test_review_again_previews_the_last_collection_without_collecting(ui):
    collect_everything(ui)
    ui.page.reload()
    ui.page.wait_for_selector("#setup", state="hidden")
    ui.wait("document.querySelectorAll('#award-list > li').length === 7")
    fetched = len(ui.fetcher.fetched)
    ui.small_window()
    row(ui).locator("button.review-again").scroll_into_view_if_needed()
    row(ui).locator("button.review-again").click()
    ui.page.wait_for_selector("#review", state="visible")
    ui.wait("document.getElementById('review-summary').textContent !== ''")
    assert ui.in_view("#review")
    assert ui.page.locator("#review-from").inner_text().startswith("From: Demo Awards: Year 2024")
    assert len(ui.fetcher.fetched) == fetched


def test_export_website_urls_from_the_collection_card_and_the_review(ui):
    collect_everything(ui)
    ui.save_to = ui.tmp / "sites.csv"
    ui.small_window()
    ui.page.locator("#collection-export").scroll_into_view_if_needed()
    ui.page.locator("#collection-export").click()
    ui.wait("document.getElementById('export-urls-message').textContent.startsWith('Saved 4 rows')")
    assert ui.in_view("#review") and ui.in_view("#export-urls-message")
    assert ui.save_to.read_text(encoding="utf-8").splitlines()[0] == "author_website_url,source_url,source_award"
    ui.save_to = ui.tmp / "again.csv"
    ui.page.click("#export-urls")
    ui.wait("document.getElementById('export-urls-message').textContent.includes('again.csv')")


def test_an_input_award_takes_start_pages_and_shows_a_bad_line_as_text(ui):
    ui.wait("document.querySelectorAll('#award-list > li').length === 7")
    ibpa = ui.page.locator("#award-list > li", has_text="IBPA Book Awards")
    ibpa.locator("button.collect-open").click()
    panel = ui.page.locator(".collect-panel")
    assert panel.locator("li").count() == 0       # no editions until pages are added
    panel.locator("textarea").fill("https://ibpabookaward.org/ok\n<img src=x onerror=window.pwned=1>")
    panel.locator("button", has_text="Add start pages").click()
    ui.page.wait_for_function("document.querySelector('.collect-panel p.error').textContent.length > 0")
    assert ui.page.locator(".collect-panel p.error").inner_text().startswith("Line 2:")
    assert ui.page.evaluate("window.pwned") is None
    assert not list((ui.tmp / "awards").glob("ibpa*"))        # nothing was saved
    panel.locator("textarea").fill("https://ibpabookaward.org/ok")
    panel.locator("button", has_text="Add start pages").click()
    ui.page.wait_for_selector(".collect-panel li")
    assert ui.page.locator(".collect-panel li").all_inner_texts() == ["ibpabookaward.org/ok"]
    assert "local copy" in ui.page.locator("#award-list > li", has_text="IBPA Book Awards").inner_text()


def test_a_collection_is_refused_while_a_run_is_going_and_the_page_says_so(ui):
    open_panel(ui)
    ui.page.locator(".collect-panel button", has_text="All").click()
    with patch.object(type(ui.api._run), "busy", new=property(lambda self: True)):
        ui.page.locator(".collect-panel button.primary").click()
        ui.page.wait_for_function("document.querySelector('.collect-panel p.error').textContent.includes('A run is in progress')")


def test_award_names_and_site_text_in_a_collection_card_are_text(ui):
    ui.fetcher.pages[f"{SITE}/p3"] = '<a href="https://jane-doe-books.test/?q=<b>x</b>">website</a>'
    open_panel(ui)
    ui.page.locator(".collect-panel li input").nth(1).check()
    ui.page.locator(".collect-panel button", has_text="Try a sample").click()
    ui.page.wait_for_selector("#collection-pairs li")
    assert ui.page.locator("#collection-pairs b").count() == 0
