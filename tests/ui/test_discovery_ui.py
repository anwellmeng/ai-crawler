"""Adding an award in the window: the panel, progress, a question, the sample as text, Approve."""

import json
from unittest.mock import patch

import pytest

from author_crawler import analyze, awards
from author_crawler.scrapers import discover as dsc
from tests import sites
from tests.fakes import FakeFetcher, create_of, fake_anthropic
from tests.unit.test_discover_llm import label_authors
from tests.unit.test_discovering import BYLINE, PAGED, Hang

from .harness import KEY, Harness, launch_chromium


@pytest.fixture(scope="module")
def browser():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        found = launch_chromium(playwright)
        if found is None:
            pytest.skip("no Chromium to run the page in")
        yield found
        found.close()


def make_ui(browser, site=PAGED, key=True, client=None):
    harness = Harness(browser)
    harness.site = site
    harness.fetcher = None
    harness.client = client or fake_anthropic(raises=AssertionError("Claude must not be asked here"))
    if not key:
        harness.keyring.stored.clear()
    return harness


@pytest.fixture
def ui(browser):
    harness = make_ui(browser)
    with run(harness):
        yield harness


def run(harness):
    from contextlib import ExitStack, contextmanager

    @contextmanager
    def go():
        with ExitStack() as stack:
            stack.enter_context(patch.object(dsc, "make_fetcher", side_effect=lambda *a: harness.fetcher or FakeFetcher(harness.site.pages)))
            stack.enter_context(patch.object(analyze, "AsyncAnthropic", harness.client))
            stack.enter_context(harness.running())
            yield
    return go()


def open_add(ui):
    ui.page.wait_for_selector("#add-award")
    ui.page.click("#add-award")
    ui.page.wait_for_selector("#add-panel", state="visible")


def fill_and_start(ui, name="Demo Awards", url=None):
    ui.page.fill("#add-name", name)
    ui.page.fill("#add-url", url or ui.site_url)
    ui.page.click("#add-start")


def test_the_panel_offers_claude_with_its_cost_when_a_key_is_set(ui):
    open_add(ui)
    box = ui.page.locator("#add-claude")
    assert box.is_enabled() and not box.is_checked()
    assert ui.page.locator("#add-cost").inner_text() == ""
    box.check()
    assert ui.page.locator("#add-cost").inner_text() == (
        "Claude may be asked up to 2 questions while working this out; each costs about $0.08 (an estimate).")
    box.uncheck()
    assert ui.page.locator("#add-cost").inner_text() == ""
    ui.page.click("#add-cancel")
    assert ui.page.locator("#add-panel").is_hidden()


def test_the_panel_without_a_key_disables_claude_and_says_why(browser):
    harness = make_ui(browser, key=False)
    with run(harness):
        open_add(harness)
        assert harness.page.locator("#add-claude").is_disabled()
        assert "API key in Settings" in harness.page.locator("#add-claude-note").inner_text()
        assert harness.page.locator("#add-cost").inner_text() == ""


def test_a_bad_address_is_an_error_in_the_panel(ui):
    open_add(ui)
    ui.page.fill("#add-name", "Demo")
    ui.page.fill("#add-url", "nope")
    ui.page.click("#add-start")
    ui.page.wait_for_function("document.getElementById('add-error').textContent.includes('web address')")
    assert ui.page.locator("#discovery").is_hidden()


def test_a_settled_site_shows_findings_a_sample_and_approve_adds_the_award(ui):
    ui.site_url = PAGED.start
    open_add(ui)
    fill_and_start(ui)
    ui.page.wait_for_selector("#discovery-approve", state="visible")
    assert "Demo Awards: Done" in ui.page.locator("#discovery-title").inner_text()
    assert "Claude was not asked: no cost." in ui.page.locator("#discovery-cost").inner_text()
    assert ui.page.locator("#discovery-progress li").count() >= 1
    findings = ui.page.locator("#discovery-findings li").all_inner_texts()
    assert any(f.startswith("A trial run on a sample:") for f in findings)
    rows = ui.page.locator("#discovery-sample tbody tr")
    assert rows.count() == 4
    assert rows.nth(0).locator("td").all_inner_texts()[:2] == ["https://award.test/book/jane-doe/", "https://jane-doe-books.test/"]
    assert ui.page.locator("#discovery-sample a").count() == 0       # plain text, not links
    assert ui.page.locator("#discovery-stop").is_hidden() and ui.page.locator("#discovery-retry").is_hidden()
    ui.page.click("#discovery-approve")
    ui.page.wait_for_selector("#discovery", state="hidden")
    row = ui.page.locator("#award-list > li", has_text="Demo Awards")
    row.wait_for()
    assert "yours" in row.inner_text() and "Added from https://award.test/books/" in row.inner_text()
    assert row.locator("button.collect-open").is_enabled()
    assert (ui.tmp / "awards" / "award.award.json").exists()


def test_discard_saves_nothing(ui):
    ui.site_url = PAGED.start
    open_add(ui)
    fill_and_start(ui)
    ui.page.wait_for_selector("#discovery-discard", state="visible")
    ui.page.click("#discovery-discard")
    ui.page.wait_for_selector("#discovery", state="hidden")
    assert not (ui.tmp / "awards").exists()
    assert ui.page.locator("#award-list > li", has_text="Demo Awards").count() == 0


def answer_question(ui):
    ui.page.wait_for_selector("#discovery-question", state="visible")
    ui.page.wait_for_selector("#discovery-question button.primary")


def test_a_question_is_answered_in_the_page_and_none_of_these_leaves_no_recipe(browser):
    harness = make_ui(browser, site=BYLINE)
    harness.site_url = BYLINE.start
    with run(harness):
        open_add(harness)
        fill_and_start(harness)
        answer_question(harness)
        box = harness.page.locator("#discovery-question")
        go = box.locator("button.primary")
        assert go.is_disabled()                                  # nothing chosen yet
        pages = box.locator("ul.choices")
        for i in range(pages.count()):
            pages.nth(i).locator("li", has_text="None of these").locator("input").check()
        go.click()
        harness.page.wait_for_selector("#discovery-cancel", state="visible")
        assert harness.page.locator("#discovery-approve").is_hidden()
        assert "Nothing is guessed" in harness.page.locator("#discovery-explain").inner_text()
        assert harness.page.locator("#discovery-retry").is_visible()      # a key is set and Claude was not used
        harness.page.click("#discovery-cancel")
        harness.page.wait_for_selector("#discovery", state="hidden")
        assert create_of(harness.client).await_count == 0


def test_the_right_choices_give_a_recipe_the_user_can_approve(browser):
    harness = make_ui(browser, site=BYLINE)
    harness.site_url = BYLINE.start
    with run(harness):
        open_add(harness)
        fill_and_start(harness)
        answer_question(harness)
        box = harness.page.locator("#discovery-question")
        pages_ul = box.locator("ul.choices")
        for i in range(pages_ul.count()):
            options = pages_ul.nth(i).locator("li")
            for j in range(options.count()):
                if "-books.test" in options.nth(j).inner_text():
                    options.nth(j).locator("input").check()
        box.locator("button.primary").click()
        harness.page.wait_for_selector("#discovery-approve", state="visible")
        assert harness.page.evaluate("window.pwned") is None


def test_hostile_link_text_in_a_question_shows_as_text(browser):
    import html as htmllib
    hostile = '<img src=x onerror="window.pwned=1"><b>Visit</b>'
    pages = {}
    for url, html in BYLINE.pages.items():
        pages[url] = html.replace("Jane Doe", htmllib.escape(hostile)) if "/book/" in url else html
    harness = make_ui(browser, site=BYLINE)
    harness.site = type(BYLINE)(pages, BYLINE.start, BYLINE.authors)
    harness.site_url = BYLINE.start
    with run(harness):
        open_add(harness)
        fill_and_start(harness)
        answer_question(harness)
        text = harness.page.locator("#discovery-question").inner_text()
        assert '<img src=x onerror="window.pwned=1"><b>Visit</b>' in text
        assert harness.page.locator("#discovery-question img, #discovery-question b").count() == 0
        assert harness.page.evaluate("window.pwned") is None


def test_claudes_proposal_is_marked_but_needs_the_users_button(browser):
    cls = fake_anthropic(side_effect=label_authors())
    harness = make_ui(browser, site=BYLINE, client=cls)
    harness.site_url = BYLINE.start
    with run(harness):
        open_add(harness)
        harness.page.check("#add-claude")
        fill_and_start(harness)
        answer_question(harness)
        box = harness.page.locator("#discovery-question")
        assert "Claude suggested the marked choices: The byline links to the author's own domain." in box.inner_text()
        assert harness.page.locator("#discovery-title").inner_text().endswith("Working it out")
        go = box.locator("button.primary")
        assert go.is_enabled()                                   # Claude's marks are already chosen
        checked = box.locator("input:checked")
        assert checked.count() == box.locator("ul.choices").count()
        go.click()
        harness.page.wait_for_selector("#discovery-approve", state="visible")
        assert create_of(cls).await_count == 1


def test_stop_ends_the_search_and_saves_nothing(ui):
    ui.site_url = PAGED.start
    ui.fetcher = Hang(PAGED.pages, hang_on=PAGED.start)
    open_add(ui)
    fill_and_start(ui)
    ui.page.wait_for_selector("#discovery-stop", state="visible")
    assert ui.fetcher.reached.wait(10)
    ui.page.click("#discovery-stop")
    ui.page.wait_for_selector("#discovery-stop", state="hidden")
    assert "Stopped" in ui.page.locator("#discovery-title").inner_text()
    assert "Nothing was saved" in ui.page.locator("#discovery-error").inner_text()
    assert ui.page.locator("#discovery-approve").is_hidden()
    assert not (ui.tmp / "awards").exists()
