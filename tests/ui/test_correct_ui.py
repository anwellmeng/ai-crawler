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


def mixed_site():
    """Five books. The author's link says "Visit the author" on books 0 to 2 and "Homepage" on books 3 and 4."""
    pages = sites.static_pages()
    pages[f"{sites.HOST}/books/"] = sites.page("Books", "<h1>Books</h1>" + sites.cards([sites.NAMES[i] for i in range(5)]))
    for i in range(5):
        text = "Visit the author" if i < 3 else "Homepage"
        pages[f"{sites.HOST}/book/{sites.NAMES[i]}/"] = sites.page(sites.title_of(i), (
            f'<div class="entry"><h1>{sites.title_of(i)}</h1><p class="byline"><a href="{sites.author_site(i)}">{text}</a></p>'
            f'<p class="imprint"><a href="{sites.publisher_site(i)}">Publisher</a></p></div>'))
    return sites.Site(pages, f"{sites.HOST}/books/", {sites.author_site(i) for i in range(5)})


def reach_flawed_result(harness):
    """Answer the question with the author link on books 0 to 2 and None of these on 3 and 4: a result that took
    three rows and nothing on two pages."""
    harness.site_url = harness.site.start
    open_add(harness)
    fill_and_start(harness)
    harness.page.wait_for_selector("#discovery-question button.primary")
    box = harness.page.locator("#discovery-question")
    for n in range(box.locator("ul.choices").count()):
        group = box.locator("ul.choices").nth(n)
        page = box.locator("p.muted").nth(n).inner_text()
        book = int(next(str(i) for i in range(5) if f"/book/{sites.NAMES[i]}/" in page))
        wanted = "-books.test" if book < 3 else "None of these"
        group.locator("li", has_text=wanted).first.locator("input").check()
    box.locator("button.primary").click()
    harness.page.wait_for_selector("#discovery-approve", state="visible")


def untaken(harness, n):
    return harness.page.locator("#discovery-untaken > li").nth(n)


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


def pick(harness, text):
    harness.page.locator("#discovery-sample ul.choices li", has_text=text).first.locator("input").check()


def test_correcting_pages_where_nothing_was_taken_gives_a_revised_sample_with_new_rows(browser):
    harness = make_ui(browser, site=mixed_site())
    with run(harness):
        reach_flawed_result(harness)
        assert harness.page.locator("#discovery-sample tbody tr").count() == 3
        assert harness.page.locator("#discovery-untaken > li").count() == 2
        assert harness.page.locator("#discovery-check").is_disabled()
        assert harness.page.locator("#discovery-approve").is_visible()
        for n in range(2):
            untaken(harness, n).locator("button", has_text="Correct").click()
            untaken(harness, n).locator("li", has_text="-books.test").first.locator("input").check()
        # a correction is pending: the old rule can't be saved until it has been checked
        assert harness.page.locator("#discovery-approve").is_hidden()
        assert harness.page.locator("#discovery-unchecked").inner_text() == (
            "Check your corrections first, or put the rows back as they were.")
        assert harness.page.locator("#discovery-check").is_enabled()
        harness.page.click("#discovery-check")
        # the title says "Done" before the click too, so wait for what only the new result brings: Approve returns
        harness.page.wait_for_selector("#discovery-approve", state="visible")
        assert harness.page.locator("#discovery-sample tbody tr").count() == 5
        marks = harness.page.locator("#discovery-sample tbody tr td:nth-child(3)").all_inner_texts()
        assert marks.count("New") == 2
        assert "Rule:" in harness.page.locator("#discovery-rule").inner_text()
        assert any("Your corrections" in t for t in harness.page.locator("#discovery-findings li").all_inner_texts())
        assert harness.page.locator("#discovery-approve").is_visible()
        assert harness.page.locator("#discovery-unchecked").inner_text() == ""
        assert create_of(harness.client).await_count == 0
        harness.page.click("#discovery-approve")
        harness.page.wait_for_selector("#discovery", state="hidden")
        assert (harness.tmp / "awards").exists()


def test_putting_a_row_back_as_it_was_is_no_correction_and_approve_returns(browser):
    harness = make_ui(browser, site=mixed_site())
    with run(harness):
        reach_flawed_result(harness)
        untaken(harness, 0).locator("button", has_text="Correct").click()
        untaken(harness, 0).locator("li", has_text="-books.test").first.locator("input").check()
        assert harness.page.locator("#discovery-approve").is_hidden()
        untaken(harness, 0).locator("li", has_text="None of these").locator("input").check()   # as it was
        assert harness.page.locator("#discovery-check").is_disabled()
        assert harness.page.locator("#discovery-approve").is_visible()
        assert harness.page.locator("#discovery-unchecked").inner_text() == ""
        # the same for a row that took a link
        first_row_correct(harness)
        pick(harness, "None of these")
        first = harness.page.locator("#discovery-sample tbody tr").first.locator("td")
        assert first.nth(2).inner_text() == "Corrected" and harness.page.locator("#discovery-approve").is_hidden()
        pick(harness, "-books.test")
        assert first.nth(2).inner_text() == ""
        assert harness.page.locator("#discovery-check").is_disabled()
        assert harness.page.locator("#discovery-approve").is_visible()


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
    harness = make_ui(browser, site=mixed_site())
    with run(harness):
        reach_flawed_result(harness)
        harness.fetcher = Hang(mixed_site().pages, hang_on=f"{sites.HOST}/book/{sites.NAMES[3]}/")
        untaken(harness, 0).locator("button", has_text="Correct").click()
        untaken(harness, 0).locator("li", has_text="-books.test").first.locator("input").check()
        harness.page.click("#discovery-check")
        harness.page.wait_for_selector("#discovery-stop", state="visible")
        assert harness.fetcher.reached.wait(10)
        harness.page.click("#discovery-stop")
        harness.page.wait_for_selector("#discovery-stop", state="hidden")
        assert "earlier result is kept" in harness.page.locator("#discovery-notice").inner_text()
        assert harness.page.locator("#discovery-sample tbody tr").count() == 3
        assert harness.page.locator("#discovery-check").is_enabled()          # the answer is still there
