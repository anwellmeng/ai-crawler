"""Results as two linked views, in a real browser against a real Api and a temp database.

Every address is made up (.test).
"""

import csv

import pytest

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


def text(ui, selector):
    return ui.page.locator(selector).inner_text()


def hits(ui, table):
    """The rows the page highlights in a table, as their first text cell."""
    return ui.page.evaluate(
        "(t) => [...document.querySelectorAll(`#${t} tbody tr.hit`)].map((r) => "
        "[...r.cells].map((c) => c.textContent)[t === 'table' ? 0 : 1])", table)


def shown(ui, table):
    return ui.page.evaluate(
        "(t) => [...document.querySelectorAll(`#${t} tbody tr`)].filter((r) => !r.hidden).length", table)


def view_mail(ui):
    ui.page.click("#view-mail")
    ui.wait("!document.getElementById('mail-view').hidden")


def view_sites(ui):
    ui.page.click("#view-sites")
    ui.wait("!document.getElementById('sites-view').hidden")


def mail_row(ui, address):
    return ui.page.locator("#mail-table tbody tr", has=ui.page.locator(f"input[aria-label='{address}']"))


def site_row(ui, url):
    return ui.page.locator("#table tbody tr", has=ui.page.locator(f"td:text-is('{url}')"))


A, B, C = "https://a.test/", "https://b.test/", "https://c.test/"


def two_sites_one_address(ui):
    ui.pinned_run([{"url": A, "author": ["kim@shared.test"]}, {"url": B, "author": ["kim@shared.test"]},
                   {"url": C, "author": ["lee@c.test"]}])
    ui.open_results()


def test_one_address_on_two_sites_view_website_highlights_both(ui):
    two_sites_one_address(ui)
    view_mail(ui)
    assert shown(ui, "mail-table") == 2
    mail_row(ui, "kim@shared.test").locator("button:has-text('View website')").click()
    ui.wait("!document.getElementById('sites-view').hidden")
    assert sorted(hits(ui, "table")) == [A, B]
    assert ui.page.locator("#back").is_visible()

    ui.page.click("#back")
    view_sites(ui)
    site_row(ui, A).locator("button:has-text('View emails')").click()
    ui.wait("!document.getElementById('mail-view').hidden")
    assert hits(ui, "mail-table") == ["kim@shared.test"]
    ui.page.click("#back")
    ui.wait("!document.getElementById('sites-view').hidden")
    site_row(ui, B).locator("button:has-text('View emails')").click()
    assert hits(ui, "mail-table") == ["kim@shared.test"]


def test_two_addresses_on_one_site(ui):
    ui.pinned_run([{"url": A, "author": ["one@a.test"], "rep": ["two@a.test"]}, {"url": B, "author": ["x@b.test"]}])
    ui.open_results()
    site_row(ui, A).locator("button:has-text('View emails')").click()
    ui.wait("!document.getElementById('mail-view').hidden")
    assert sorted(hits(ui, "mail-table")) == ["one@a.test", "two@a.test"]
    for address in ("one@a.test", "two@a.test"):
        mail_row(ui, address).locator("button:has-text('View website')").click()
        ui.wait("!document.getElementById('sites-view').hidden")
        assert hits(ui, "table") == [A]
        ui.page.click("#back")
        ui.wait("!document.getElementById('mail-view').hidden")


def test_a_site_whose_only_address_is_listed_says_why(ui):
    ui.pinned_run([{"url": A, "author": ["gone@a.test"]}, {"url": B, "author": ["x@b.test"]}])
    assert "error" not in ui.api.add_do_not_email("gone@a.test")
    ui.open_results()
    assert "gone@a.test" in text(ui, "#table tbody")           # on screen, marked
    assert "On your do-not-email list" in text(ui, "#table tbody")
    site_row(ui, A).locator("button:has-text('View emails')").click()
    ui.wait("!document.getElementById('mail-view').hidden")
    assert text(ui, "#mail-note") == "No address from this website can be emailed: 1 is on your do-not-email list."
    assert hits(ui, "mail-table") == []
    assert ui.page.locator("input[aria-label='gone@a.test']").count() == 0


def many_sites(ui, n=40):
    sites = [{"url": f"https://s{i:02d}.test/", "author": [f"a{i:02d}@s.test"]} for i in range(n)]
    sites += [{"url": f"https://r{i}.test/", "rep": [f"r{i}@r.test"]} for i in range(5)]
    sites += [{"url": "https://form.test/", "links": ["https://form.test/contact"]}]
    ui.pinned_run(sites)
    ui.open_results()


def test_filters_and_back_restore_the_filter_the_untick_and_the_scroll(ui):
    many_sites(ui)
    ui.page.select_option("#pick-status", "form only")
    assert shown(ui, "table") == 1
    view_mail(ui)
    ui.page.select_option("#mail-type", "author")
    assert shown(ui, "mail-table") == 40
    mail_row(ui, "a03@s.test").locator("input").uncheck()
    ui.page.evaluate("document.getElementById('mail-wrap').scrollTop = 400")
    before = ui.page.evaluate("document.getElementById('mail-wrap').scrollTop")
    assert before > 0

    # dispatched, so that the test's own click doesn't scroll the list first
    mail_row(ui, "a30@s.test").locator("button:has-text('View website')").dispatch_event("click")
    ui.wait("!document.getElementById('sites-view').hidden")
    assert text(ui, "#site-note") == "Showing 1 match your filters hide."
    assert shown(ui, "table") == 2                        # the form-only site, and the one match
    assert hits(ui, "table") == ["https://s30.test/"]

    # wander while away: change the status filter, the mail filter and the mail scroll
    ui.page.select_option("#pick-status", "")
    view_mail(ui)
    ui.page.select_option("#mail-type", "")
    ui.page.evaluate("document.getElementById('mail-wrap').scrollTop = 0")
    ui.page.click("#back")
    ui.wait("!document.getElementById('mail-view').hidden")
    assert ui.page.input_value("#mail-type") == "author"
    assert ui.page.input_value("#pick-status") == "form only"
    assert not mail_row(ui, "a03@s.test").locator("input").is_checked()
    assert ui.page.evaluate("document.getElementById('mail-wrap').scrollTop") == before
    assert hits(ui, "mail-table") == [] and hits(ui, "table") == []
    assert shown(ui, "table") == 1


def test_select_all_shown_changes_only_the_shown_rows(ui):
    many_sites(ui)
    view_mail(ui)
    assert text(ui, "#mail-line") == "45 selected of 45, 0 hidden by filters"
    ui.page.select_option("#mail-type", "author")
    ui.page.click("#mail-none")
    assert text(ui, "#mail-line") == "5 selected of 45, 5 hidden by filters"   # the 5 agents stay ticked
    assert text(ui, "#view-mail") == "Mailing List (5 selected of 45)"
    ui.page.select_option("#mail-type", "")
    ui.page.fill("#mail-search", "r1@")
    ui.page.click("#mail-none")
    assert text(ui, "#mail-line").startswith("4 selected of 45")
    ui.page.fill("#mail-search", "")
    ui.page.select_option("#mail-sel", "off")
    assert shown(ui, "mail-table") == 41
    ui.page.click("#mail-all")
    assert text(ui, "#mail-line").startswith("45 selected of 45")


def test_the_starting_selection(ui):
    from author_crawler import suppress
    ui.pinned_run([{"url": A, "author": ["old@a.test"]}, {"url": B, "author": ["new@b.test"]},
                   {"url": "https://pub.test/books/x", "rep": ["desk@pub.test"]}])
    suppress.record_exported(["old@a.test"], 99)
    ui.open_results()
    view_mail(ui)
    assert not mail_row(ui, "old@a.test").locator("input").is_checked()
    assert mail_row(ui, "new@b.test").locator("input").is_checked()
    assert mail_row(ui, "desk@pub.test").locator("input").is_checked()
    assert "Possible publisher" in mail_row(ui, "desk@pub.test").inner_text()
    assert "Exported before" in mail_row(ui, "old@a.test").inner_text()
    ui.page.select_option("#mail-warn", "exported")
    assert shown(ui, "mail-table") == 1


def test_save_sends_exactly_the_ticked_addresses(ui, tmp_path):
    from author_crawler import db
    ui.pinned_run([{"url": A, "author": ["one@a.test"]}, {"url": B, "author": ["two@b.test"]},
                   {"url": C, "author": ["three@c.test"]}])
    ui.open_results()
    view_mail(ui)
    mail_row(ui, "two@b.test").locator("input").uncheck()
    ui.save_to = tmp_path / "out.csv"
    ui.page.click("#save")
    ui.wait("document.getElementById('results-message').textContent.includes('Saved')")
    with (tmp_path / "out-hypermail.csv").open(newline="") as f:
        assert sorted(r["email"] for r in csv.DictReader(f)) == ["one@a.test", "three@c.test"]
    with db.get_conn() as conn:
        recorded = sorted(r["address"] for r in conn.execute("SELECT address FROM export_recipients"))
    assert recorded == ["one@a.test", "three@c.test"]
    assert "(2 addresses)" in text(ui, "#results-message")
    # the page reloaded the review: the saved ones now say so, and the selection is kept
    ui.wait("document.querySelectorAll('#mail-table .badge').length >= 2")
    assert "Exported before" in mail_row(ui, "one@a.test").inner_text()
    assert not mail_row(ui, "two@b.test").locator("input").is_checked()


def test_the_selection_survives_a_reload_of_the_results(ui):
    two_sites_one_address(ui)
    view_mail(ui)
    mail_row(ui, "lee@c.test").locator("input").uncheck()
    ui.page.click(".tab[data-screen=run]")
    ui.open_results()
    view_mail(ui)
    assert not mail_row(ui, "lee@c.test").locator("input").is_checked()


def test_html_in_data_is_shown_as_text(ui):
    html = "<img src=x onerror=alert(1)>"
    ui.pinned_run([{"url": A, "author": ["a@a.test"], "links": [f"https://a.test/{html}"],
                    "sources": [(f"https://award.test/{html}", html)]}])
    ui.open_results()
    assert html in text(ui, "#table tbody")
    view_mail(ui)
    ui.page.fill("#mail-search", html)
    ui.page.wait_for_timeout(300)
    assert ui.page.locator("#screen-results img").count() == 0
    assert ui.dialogs == []


def test_sorting_reorders_without_rebuilding(ui):
    many_sites(ui, 3)
    ui.page.evaluate("window.__row = document.querySelector('#table tbody tr')")
    ui.page.click("#table th button[data-key=url]")
    ui.page.click("#table th button[data-key=url]")
    first = ui.page.evaluate("document.querySelector('#table tbody tr td').textContent")
    assert first == "https://s02.test/"
    assert ui.page.evaluate("document.contains(window.__row)")  # the same row elements, only moved
