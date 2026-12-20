"""The app's page in a real browser, talking to a real window_api.Api.

Only what is outside the Api is fake: the keychain, the browser download, the
checks before a run, the pipeline, the file dialog. Nothing here reaches the
network or the Anthropic API.
"""

from __future__ import annotations

import csv
import os
import shutil
import sys
import tempfile
import types
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from author_crawler import analyze, awards, crawl, db, keychain, pipeline, runner, runstate, suppress, window_api

UI_INDEX = Path(window_api.__file__).parent / "ui" / "index.html"
CHROMIUM_FALLBACK = "/opt/pw-browsers/chromium"
KEY = "sk-ant-made-up-0000000000-WXYZ"

# pywebview puts its api on window.pywebview.api; here every call goes to Python's __bridge.
INIT_SCRIPT = ("window.pywebview = { api: new Proxy({}, "
               "{ get: (_, name) => (...args) => window.__bridge(name, args) }) };")


class FakeKeyring(types.ModuleType):
    def __init__(self):
        super().__init__("keyring")
        self.stored = {}

    def get_password(self, service, user):
        return self.stored.get((service, user))

    def set_password(self, service, user, password):
        self.stored[service, user] = password

    def delete_password(self, service, user):
        self.stored.pop((service, user), None)


def launch_chromium(playwright):
    """Playwright's own Chromium, else the one at CHROMIUM_FALLBACK, else None."""
    try:
        return playwright.chromium.launch()
    except Exception:
        pass
    if Path(CHROMIUM_FALLBACK).exists():
        try:
            return playwright.chromium.launch(executable_path=CHROMIUM_FALLBACK)
        except Exception:
            pass
    return None


class Harness:
    def __init__(self, browser):
        self.browser = browser
        self.tmp = Path(tempfile.mkdtemp())
        self.calls: list[str] = []      # every call the page made, by name
        self.fail_calls = 0             # the next N calls raise: the bridge is down
        self.fail_only: set[str] | None = None  # ... only these, if set
        self.install_error: Exception | None = None
        self.preflight_problem: str | None = None
        self.note = ""                  # in the results of a run
        self.sites = "leave"            # what the fake pipeline does with the run's pending sites:
                                        # "leave" them, make them "fail", or make them "ok"
        self.keyring = FakeKeyring()
        self.keyring.stored["Author Crawler", "anthropic-api-key"] = KEY
        self.list_path = self.tmp / "authors.csv"
        self.list_path.write_text("url\nhttps://a.example.com\n")
        self.dialogs: list[str] = []
        self.save_to: Path | None = None  # what the save dialog answers
        self.award_file: Path | None = None  # what the open dialog for an award file answers
        self._stack = ExitStack()

    # ── Fakes ──

    def _install(self, progress):
        progress("| 40% of 100 MiB")
        if self.install_error:
            raise self.install_error

    async def _check_llm(self):
        return self.preflight_problem

    async def _check_browser(self):
        return None

    async def _pipeline(self, csv_path=None, *, out_path=None, on_stage=None, on_batch=None, **kwargs):
        if on_batch and csv_path:
            on_batch(1)
        self._finish_sites(kwargs.get("run_id"))
        if self.note and kwargs.get("run_id"):
            # The results page shows the evaluation's note (PR 2.1), which includes a site's crawl note.
            with db.get_conn() as conn:
                conn.execute("UPDATE authors SET crawl_error = ? WHERE url IN "
                             "(SELECT url FROM run_sites WHERE run_id = ?)", (self.note, kwargs["run_id"]))
        on_stage("export")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["url", "status", "author_emails", "rep_emails", "check_emails", "contact_links", "note"])
            writer.writerow(["https://a.example.com", "ok", "jo@example.com", "", "", "", self.note])
        out_path.with_name(f"{out_path.stem}-hypermail.csv").write_text("email,type\njo@example.com,author\n")
        return 0

    def _finish_sites(self, run_id):
        """Give the run's pending sites an outcome, through the functions the stages use."""
        if run_id is None or self.sites == "leave":
            return
        with db.get_conn() as conn:
            urls = [r["url"] for r in conn.execute(
                "SELECT url FROM authors WHERE crawl_status = 'pending' AND url IN "
                "(SELECT url FROM run_sites WHERE run_id = ?)", (run_id,))]
        for url in urls:
            if self.sites == "fail":
                crawl._mark_crawl_failed(url, "timed out")
            else:
                crawl._mark_crawled(url, "page " * 20, None)
                analyze._mark_done(url, ["jo@example.com"], [], [], [], "ok", "")
        runstate.bind_results(run_id)    # the real pipeline pins just before export

    def _bridge(self, name, args):
        self.calls.append(name)
        if self.fail_calls and (self.fail_only is None or name in self.fail_only):
            self.fail_calls -= 1
            raise RuntimeError("the bridge is down")
        return getattr(self.api, name)(*args)

    def count(self, name: str) -> int:
        return self.calls.count(name)

    # ── Life cycle ──

    @contextmanager
    def running(self):
        """Patch the app's surroundings, start the Api and open the page."""
        with self._stack:
            for p in (patch.dict(sys.modules, {"keyring": self.keyring}),
                      patch.dict(os.environ, {}),
                      patch.object(keychain, "_applied", False),
                      patch.object(db, "DB_PATH", self.tmp / "data" / "x.db"),
                      patch.object(runner, "OUTPUTS_DIR", self.tmp / "outputs"),
                      patch.object(awards, "local_dir", lambda: self.tmp / "awards"),
                      patch.object(suppress, "DO_NOT_EMAIL", self.tmp / "do_not_email.csv"),
                      patch.object(pipeline, "_configure_logging", lambda: None),
                      patch.object(analyze, "check_llm", self._check_llm),
                      patch.object(crawl, "check_browser", self._check_browser),
                      patch.object(runner, "run_pipeline", self._pipeline)):
                self._stack.enter_context(p)
            os.environ.pop(keychain.ENV_VAR, None)
            self.api = window_api.Api(pick_file=lambda: str(self.list_path),
                                      pick_award=lambda: str(self.award_file) if self.award_file else None,
                                      pick_save=lambda name: str(self.save_to) if self.save_to else None,
                                      install=self._install,
                                      awake=_no_sleep_guard)
            self.api._startup()
            self.page = self.browser.new_page()
            try:
                self.page.on("dialog", lambda d: (self.dialogs.append(d.message), d.dismiss()))
                self.page.expose_function("__bridge", self._bridge)
                self.page.add_init_script(INIT_SCRIPT)
                self.page.goto(UI_INDEX.as_uri())
                yield self
            finally:
                self.page.close()
                self.api._shutdown(5)
                for thread in (self.api._setup_thread,):
                    if thread:
                        thread.join(5)
                shutil.rmtree(self.tmp, ignore_errors=True)

    # ── Helpers for tests ──

    def wait(self, expression: str, timeout: float = 8000):
        self.page.wait_for_function(expression, timeout=timeout)

    def in_view(self, selector: str) -> bool:
        """The element is inside the window's visible area (visible is not enough: it may be scrolled away)."""
        return self.page.evaluate("""(sel) => {
            const r = document.querySelector(sel).getBoundingClientRect();
            return r.height > 0 && r.top >= 0 && r.bottom <= window.innerHeight
                && r.left >= 0 && r.right <= window.innerWidth;
        }""", selector)

    def small_window(self):
        self.page.set_viewport_size({"width": 1000, "height": 700})   # the app window's size

    def pinned_run(self, sites, **kwargs) -> int:
        """A finished run with its results pinned and its files written, as the real pipeline
        leaves it (the fake pipeline above pins nothing). Reloads the page so the run shows."""
        from author_crawler import export
        from tests.unit.runfix import make_run
        run_id = make_run(sites, **kwargs)
        out = runner.OUTPUTS_DIR / "runs" / f"run-{run_id}.csv"
        db.update_run(run_id, csv_path=str(out))
        assert export.export(run_id=run_id, out_path=out) == 0
        self.page.reload()
        self.page.wait_for_selector("#setup", state="hidden")
        return run_id

    def open_results(self):
        self.page.click(".tab[data-screen=results]")
        self.wait("!document.getElementById('views').hidden")

    def choose_list(self):
        self.page.click("#choose")
        self.page.wait_for_function("document.getElementById('file-name').textContent === 'authors.csv'")

    def stays_quiet(self, name: str, seconds: float = 1.5) -> bool:
        """True if the page makes no call `name` for `seconds`."""
        before = self.count(name)
        self.page.wait_for_timeout(seconds * 1000)
        return self.count(name) == before


@contextmanager
def _no_sleep_guard():
    yield


