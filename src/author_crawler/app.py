"""Desktop app shell: a pywebview window around the pipeline code.

Step 1 of the app: prove that the packaged program can open a window, install
its browser, crawl one page and ask Claude about it. `--self-check URL` does
the same without a window and prints JSON.

The environment must be set up before crawl4ai, Playwright, tiktoken or the
crawl/analyze modules are imported, because they read their folders at import.
That is why every one of those imports sits inside a function here.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

APP_NAME = "Author Crawler"

_PAGE = """<!doctype html><meta charset="utf-8"><title>Author Crawler</title>
<body style="font: 15px system-ui; margin: 24px">
<input id="url" size="40" placeholder="https://example.com"> <button id="go">Check</button>
<pre id="out" style="white-space: pre-wrap"></pre>
<script>
document.getElementById("go").onclick = async () => {
  const out = document.getElementById("out");
  out.textContent = "Working...";
  const result = await window.pywebview.api.check(document.getElementById("url").value);
  out.textContent = JSON.stringify(result, null, 2);
};
</script>"""


def app_home() -> Path:
    override = os.environ.get("AUTHOR_CRAWLER_HOME")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / APP_NAME
    return Path.home() / "Library" / "Application Support" / APP_NAME


def setup_environment() -> Path:
    """Create the app folder and point the libraries' folders into it."""
    home = app_home()
    home.mkdir(parents=True, exist_ok=True)
    os.environ["AUTHOR_CRAWLER_HOME"] = str(home)  # config reads it at import: data/ and logs/ go here
    # Set, not defaulted: a variable from the user's shell must not move the browser.
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(home / "browsers")
    os.environ["CRAWL4_AI_BASE_DIRECTORY"] = str(home)  # crawl4ai adds ".crawl4ai" itself
    os.environ["TIKTOKEN_CACHE_DIR"] = str(home / "tiktoken")
    return home


def install_browser(progress: Callable[[str], None] = lambda line: None) -> None:
    """Make sure Chromium is installed, downloading it on first launch.

    crawl4ai launches with channel="chromium", which is Playwright's full
    Chromium (new headless mode), not the headless shell. So only that is
    installed. Playwright skips the download when the right version is there.
    """
    from playwright._impl._driver import compute_driver_executable, get_driver_env

    node, cli = compute_driver_executable()
    process = subprocess.Popen(
        [node, cli, "install", "--no-shell", "chromium"],
        env=get_driver_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",  # its progress bar is not ASCII
    )
    lines = []
    for line in process.stdout:
        line = line.strip()
        if line:
            lines.append(line)
            progress(line)
    if process.wait() != 0:
        # Node prints "Error: <reason>" and then a stack trace.
        reason = next((line for line in lines if line.startswith("Error: ")), " ".join(lines[-3:]))
        raise RuntimeError(f"Could not download the browser: {reason[:300]}")


def _crawl(url: str) -> tuple[str | None, str | None]:
    """Load one site through the pipeline's own crawl code. Returns (markdown, note)."""
    from .crawl import _crawl_one, _run_browser

    done = []
    asyncio.run(_run_browser([url], _crawl_one, done.append, 1))
    _, markdown, note = done[0]
    return markdown, note


def _ask_claude(markdown: str) -> tuple[object, list[str]]:
    """The pipeline's own request, reply parsing and email checks, minus the database."""
    from .analyze import (
        LLM_TOKEN_LIMIT, _create_with_retry, _parse_response, _reply_text, _token_count,
        _truncate, make_client,
    )
    from .emails import sort_emails

    client = make_client()
    if client is None:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")

    async def ask():
        try:
            text = markdown
            if _token_count(text) > LLM_TOKEN_LIMIT:
                text = _truncate(text, LLM_TOKEN_LIMIT)
            return await _create_with_retry(client, "self-check", text)
        finally:
            await client.close()

    found = _parse_response(_reply_text(asyncio.run(ask())))
    author, rep, check = sort_emails(found.emails, markdown)
    return found, author + rep + check


def self_check(url: str, progress: Callable[[str], None] = lambda line: None) -> dict:
    """Browser, crawl, Claude: each step reports ok/error and its seconds.
    Never raises, and never touches the database."""
    result: dict = {"url": url, "ok": False, "steps": {}}

    def step(name, work):
        start = time.monotonic()
        entry = result["steps"][name] = {"ok": False}
        try:
            value = work()
            entry["ok"] = True
        except Exception as exc:
            value = None
            entry["error"] = " ".join(f"{type(exc).__name__}: {exc}".split())[:500]
        entry["seconds"] = round(time.monotonic() - start, 1)
        return value

    step("browser", lambda: install_browser(progress))
    if not result["steps"]["browser"]["ok"]:
        return result

    crawled = step("crawl", lambda: _crawl(url))
    markdown, note = crawled or (None, None)
    if markdown is None:
        if crawled:  # the crawl ran but the page was no good
            result["steps"]["crawl"].update(ok=False, error=note)
        return result
    result["page_chars"] = len(markdown)
    if note:
        result["steps"]["crawl"]["note"] = note

    answer = step("claude", lambda: _ask_claude(markdown))
    if answer:
        found, emails = answer
        result["page_status"] = found.page_status
        result["emails"] = emails
        result["contact_links"] = found.contact_links
        result["ok"] = True

    from . import analyze  # the token count quietly falls back to a guess without its data
    result["tokenizer"] = analyze._ENC is not None
    return result


class _Api:
    """What the page's JavaScript can call. pywebview runs each call on its own
    thread, so a slow crawl does not freeze the window."""

    def check(self, url: str) -> dict:
        return self_check(url.strip())


def _window() -> None:
    import webview

    webview.create_window(APP_NAME, html=_PAGE, js_api=_Api(), width=720, height=520)
    webview.start()


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    argv = sys.argv[1:] if argv is None else argv
    setup_environment()
    if argv[:1] == ["--self-check"] and len(argv) == 2:
        # The key is read from the environment here; analyze.py also loads a
        # .env next to the source tree, which does not exist in the packaged app.
        result = self_check(argv[1], progress=lambda line: print(line, file=sys.stderr))
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    if argv:
        print("usage: author-crawler-app [--self-check URL]", file=sys.stderr)
        return 2
    _window()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
