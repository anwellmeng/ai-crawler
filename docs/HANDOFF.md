# Handoff: desktop app

Progress notes for whoever continues this work (for example a cloud session). Delete this file
when the app ships. How the code works today is in `CLAUDE.md`; later ideas are in `docs/ROADMAP.md`.

**Last updated:** 2026-12-16, branch `feature/app-packaging-proof`.

## Goal
Two non-technical people download an app, choose a CSV of author sites, press Start and get the
contacts file. No terminal. Mac first, then Windows. Email is sent with another tool, so this one
only scrapes and extracts.

## Approved plan (one PR per step; the owner merges)
1. **Prove it can be packaged.** A bare Mac app that crawls one page and makes one Claude call.
2. **Prepare the crawler.** Movable data folders, progress updates, a safe Stop that can resume, a
   saved CSV and token cost for every run. An address found on several sites is marked safe to send
   only once per export.
3. **Build the window.** Run (choose a list, progress, Stop), Results (filter by status, save the
   CSV), Settings (API key, kept in the system keychain). Plain-language errors for a bad key, no
   internet or no credit. Warn before quitting mid-run; keep the computer awake during one.
4. **Mac download.** A public `.dmg` on GitHub Releases, Apple silicon first. Intel needs its own
   build; the owner will find out whether one is needed. No paid Apple signing for now.
5. **Windows download.** Built on GitHub's Windows machines, unsigned, tried on a real Windows PC.

Design: `pywebview` window, same Python code underneath, the terminal commands keep working. Data
goes in the per-user app folder. Each person enters their own API key; no key ships with the app.
Not in the first version: award scrapers, sending email, automatic updates, OpenRouter, shared data.

## Step 1: status
Code and tests are written. `python3 -m pytest tests/ -q`: 233 passed.

- `src/author_crawler/app.py`: app folder, browser download, `--self-check URL`, bare window.
- `packaging/`: PyInstaller spec, entry script, `constraints.txt` (exact versions for builds).
- `pyproject.toml`: `app` and `build` extras, and `playwright` pinned.

Checked with the packaged Mac app (237 MB), started outside the repo with an empty environment:
- First launch downloads the browser (about 300 MB on disk) in about 6 s; later launches skip it.
- 15 sites from an old list gave the same result as the normal code: 13 loaded with the same
  emails, and the same 2 failed in both.
- Opened like a double-click: the window appears. In a test build that pressed its own button, the
  page called Python, the crawl ran in the background and the window kept answering.

Not finished:
- The last rebuild was still running when this was written. It is a clean install from
  `constraints.txt`, plus the shorter "no internet" message. Both are unconfirmed in a packaged app.
- `README.md`, `CLAUDE.md` and `docs/ROADMAP.md` don't mention the app yet.
- No PR is open for step 1.

Build, on a Mac, in a clean virtual environment:
`pip install -e ".[app,build]" -c packaging/constraints.txt`, then
`pyinstaller packaging/author_crawler.spec --noconfirm`

## Things learned
- **`playwright` must stay pinned.** Unpinned, the build got Chrome 160; every crawl result so far is
  from 140, and bot checks react to the version. Upgrade it only with a comparison on real sites.
- crawl4ai launches full Chromium, not the headless shell, so install with `--no-shell`.
- `patchright` adds itself back through its own PyInstaller hook; the spec filters it out.
- In a packaged app, crawl4ai loads a `.env` from the current folder. Test from another folder, or a
  missing key goes unnoticed.
- crawl4ai calls links on `localhost` external, so contact pages aren't followed on a local test site.
- A windowed Windows build has no stdout, so `--self-check` needs another way to report there (step 5).
- `tiktoken` downloads a 1.7 MB file on first use and silently guesses token counts without it.

## Next
1. Confirm the rebuild (needs a Mac). Update the three docs. Open the step 1 PR; don't merge it.
2. Start step 2 on a new branch from this one. `config.py` derives its paths from `PROJECT_ROOT`;
   `cmd_run` calls `asyncio.run` once per stage and reports with `print()`; `export` always
   overwrites one file. Those are what the app needs changed, with the terminal commands unaffected.

A cloud session has no `data/`, no `.env` and no Mac. It can write step 2 and its tests (they use
fakes, no network or key), but can't build the Mac app or run real lists.

## Working rules
- The owner delegated non-major decisions and design choices. Major ones wait for the owner: changing
  the approach, spending money, publishing a release, merging.
- A Sonnet subagent writes the code; the main session reviews it, writes tests and docs, and does git.
- Each fix lands with a test that fails without it. Trials use a separate database, never
  `data/pipeline.db`.
- The repo is public: no keys, real email addresses or personal details, here or in tests.
