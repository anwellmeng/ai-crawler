"""Several awards in the window: Collect selected, per-award progress, Retry, Review selected."""

from unittest.mock import patch

import pytest

from author_crawler import awards, db
from author_crawler.awards import load_award
from author_crawler.scrapers import engine
from tests.fakes import FakeFetcher
from tests.unit.test_collect import SITE, make_award, pages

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


def second_award():
    data = awards.award_to_dict(make_award(award_id="other", keys=("2025", "2026")))
    data["name"] = "Other Awards"
    return load_award(data)


def q(sql):
    with db.get_conn() as conn:
        return [tuple(r) for r in conn.execute(sql)]


def row(ui, name):
    return ui.page.locator("#award-list > li", has_text=name).first


class Seed:
    def __init__(self, ui):
        self.ui = ui

    def collection(self, award, edition, state, urls=(), error=None):
        with db.get_conn() as conn:
            cid = conn.execute(
                "INSERT INTO collections (award_id, edition_key, started_at, finished_at, state, sites, error, job) "
                "VALUES (?, ?, '2026-01-02T03:04:05', '2026-01-02T03:10:00', ?, ?, ?, ?)",
                (award, edition, state, len(urls), error, f"job-{award}{edition}{state}")).lastrowid
            for i, url in enumerate(urls):
                conn.execute("INSERT INTO collection_sites VALUES (?, ?, ?, ?)", (cid, url, f"{SITE}/p{i + 1}", i))
        return cid


@pytest.fixture
def ui(browser):
    harness = Harness(browser)
    harness.fetcher = FakeFetcher(pages())
    (harness.tmp / "awards").mkdir()
    awards.save_award(make_award(keys=("2024", "2025", "2026")), harness.tmp / "awards" / "demo.award.json")
    awards.save_award(second_award(), harness.tmp / "awards" / "other.award.json")
    with patch.object(engine, "make_fetcher", side_effect=lambda *a: harness.fetcher):
        with harness.running():
            harness.page.wait_for_function("document.querySelectorAll('#award-list > li').length === 7")
            yield harness


def tick(ui, *names):
    for name in names:
        row(ui, name).locator("input.award-pick").check()


def reload(ui):
    ui.page.reload()
    ui.page.wait_for_selector("#setup", state="hidden")
    ui.wait("document.querySelectorAll('#award-list > li').length === 7")


def test_collect_selected_shows_a_block_per_award_with_its_modes_and_counts(ui):
    Seed(ui).collection("demo", "2024", "complete", ["https://jane-doe-books.test/"])
    reload(ui)
    assert ui.page.locator("#collect-selected").is_disabled()
    tick(ui, "Demo Awards", "Other Awards")
    ui.page.click("#collect-selected")
    blocks = ui.page.locator("#multi-panel .multi-block")
    assert blocks.count() == 2
    assert blocks.nth(0).locator("li", has_text="").all_inner_texts()[:3] == ["All editions", "New editions only", "Choose editions"]
    # New editions only is the default: demo has 2025 and 2026 left, other has two
    assert blocks.nth(0).locator(".edition-count").inner_text() == "2 editions will be collected"
    assert blocks.nth(1).locator(".edition-count").inner_text() == "2 editions will be collected"
    blocks.nth(0).locator("li", has_text="All editions").locator("input").check()
    assert blocks.nth(0).locator(".edition-count").inner_text() == "3 editions will be collected"
    assert blocks.nth(0).locator("ul.again li").all_inner_texts() == [
        "Year 2024: collected on 2026-01-02 (1 site): will be collected again"]
    blocks.nth(0).locator("li", has_text="Choose editions").locator("input").check()
    assert blocks.nth(0).locator("p.warn").inner_text() == "Choose at least one edition."
    assert ui.page.locator("#multi-start").is_disabled()
    blocks.nth(0).locator("ul.choices label", has_text="Year 2026").locator("input").check()
    assert blocks.nth(0).locator(".edition-count").inner_text() == "1 edition will be collected"
    assert ui.page.locator("#multi-start").is_enabled()


def test_new_editions_only_with_everything_collected_says_so_and_blocks_start(ui):
    for key in ("2025", "2026"):
        Seed(ui).collection("other", key, "complete", ["https://jane-doe-books.test/"])
    reload(ui)
    tick(ui, "Other Awards")
    ui.page.click("#collect-selected")
    block = ui.page.locator("#multi-panel .multi-block").first
    assert block.locator("p.warn").inner_text() == "Every edition of Other Awards has been collected. Choose editions to collect one again."
    assert ui.page.locator("#multi-start").is_disabled()


def test_an_award_that_needs_start_pages_blocks_start(ui):
    tick(ui, "IBPA Book Awards")
    ui.page.click("#collect-selected")
    assert "Needs its start pages" in ui.page.locator("#multi-panel .multi-block p.warn").inner_text()
    assert ui.page.locator("#multi-start").is_disabled()


def test_collecting_two_awards_shows_progress_per_award_and_offers_the_review(ui):
    tick(ui, "Demo Awards", "Other Awards")
    ui.page.click("#collect-selected")
    ui.page.locator("#multi-panel .multi-block").nth(0).locator("li", has_text="Choose editions").locator("input").check()
    ui.page.locator("#multi-panel .multi-block").nth(0).locator("ul.choices label", has_text="Year 2024").locator("input").check()
    ui.page.click("#multi-start")
    ui.page.wait_for_selector("#collection-review", state="visible")
    assert "2 awards: Finished" in ui.page.locator("#collection-title").inner_text()
    awards_ = ui.page.locator("#collection-awards > li")
    assert awards_.count() == 2
    first, second = awards_.all_inner_texts()
    assert first.startswith("Demo Awards Done") and "Year 2024" in first and "Complete" in first
    assert second.startswith("Other Awards Done") and "Year 2025" in second and "Year 2026" in second
    assert ui.page.locator("#collection-editions").is_hidden()
    assert "websites found." in ui.page.locator("#collection-summary").inner_text()
    ui.page.click("#collection-review")
    ui.page.wait_for_selector("#review", state="visible")
    source = ui.page.locator("#review-from").inner_text()
    assert source.startswith("From: Demo Awards: Year 2024 (complete") and " + Other Awards: Year 2025" in source
    assert len(q("SELECT DISTINCT job FROM collections")) == 1


def test_retry_appears_for_a_partial_latest_attempt_and_collects_that_one_edition(ui):
    Seed(ui).collection("demo", "2024", "complete", ["https://jane-doe-books.test/"])
    Seed(ui).collection("demo", "2024", "partial", ["https://jane-doe-books.test/"], error="12 pages could not be read.")
    reload(ui)
    demo = row(ui, "Demo Awards")
    demo.locator("button", has_text="Editions").click()
    items = demo.locator("ul.editions li")
    first = items.nth(0)
    assert "Year 2024: 2026-01-02, 1 websites" in first.inner_text()
    assert "Last try 2026-01-02: partial, 12 pages couldn't be read" in first.inner_text()
    assert "12 pages could not be read." in first.locator(".attempt-error").inner_text()
    assert items.nth(1).locator("button.retry-edition").count() == 0
    before = len(q("SELECT id FROM collections"))
    first.locator("button.retry-edition").click()
    ui.page.wait_for_selector("#collection-review", state="visible")
    rows = q("SELECT award_id, edition_key, state FROM collections ORDER BY id")
    assert len(rows) == before + 1
    assert rows[-1] == ("demo", "2024", "complete")
    reload(ui)
    demo = row(ui, "Demo Awards")
    demo.locator("button", has_text="Editions").click()
    assert demo.locator("ul.editions li").nth(0).locator("button.retry-edition").count() == 0   # complete again


def test_review_selected_opens_one_review_with_both_awards_in_its_source(ui):
    Seed(ui).collection("demo", "2024", "complete", ["https://jane-doe-books.test/", "https://sam-roe.test/"])
    Seed(ui).collection("other", "2025", "partial", ["https://jane-doe-books.test/"], error="1 page could not be read.")
    reload(ui)
    tick(ui, "Demo Awards", "Other Awards")
    assert ui.page.locator("#review-selected").is_enabled()
    ui.small_window()
    ui.page.locator("#review-selected").scroll_into_view_if_needed()
    ui.page.click("#review-selected")
    ui.page.wait_for_selector("#review", state="visible")
    ui.wait("document.getElementById('review-summary').textContent !== ''")
    assert ui.in_view("#review")
    source = ui.page.locator("#review-from").inner_text()
    assert "Demo Awards: Year 2024 (complete, 2 websites)" in source and "Other Awards: Year 2025 (partial, 1 website" in source
    assert "2 websites: 2 new" in ui.page.locator("#review-summary").inner_text()


def test_review_selected_is_disabled_with_the_reason_for_an_uncollected_edition(ui):
    Seed(ui).collection("demo", "2024", "complete", ["https://jane-doe-books.test/"])
    reload(ui)
    demo = row(ui, "Demo Awards")
    tick(ui, "Demo Awards")
    demo.locator("button", has_text="Editions").click()
    demo.locator("ul.editions li").nth(1).locator("input.edition-pick").check()    # 2025: never collected
    assert ui.page.locator("#review-selected").is_disabled()
    assert ui.page.locator("#select-note").inner_text() == "Demo Awards Year 2025 hasn't been collected yet."
    demo.locator("ul.editions li").nth(1).locator("input.edition-pick").uncheck()
    demo.locator("ul.editions li").nth(0).locator("input.edition-pick").check()
    assert ui.page.locator("#review-selected").is_enabled()
