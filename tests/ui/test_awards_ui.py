"""The Award Library card in the Run tab."""

import json

import pytest

from author_crawler import awards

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
    with harness.running():
        yield harness


def local_award(ui, award_id, name, **over):
    site = "https://awards.example.com"
    data = {"format": "author-crawler-award", "version": 1, "id": award_id, "name": name, "site": site,
            "recipe": {"name": "demo", "site": site, "seeds": {"urls": [site + "/2024"]},
                       "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "Website"}}}}
    data.update(over)
    folder = ui.tmp / "awards"
    folder.mkdir(exist_ok=True)
    (folder / f"{award_id}.award.json").write_text(json.dumps(data), encoding="utf-8")


def reload(ui):
    ui.page.reload()
    ui.page.wait_for_selector("#setup", state="hidden")
    ui.wait("document.getElementById('awards-empty').hidden")


def test_the_card_lists_the_six_with_their_editions(ui):
    ui.wait("document.querySelectorAll('#award-list > li').length === 6")
    rows = ui.page.locator("#award-list > li")
    text = rows.all_inner_texts()
    assert [t.split("\n")[0].split(" · ")[0] for t in text] == [
        "The BookFest", "IBPA Book Awards", "National Indie Excellence Awards",
        "Mom's Choice Awards store", "NAIWE", "Page Turner Awards"]
    assert "14 editions: Spring 2026 to Fall 2020" in text[0]
    assert "Sampled on the live site" in text[0] and "Not checked yet" in text[1]
    assert "Needs its start pages." in text[1] and "Needs its start pages." in text[4]
    assert "7 editions: 19th to 13th" in text[2]
    assert "1 edition: All pages" in text[3]
    assert "4 editions: 2022 to 2025" in text[5]
    assert all("Never collected" in t for t in text)
    assert "built in" in text[0]
    assert ui.page.locator("#awards").inner_text().rstrip().endswith("Collecting from an award comes in the next update.")
    assert ui.count("list_awards") == 1


def test_editions_expand_to_the_full_list(ui):
    ui.wait("document.querySelectorAll('#award-list > li').length === 6")
    page_turner = ui.page.locator("#award-list > li").nth(5)
    assert page_turner.locator("ul.editions").is_hidden()
    page_turner.locator("button", has_text="Editions").click()
    items = page_turner.locator("ul.editions li").all_inner_texts()
    assert items == [f"{y}: never collected" for y in ("2022", "2023", "2024", "2025")]
    page_turner.locator("button", has_text="Editions").click()
    assert page_turner.locator("ul.editions").is_hidden()
    # an input award has no editions to expand (only Share… and Collect…)
    assert ui.page.locator("#award-list > li").nth(1).locator("button").all_inner_texts() == ["Share…", "Collect…"]


def test_an_award_name_holding_html_shows_as_text(ui):
    local_award(ui, "sneaky", '<img src=x onerror="window.pwned=1"><b>Bold</b>')
    reload(ui)
    ui.wait("document.querySelectorAll('#award-list > li').length === 7")
    row = ui.page.locator("#award-list > li").nth(6)
    assert row.inner_text().startswith('<img src=x onerror="window.pwned=1"><b>Bold</b>')
    assert row.locator("img, b").count() == 0
    assert ui.page.evaluate("window.pwned") is None


def test_a_problem_line_shows_and_the_others_still_list(ui):
    (ui.tmp / "awards").mkdir()
    (ui.tmp / "awards" / "broken.award.json").write_text(json.dumps({"format": "author-crawler-award",
                                                                      "version": 2}), encoding="utf-8")
    reload(ui)
    ui.wait("document.querySelectorAll('#award-problems > li').length === 1")
    assert ui.page.locator("#award-problems > li").inner_text() == (
        "broken.award.json: This award was made by a newer version of the app.")
    assert ui.page.locator("#award-list > li").count() == 6


def test_collected_editions_show_their_date_and_yield(ui):
    from author_crawler import db
    with db.get_conn() as conn:
        conn.execute("INSERT INTO collections (award_id, edition_key, started_at, finished_at, state, sites) "
                     "VALUES ('pageturner', '2024', '2026-12-01T09:00:00', '2026-12-01T09:30:00', 'complete', 42)")
        conn.execute("INSERT INTO collections (award_id, edition_key, finished_at, state, sample, sites) "
                     "VALUES ('pageturner', '2025', '2026-12-05T09:30:00', 'complete', 1, 7)")
    reload(ui)
    row = ui.page.locator("#award-list > li").nth(5)
    assert "Last collected 2026-12-01, 42 websites" in row.inner_text()
    row.locator("button", has_text="Editions").click()
    items = row.locator("ul.editions li").all_inner_texts()
    assert items[2] == "2024: 2026-12-01, 42 websites" and items[3] == "2025: never collected"


def test_a_failed_load_says_so(ui):
    ui.fail_calls = 1
    ui.fail_only = {"list_awards"}
    ui.page.reload()
    ui.wait("document.getElementById('awards-empty').textContent === 'Lost contact with the app.'")
    assert not ui.page.locator("#awards-empty").is_hidden()
