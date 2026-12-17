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
