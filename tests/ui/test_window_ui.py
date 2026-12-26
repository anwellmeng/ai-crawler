"""The page against a real Api, in a real browser (skipped where there is none)."""

import unittest

import pytest

from .harness import KEY, Harness, launch_chromium

NO_ENGINE = "Lost contact with the app's engine."
REJECTED = ("Test call to claude-haiku-5-5 failed: Error code: 401 - {'type': 'error', 'error': "
            "{'type': 'authentication_error', 'message': 'invalid x-api-key'}}")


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


def test_failed_browser_download_is_shown_and_can_be_retried(browser):
    harness = Harness(browser)
    harness.install_error = RuntimeError("Could not download the browser: getaddrinfo ENOTFOUND cdn.example.com")
    with harness.running():
        page = harness.page
        page.wait_for_selector("#setup-problem button:has-text('Retry download')")
        assert "could not be downloaded" in text(harness, "#setup-problem")
        assert page.locator("#setup-bar").is_hidden()
        assert harness.page.locator("#start").is_disabled()
        assert text(harness, "#start-why")
        assert harness.stays_quiet("get_state")

        harness.install_error = None
        page.click("#setup-problem button:has-text('Retry download')")
        page.wait_for_selector("#setup", state="hidden")
        harness.choose_list()
        harness.wait("!document.getElementById('start').disabled")


def test_rejected_key_ends_the_run_and_can_be_fixed(ui):
    page = ui.page
    ui.preflight_problem = REJECTED
    page.wait_for_selector("#setup", state="hidden")
    ui.choose_list()
    ui.wait("!document.getElementById('start').disabled")
    page.click("#start")
    page.wait_for_selector("#current-problem button:has-text('Open Settings')")
    assert "did not accept the API key" in text(ui, "#current-problem")
    title = text(ui, "#current-title")
    assert "Did not finish" in title and "Running" not in title
    # The error shows while the run's thread is still finishing, so the page polls until the thread is gone;
    # Start comes back only after that last poll. Then polling must stop for good.
    ui.wait("!document.getElementById('start').disabled")
    assert ui.stays_quiet("get_status")
    ui.wait("document.querySelectorAll('#runs > li').length === 1")
    assert "did not accept the API key" in text(ui, "#runs")
    # The raw reason is behind "Show details", with the page's own text only.
    page.click("#current-problem button:has-text('Show details')")
    assert "authentication_error" in text(ui, "#current-problem pre")

    page.click("#current-problem button:has-text('Open Settings')")
    assert page.locator("#screen-settings").is_visible()
    assert page.evaluate("document.activeElement.id") == "key-input"
    new_key = KEY.replace("WXYZ", "ABCD")
    page.fill("#key-input", new_key)
    page.press("#key-input", "Enter")
    ui.wait("document.getElementById('key-message').textContent === 'Key saved.'")
    assert ui.keyring.stored["Author Crawler", "anthropic-api-key"] == new_key

    page.click(".tab[data-screen=run]")
    ui.preflight_problem = None
    ui.wait("!document.getElementById('start').disabled")
    page.click("#start")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")
    assert page.locator("#current-problem").inner_text() == ""


def test_lost_bridge_shows_a_banner_and_recovers(ui):
    page = ui.page
    page.wait_for_selector("#setup", state="hidden")
    assert ui.stays_quiet("get_status", 0.5)
    ui.choose_list()
    ui.fail_only, ui.fail_calls = {"get_status"}, 5
    page.click("#start")
    page.wait_for_selector("#bridge-lost", state="visible", timeout=15000)
    assert NO_ENGINE in text(ui, "#bridge-lost")
    assert "Finished websites are saved" in text(ui, "#bridge-lost")
    assert ui.fail_calls == 0
    assert ui.stays_quiet("get_status")

    page.click("#bridge-retry")
    page.wait_for_selector("#bridge-lost", state="hidden")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")


def test_a_note_with_html_is_shown_as_text(ui):
    page = ui.page
    ui.note = "<img src=x onerror=alert(1)>"
    page.wait_for_selector("#setup", state="hidden")
    ui.choose_list()
    ui.wait("!document.getElementById('start').disabled")
    page.click("#start")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")
    ui.wait("document.querySelectorAll('#runs button').length > 0")
    page.click(".tab[data-screen=results]")
    page.wait_for_selector("#table", state="visible")
    assert ui.note in text(ui, "#table tbody")
    assert page.locator("#table img").count() == 0
    page.wait_for_timeout(300)
    assert ui.dialogs == []


if __name__ == "__main__":
    unittest.main()


def test_a_history_note_is_shown_in_previous_runs_as_text(ui):
    from author_crawler import db
    page = ui.page
    page.wait_for_selector("#setup", state="hidden")
    ui.choose_list()
    ui.wait("!document.getElementById('start').disabled")
    page.click("#start")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")
    ui.wait("document.querySelectorAll('#runs > li').length === 1")
    note = "This run's list was rebuilt from older records: <b>bold</b>."
    db.update_run(1, history_note=note)
    page.evaluate("refreshRuns()")
    ui.wait("document.getElementById('runs').textContent.includes('rebuilt from older records')")
    assert note in text(ui, "#runs")
    assert page.locator("#runs b").count() == 0


def finish_a_run(ui):
    page = ui.page
    page.wait_for_selector("#setup", state="hidden")
    ui.choose_list()
    ui.wait("!document.getElementById('start').disabled")
    page.click("#start")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")
    ui.wait("document.querySelectorAll('#runs > li').length === 1")


def test_retry_failed_websites_runs_a_pass_and_the_counts_update(ui):
    page = ui.page
    ui.sites = "fail"
    finish_a_run(ui)
    ui.wait("document.getElementById('runs').textContent.includes('1 failed')")
    assert text(ui, "#runs .sites-line") == "1 failed"
    page.wait_for_selector("#runs button:has-text('Retry failed websites (1)')")
    assert page.locator("#runs button:has-text('Resume')").count() == 0
    assert page.locator("#runs button:has-text('Refresh all')").count() == 0

    ui.sites = "ok"
    page.click("#runs button:has-text('Retry failed websites (1)')")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")
    ui.wait("document.querySelectorAll('#runs button').length > 0 && "
            "!document.getElementById('runs').textContent.includes('failed')")
    assert page.locator("#runs .sites-line").count() == 0
    assert page.locator("#runs button:has-text('Retry failed')").count() == 0
    page.wait_for_selector("#runs button:has-text('Refresh all…')")
    assert ui.count("retry") == 1


def test_refresh_all_asks_inline_and_cancel_does_nothing(ui):
    page = ui.page
    ui.sites = "ok"
    finish_a_run(ui)
    page.click("#runs button:has-text('Refresh all…')")
    page.wait_for_selector("#runs .confirm")
    assert text(ui, "#runs .confirm").startswith("Fetch all 1 websites again? Claude cost is added to this run.")
    page.click("#runs .confirm button:has-text('Cancel')")
    assert page.locator("#runs .confirm").count() == 0
    page.wait_for_timeout(300)
    assert ui.count("refresh") == 0 and ui.dialogs == []

    page.click("#runs button:has-text('Refresh all…')")
    page.click("#runs .confirm button:has-text('Refresh')")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")
    ui.wait("document.querySelectorAll('#runs button').length > 0")
    assert ui.count("refresh") == 1
    assert ui.dialogs == []


def test_results_show_when_each_site_was_checked_and_refresh_one(ui):
    from author_crawler import db
    page = ui.page
    ui.sites = "ok"
    finish_a_run(ui)
    html = "<img src=x onerror=alert(1)>"
    with db.get_conn() as c:
        c.execute("UPDATE run_sites SET refresh_error = ?", (f"2026-03-04: {html}",))
    page.click(".tab[data-screen=results]")
    page.wait_for_selector("#table", state="visible")
    ui.wait("document.querySelectorAll('#table tbody tr').length === 1")
    checked = page.locator("#table tbody tr td").nth(6).inner_text()
    assert len(checked) == 10 and checked[4] == "-"       # a date, as text
    assert "Refresh failed: 2026-03-04: " + html in text(ui, "#table tbody")
    assert page.locator("#table img").count() == 0
    page.wait_for_timeout(300)
    assert ui.dialogs == []

    page.click("#table tbody button:has-text('Refresh')")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")
    assert ui.count("refresh") == 1
    assert page.locator("#screen-run").is_visible()


# ── The review before a run, and the reuse age ──

SITE_A, SITE_B = "https://a.example.com", "https://b.example.com"


def use_list(ui, *cells):
    ui.list_path.write_text("url\n" + "".join(f"{c}\n" for c in cells))


def aged_results(ui, *cells):
    """Run once on `cells`, then make every stored result 200 days old."""
    from datetime import datetime, timedelta, timezone
    from author_crawler import db
    ui.sites = "ok"
    use_list(ui, *cells)
    ui.page.wait_for_selector("#setup", state="hidden")
    ui.choose_list()
    ui.wait("!document.getElementById('start').disabled")
    ui.page.click("#start")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")
    # Noon, local: ages count calendar days, and late in the evening a clock change would make it 199.
    noon = (datetime.now() - timedelta(days=200)).replace(hour=12)
    old = noon.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db.get_conn() as c:
        c.execute("UPDATE site_results SET crawled_at = ?", (old,))
    ui.page.click("#choose")
    ui.wait("document.getElementById('review-older').hidden === false")


def test_the_review_shows_the_summary_and_the_problems_as_text(ui):
    page = ui.page
    html = "<img src=x onerror=alert(1)>"
    use_list(ui, SITE_A, html, *[f"bad {i}" for i in range(11)])
    page.wait_for_selector("#setup", state="hidden")
    ui.choose_list()
    ui.wait("!document.getElementById('review').hidden")
    assert text(ui, "#review-summary") == "1 website: 1 new"
    assert text(ui, "#review-unusable") == "12 lines could not be used"
    assert page.locator("#review-lines li").count() == 10
    assert f"Line 3: {html}" in text(ui, "#review-lines")
    assert page.locator("#review img").count() == 0
    assert text(ui, "#review-more") == "and 2 more"
    assert page.locator("#review-older").is_hidden()
    assert not page.locator("#start").is_disabled()          # nothing older: no choice needed
    assert ui.dialogs == []


def test_start_waits_for_a_choice_about_older_results(ui):
    page = ui.page
    aged_results(ui, SITE_A, SITE_B)
    assert text(ui, "#review-summary") == "2 websites: 2 older than 180 days"
    assert text(ui, "#review-older-line") == "2 websites have a result older than 180 days."
    assert page.locator("#start").is_disabled()
    assert text(ui, "#start-why") == "Choose what to do with the older results."
    page.click("#older-none")
    assert not page.locator("#start").is_disabled()
    assert page.get_attribute("#older-none", "aria-pressed") == "true"
    page.click("#older-some")
    assert page.locator("#older-list li").count() == 2
    assert "200 days" in text(ui, "#older-list")
    assert page.locator("#older-list input:checked").count() == 0
    assert page.locator("#start").is_disabled()
    assert text(ui, "#start-why") == "Tick the websites to refresh, or choose Reuse all."
    page.locator("#older-list input").first.check()
    assert not page.locator("#start").is_disabled()
    page.locator("#older-list input").first.uncheck()
    assert page.locator("#start").is_disabled()
    page.click("#older-all")
    assert page.locator("#older-list").is_hidden()
    assert ui.dialogs == []


def test_choose_websites_refreshes_only_the_ticked_one(ui):
    from author_crawler import db
    page = ui.page
    aged_results(ui, SITE_A, SITE_B)
    with db.get_conn() as c:
        before = {r["url"]: r["id"] for r in c.execute("SELECT url, id FROM site_results")}
    page.click("#older-some")
    page.locator("#older-list li", has_text=SITE_B).locator("input").check()
    page.click("#start")
    ui.wait("document.getElementById('current-title').textContent.includes('Finished')")
    with db.get_conn() as c:
        run_id = c.execute("SELECT MAX(id) FROM runs").fetchone()[0]
        pins = {r["url"]: r["result_id"] for r in c.execute(
            "SELECT url, result_id FROM run_sites WHERE run_id = ?", (run_id,))}
    assert pins[SITE_A] == before[SITE_A]          # reused: the old result
    assert pins[SITE_B] > before[SITE_B]           # refreshed: a newer one
    assert ui.count("start_reviewed") == 2 and ui.dialogs == []


def test_cancel_clears_the_review_and_the_chosen_list(ui):
    page = ui.page
    use_list(ui, SITE_A)
    page.wait_for_selector("#setup", state="hidden")
    assert page.locator("#cancel-review").is_hidden()
    ui.choose_list()
    ui.wait("!document.getElementById('review').hidden")
    page.click("#cancel-review")
    ui.wait("document.getElementById('review').hidden")
    assert text(ui, "#file-name") == "No list chosen"
    assert page.locator("#start").is_disabled() and text(ui, "#start-why") == "Choose a list first."
    assert page.locator("#cancel-review").is_hidden()
    assert ui.count("cancel_preview") == 1 and ui.count("start_reviewed") == 0


def test_the_settings_card_saves_the_reuse_age(ui):
    page = ui.page
    page.wait_for_selector("#setup", state="hidden")
    page.click(".tab[data-screen=settings]")
    ui.wait("document.getElementById('reuse-days').value === '180'")
    page.fill("#reuse-days", "30")
    page.click("#reuse-save")
    ui.wait("document.getElementById('reuse-message').textContent === 'Saved.'")
    assert ui.api.get_settings() == {"reuse_days": 30}
    page.fill("#reuse-days", "0")
    page.click("#reuse-save")
    ui.wait("document.getElementById('reuse-message').className === 'error'")
    assert "whole number" in text(ui, "#reuse-message")
    assert ui.api.get_settings() == {"reuse_days": 30}
    page.click(".tab[data-screen=run]")
    page.click(".tab[data-screen=settings]")
    ui.wait("document.getElementById('reuse-days').value === '30'")


def test_results_show_the_effective_status_after_a_list_change(ui):
    from author_crawler import db, export, runner
    from tests.unit.runfix import make_run

    page = ui.page
    page.wait_for_selector("#setup", state="hidden")
    # A finished run with a stored list, as the real pipeline leaves it (the harness's fake pipeline has none).
    run_id = make_run([{"url": "https://a.example.com", "author": ["jo@example.com"]}])
    out = runner.OUTPUTS_DIR / "runs" / f"run-{run_id}.csv"
    db.update_run(run_id, csv_path=str(out))
    assert export.export(run_id=run_id, out_path=out) == 0
    page.reload()
    page.wait_for_selector("#setup", state="hidden")
    page.click(".tab[data-screen=results]")
    page.wait_for_selector("#table", state="visible")
    assert "Ready to email" in text(ui, "#table tbody")

    assert "error" not in ui.api.add_do_not_email("jo@example.com")
    page.click(".tab[data-screen=run]")
    page.click(".tab[data-screen=results]")
    ui.wait("document.querySelector('#table tbody').textContent.includes('Do not email') "
            "&& !document.querySelector('#table tbody').textContent.includes('Ready to email')")
    assert "Ready to email" not in text(ui, "#table tbody")


def test_start_shows_the_progress_card_in_the_window(ui):
    page = ui.page
    page.wait_for_selector("#setup", state="hidden")
    ui.small_window()
    ui.choose_list()
    ui.wait("!document.getElementById('start').disabled")
    page.click("#start")
    page.wait_for_selector("#current", state="visible")
    assert ui.in_view("#current")
