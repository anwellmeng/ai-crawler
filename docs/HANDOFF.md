# Handoff: desktop app

Progress notes for whoever continues this work (for example a cloud session). Delete this file
when the app ships. How the code works today is in `CLAUDE.md`; later ideas are in `docs/ROADMAP.md`.

**Last updated:** 2026-12-16, branch `feature/app-window` (step 3).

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

The current plan ends at step 3. The Mac and Windows downloads (formerly steps 4 and 5) are under
future plans in `docs/ROADMAP.md`.

Design: `pywebview` window, same Python code underneath, the terminal commands keep working. Data
goes in the per-user app folder. Each person enters their own API key; no key ships with the app.
Not in the first version: award scrapers, sending email, automatic updates, OpenRouter, shared data.

## Step 1: status
Done, waiting for the owner to merge. `python3 -m pytest tests/ -q`: 233 passed.

- `src/author_crawler/app.py`: app folder, browser download, `--self-check URL`, bare window.
- `packaging/`: PyInstaller spec, entry script, `constraints.txt` (exact versions for builds).
- `pyproject.toml`: `app` and `build` extras, and `playwright` pinned.

Checked with the packaged Mac app (237 MB), started outside the repo with an empty environment:
- First launch downloads the browser (about 300 MB on disk) in about 6 s; later launches skip it.
- 15 sites from an old list gave the same result as the normal code: 13 loaded with the same
  emails, and the same 2 failed in both.
- Opened like a double-click: the window appears. In a test build that pressed its own button, the
  page called Python, the crawl ran in the background and the window kept answering.

- A clean install from `constraints.txt` builds and passes the same self-check. With no internet on
  first launch it says it could not download the browser, and why.

Not checked: a second computer, Windows, an Intel Mac.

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

## Step 2: in progress, branch `feature/app-engine` (based on step 1's branch)
Work is pushed there after each milestone, unreviewed until this note says otherwise. Check
`git log` for how far it got. Design, decided:

- **Folders:** `config.py` puts `data/` and `logs/` under `AUTHOR_CRAWLER_HOME` when it is set (the
  app sets it), otherwise in the repo as today.
- **One address, one send:** within an export, an address stays sendable only on the first site that
  lists it. Later sites drop it, the note names the first site, and a site left with no other
  address gets the status `repeat`. Compared without regard to upper or lower case.
- **Progress:** stages take an optional callback `(stage, done, total)`. Printed output is unchanged.
- **Scope:** stages take an optional `batch_id`, so an app run never works on another list's leftovers.
- **Cost:** `analyze` adds up the tokens Claude reports; prices live in `config.py`.
- **Runs:** a `runs` table (file name, start, end, state, counts, tokens, cost, CSV path), and a CSV
  per run in `data/outputs/runs/`.
- **`runner.py`:** runs the whole pipeline in a background thread with `stop()` and `resume()`.
  Stopping cancels the work safely; finished sites are already saved. The `run` command uses the
  same code.

**Done on this branch (2026-12-16):** folders, one-send-per-address export, progress/batch/token
callbacks, `runs` table, and `runner.py`. The terminal `run` command now shares
`runner.run_pipeline`; its printed output and exit codes are unchanged. `runner.Run` has
`start/stop/resume/snapshot/join` and writes a CSV per run in `data/outputs/runs/`. Ingest and
export run on a worker thread; a stop waits for them to finish. `CLAUDE.md` describes it.
659 tests pass (all branches, after the merges).
**Step 2 is merged** (PR #12).

**Settled (owner's decision): stopped runs don't count.** A stopped app run still writes its CSV
and mailing list, but records none of those addresses in `exported`, so later lists don't mark them
`exported before`. A run that is resumed and finishes records them; finished and failed runs and the
terminal `run` and `export` commands record as before.

## Step 3: in progress, branch `feature/app-window` (off main)
Steps 1 and 2 and PR #14 are merged, and `main` is merged into this branch. Design, decided:

- **Two parts, each pushed when reviewed:** (A) the Python behind the window, testable without a
  window; (B) the page itself, the window wiring and the packaging changes.
- **API key:** `keyring` (system keychain), never a file; put into the environment before a run.
- **Page:** local HTML/CSS/JS shipped in the package. Scraped text is shown as text, never as HTML.
- **Keep awake:** `caffeinate` on Mac while a run is going. **Quit mid-run:** ask, then stop the run
  so its CSV is written.
- **At start:** `init_db()`, `stop_orphaned_runs()`, and the browser check/download.

**Part A and part B are written (2026-12-16).** The page is in `src/author_crawler/ui/`, wired in
`app.py`. Choices made in part B: the CSP allows `'unsafe-eval'` (pywebview's bridge
needs it); quitting mid-run asks from a background thread (asking inside the close handler would
deadlock); saving results applies today's do-not-email list.

Checked in the real window on a Mac, with a fake keychain, a fake pipeline and made-up results:
- All three screens in light and dark; browser progress with Start off; saving and removing a key.
- Start, progress, Stop, Resume, finished counts, results table and filter, HTML in a note shown as text.
- The real open and save dialogs appear and cancel; saving leaves out a do-not-email address.
- Close button and Quit during a run: asks, "Keep running" keeps it, "Stop and quit" leaves the run
  `stopped` with its CSV. Dialog buttons were pressed from code, not with a mouse.

**Do-not-email list (settled: it has a screen).** Settings imports a file or takes typed entries,
removes selected entries (click, Shift-click, ⌘-click; old list
copied to `data/backups/` first); the results table marks listed addresses; no exported file holds one, not even in the
note. Checked in the real window, light and dark, with made-up data: the card, the
marked table, the unreadable-list warnings, adding during a fake run, the saved files. The real
import dialog opened and was cancelled; a chosen file was fed in from code.

Checked in a packaged build (239 MB): launches; a probe build of the same spec showed the page calling
Python and keyring's macOS backend reading the real keychain; `--self-check` with no key passes the
browser and crawl steps.

Not checked: a real run with Claude from the window; writing to the real keychain (and whether macOS
prompts for the unsigned app); how the window looks in the packaged build (screen capture was not
permitted); a second computer; Windows.

**Renaming runs** (Results, **Rename**) and removing list entries were added after the hand test.
Checked in the real window with made-up data, including an older database gaining the `name`
column; not yet tried by hand or in a packaged build.

## Next
1. Try the built app by hand with a real key and a short list.
2. The owner merges the step 3 PR (#15).

A cloud session has no `data/`, no `.env` and no Mac. It can write step 2 and its tests (they use
fakes, no network or key), but can't build the Mac app or run real lists.

## Working rules
- The owner delegated non-major decisions and design choices. Major ones wait for the owner: changing
  the approach, spending money, publishing a release, merging.
- A Sonnet subagent writes the code; the main session reviews it, writes tests and docs, and does git.
- Each fix lands with a test that fails without it. Trials use a separate database, never
  `data/pipeline.db`.
- The repo is public: no keys, real email addresses or personal details, here or in tests.
