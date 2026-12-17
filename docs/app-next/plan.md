# Plan: Author Crawler app, phases 1–3 (recovery, review and export, awards)

## Context

`docs/HANDOFF-app-next.md` (on `origin/main`, commit `36ee3e2`) asks the desktop app to cover the whole
job for two non-technical users: collect author sites, recover from interruptions, review contacts
and save a HyperMail CSV. The product decisions are approved, including sharing awards by file. The
technical approaches in the handoff are proposals. This plan covers all three phases. It details
Phase 1, whose database design decides how cheap Phases 2 and 3 will be. Each PR is implemented and
reviewed on its own.

Process (your answers): a Sonnet subagent writes each PR. This session reviews it, adds tests that
fail without the fix, writes the docs and does git. PRs go one at a time from
`claude/clever-wozniak-1s2tvz`; after each merge the branch is restarted from `main`. When
implementation starts, I'll save both choices as memories (plan mode doesn't allow it now).

---

## 1. Assessment

### Reported bugs: all confirmed in the code
| Bug | Where | Finding |
|---|---|---|
| A rejected key leaves **Running** on screen | `ui/app.js` `poll()` (l.210–214) | `get_status` puts the run's own error in `error`, so `call()` reads it as a failed call. `status` is never updated and the loop **never ends**: it polls every 700 ms forever. |
| A failed browser download hides **Try again** | `watchSetup()` (l.254–265) | Same collision through `get_state().error`. `setup` stays `installing`, so the loop never ends either. A database that won't open hits the same path (`_startup`). |
| An overlapping list loses sites on Resume | `ingest.py:241` restamps `batch_id`; crawl, analyze, rescan and export select by `batch_id` | Reproduces as described: A stopped (Alpha, Beta), B (Beta, Gamma), resume A → Alpha only. |
| An all-failed crawl shows **Finished** on Resume | `crawl()` picks `pending` only and returns 0 when there is nothing to do | Zero visits, export runs, rc 0, so `finished`. |
| After a do-not-email add, the screen still says **Ready to email** | `Api.results()` shows the CSV status; `_mark_listed` only colours addresses; `save_results` recomputes the status (`_unmention`) | The screen and the saved file disagree (Phase 2 fixes this for good). |
| Secondary sources are dropped | `ingest.py:200` (a repeated row is dropped with its source); `engine._run_extract` ("first wins") | Confirmed in both places. |
| No usable freshness date | `updated_at` changes on reimport, on retry and on a failed crawl | A new `crawled_at` is needed. |

**Also found:**
1. A failed preflight leaves a run that **can't be resumed**: the run row is created before preflight and the list is read after it, so `batch_id` stays NULL.
2. CLI `retry` sets *skipped* rows back to analyze-pending, which only skips them again. The app's retry must re-crawl those instead.
3. The packaged app has **no recipes**: the spec bundles only `ui/`, and `RECIPES_DIR` points inside the source tree.
4. Pageturner's follow regex hard-codes the years 2022–2025, so not every recipe can be extended to new editions.
5. `exported_before()` orders history by batch number. Phase 2 replaces it.

### Where I recommend differing from the handoff
1. **Make the schema change additive, not a rewrite.** Keep `authors` as the reusable website record and its crawl/analyze state machine, so the CLI, the stages and about 700 tests keep their shape. Add run membership, per-run sources and **immutable result snapshots** beside it. The app stops using `batch_id` for membership; the CLI keeps batch semantics exactly as they are.
2. **Snapshot the extracted results, not the page text.** Each successful analysis stores its addresses, the page each address was found on, links, status, dates and tokens. Only the latest page text stays in `authors.markdown`, because versioning page text would add roughly 300 MB per full pass. An address with its page URL is enough evidence for Phase 2.
3. **Capture Phase 2 and 3 evidence in Phase 1:** the page each address came from, every source of a site, tokens per site (for Phase 3's cost estimates) and the crawl date. Without them, every result produced in between would lack them for good.
4. **Build the pre-run review in Phase 1, not Phase 3.** The handoff puts the age prompt "at the shared preview" in Phase 1, but the preview itself in Phase 3. Phase 1 builds the planning core and a small review card (counts, problems in the file, the outdated-sites choice). Phase 3 extends the same core.
5. **Phase 1 keeps the CSV-backed Results screen** and regenerates the run CSV after every pass. Phase 2 replaces the screen with database-backed views. Building database views twice would be wasted work.
6. **Error contract:** a top-level `error` means only "this call failed". State payloads carry `problem: {kind, message, action, details}`. The UI picks its button from `kind`, not from parsing text.
7. **Unknown-age legacy results:** a crawl always happens after its row was created, so a result whose `created_at` is within the threshold is provably fresh. Any other result of unknown age counts as outdated and is labelled "age unknown". The user is asked; nothing is refreshed automatically.
8. **Retry reuses newer work:** if another run produced a newer good result for a failed site, Retry adopts it instead of crawling again. Refresh always fetches again.

---

## 2. Architecture across the three phases

### Data model (`db.py`; versioned with `PRAGMA user_version`)
| Table | Phase | Purpose |
|---|---|---|
| `authors` (+ `crawled_at`) | 1 | One row per website (`url` = the stored canonical page; `page_key` matching unchanged). Working state. `crawled_at` is set by `_mark_crawled` only (not by a rescan append and not by ingest). |
| `site_results` | 1 | One immutable row per successful analysis: `id, url, crawled_at, analyzed_at, legacy, author_emails, rep_emails, check_emails, contact_links, page_status, contact_page_url, email_pages, email_sources` (JSON: address → page), `crawl_note, input_tokens, output_tokens`. The latest result of a site = `MAX(id)`. |
| `run_sites` | 1 | `run_id, url, position, result_id` (pinned result; NULL = none yet), `refresh_requested_at, refresh_error`. Primary key `(run_id, url)`. |
| `run_sources` | 1 | `run_id, url, source_url, source_award, award_id, edition, position`. '' instead of NULL, so the unique key works. `award_id`/`edition` stay empty until Phase 3. |
| `settings` | 1 | key/value, e.g. `reuse_days` = 180. |
| `runs` (+ `history_note`) | 1 | Set when a pre-v2 run could not be rebuilt completely. Phase 3 adds the state `saved` (a reviewed list not yet started). |
| `run_exclusions` | 2 | `run_id, address, excluded_at`: survives restarts, retries and refreshes. |
| `domain_checks` | 2 | `domain, problem, checked_at`: the MX cache behind the views. Every explicit export checks again. |
| `export_events`, `export_recipients` | 2 | Only explicit mailing-list exports: `event(id, run_id, path, created_at, status)`, `recipient(event_id, address, type, site_url)`. The old `exported` table stays as labelled "legacy" history. |
| `collections`, `collection_sites` | 3 | Collection history by award and edition (complete/partial/failed, sample flag), and the URLs found with their source pages. |

**Pinning rules (`runstate.bind_results(run_id)`, run at the end of every pass):**
- An unbound site takes the latest result. This reuses work across runs.
- A site with `refresh_requested_at` takes a newer result analyzed at or after the request, then clears the request.
- If the refresh attempt ended without a newer result, the site keeps its old result and `refresh_error` records why.
- A pinned result never changes because another run crawled the site again.

### Modules
- **Phase 1:**
  - `db.py`: migrations, backup, the scope helper.
  - `ingest.py`: split into `read_list()` (pure; returns the sites, all their sources and the problems) and `store_list()`. CLI `ingest()` prints exactly what it prints today.
  - `runstate.py` (new): binding, each site's per-run status, counts, retry/refresh preparation, and `run_rows()` for export.
  - `planning.py` (new): sorts a list against the database and the age threshold.
  - `runner.py`: `Run.start(plan)` and `Run.continue_run(run_id, action, urls)`.
  - `export.py`: `export(run_id=…)`.
  - `diagnostics.py` (new): removes keys, addresses and the home path from details.
  - Also `window_api.py`, `ui/`.
- **Phase 2:** `eligibility.py` (one place for statuses, filters, counts and the mailing list), export history, view APIs, Results UI.
- **Phase 3:**
  - `awards.py`: library (bundled + local), `.award.json` wrapper, editions, import/export.
  - `collect.py`: background collection, per edition.
  - Engine: keeps every (author, source) pair and tags each row with its edition.
  - Discovery session wrapper (user labels next to Claude's).

### Flow (end state)
Upload / award / saved list → `planning` (new, reuse, outdated, failed, invalid, duplicates, estimate)
→ review → run (`run_sites` and `run_sources`) → stages scoped by run → bind → Results (Websites ↔
Mailing List, from pinned results) → explicit export (history). The CLI keeps
`ingest → batch → export latest batch`.

### Safeguards kept
- `emails.py` and the export eligibility helpers (`_move_dead`, `_remove_listed`, `_drop_repeats`, `_status`) are reused unchanged.
- A snapshot stores exactly the verified lists `_mark_done` stores today. Nothing new becomes sendable.
- The do-not-email list and `scrub()` are applied at every write and every display.
- Scraped text is shown with `textContent` only; the key stays in the keychain; the CSP is unchanged.

---

## 3. Roadmap (one PR at a time; sizes S ≤1 day, M 2–3, L 4–6 of agent work plus review)

| # | PR | Depends on | Size | Proof before moving on |
|---|---|---|---|---|
| 1.1 | Window recovery: error contract, problem kinds and actions, polling fixes, lost-connection recovery, diagnostics, UI test harness | none | M | Browser-download failure and rejected key recover in the page, driven through the real `Api` |
| 1.2 | Schema v2 and stable run membership: migrations with backup, snapshots, `crawled_at`, `run_sites`/`run_sources`, ingest split, run-scoped stages, binding, `export(run_id)`, rebuilding old runs | 1.1 (UI contract) | L | Overlapping lists keep both sites; CLI tests unchanged; a v1 database migrates and is backed up |
| 1.3 | Resume / Retry failed / Refresh, counts and which actions are offered, warning for a failed refresh | 1.2 | M | Retry really visits the failures; no action that does nothing; a failed refresh keeps the old result with its date |
| 1.4 | Pre-run review and reuse age: `planning.py`, review card, parser problems, Settings threshold, outdated choice | 1.2 (1.3 for counts) | M | Day 180 reused, day 181 asked; custom threshold; unknown age; reopening after a stop |
| 2.1 | Eligibility core, MX cache, run exclusions, export history (explicit only; runs stop recording), view data APIs | 1.2–1.4 | L | Preview equals the saved recipients after a list change; only explicit successful exports change history |
| 2.2 | Results UI: Websites ↔ Mailing List, search/sort/filter, selection, navigation, Back | 2.1 | L | One email on two sites and two emails on one site navigate both ways; filters and Back keep the selection |
| 2.3 | Recipient actions and exports: exclude/undo, add to list, block domain (confirm), export with preview and recheck, website report, remove "Export both" | 2.1–2.2 | M | One file saved never touches another; recovery when history recording fails |
| 3.0 | Live check of the six recipes (sample, precision check, full comparison) | none (CLI) | owner | Can start now, in parallel; needs your machine or allowed award hosts |
| 3.1 | Award Library foundation: recipes bundled in the app, `.award.json` wrapper with editions (portable from the start), bundled vs local copies, library list in Run, collection tables | 1.4 | M | Built-in recipes load from the packaged app |
| 3.2 | Collect and shared review: engine keeps all sources and editions; collection runner (stop, partial recovery); the full review (invalid, duplicates, estimate); saved lists; export website URLs | 3.1 | L | A spreadsheet and a known award reach the same review; collect and save without analysis; reopen a saved list |
| 3.3 | Guided discovery in the window: progress, sample, approve, explained costs | 3.1 | L | Discovery runs from the window; Claude cost shown apart from analysis cost |
| 3.4 | Corrections as labels: re-derive and verify against earlier positives and negatives; revised sample, or a clear stop | 3.3 | L | A corrected rule passes the other examples or stops with a reason |
| 3.5 | Combined awards and editions: multi-select, all/custom/new-only, per-award progress, retry a partial edition | 3.2 | M | Duplicate sites keep all sources; new-only skips only completed editions |
| 3.6 | Share one award by file (export/import, validation, conflicts) | 3.1 (format) | S–M | Two isolated app homes: one-year trial → import with the full range; malformed and incompatible files refused; no private data in the file |

Before general use: a packaged-app trial on a second Mac (your hardware), with a real key, browser
setup, Keychain persistence, stop/resume and a reviewed mailing CSV.

---

## 4. Phase 1 in detail

### PR 1.1: Window recovery (no schema change)
**Python** (`window_api.py`, `runner.py`, new `diagnostics.py`):
- `get_status()` returns `problem` instead of `error`; `get_state()` returns `setup_problem`. A top-level `error` is kept only for `_safe` failures. A test asserts that no successful payload has a top-level `error`.
- `plain_error()` becomes `explain(raw) -> (kind, message)`, keeping its keyword rules. Kinds: `missing_key, bad_key, key_not_allowed, no_credit, no_internet, claude_unavailable, browser, browser_download, database, list_unreadable, export_refused, unexpected`. Each kind maps to an action: `open_settings`, `retry_download`, `try_again`, `resume`, or none. `list_runs` returns the same `problem` for each run.
- `diagnostics.redact(text)` replaces `sk-ant-…` keys, **every** email address and the user's home path. It feeds `problem.details` for `unexpected`, and for the others behind "Show details". Raw errors still go to the log only.
- `_install_browser` stores the raw reason (redacted) as details; `retry_setup` is unchanged.

**JavaScript** (`ui/app.js`, `index.html`, `style.css`):
- `call()` returns `{error, bridge: true}` when the bridge throws or answers nothing.
- `poll()`:
  - renders every valid status, problem included, and stops when `!busy`, then refreshes history;
  - after 5 bridge failures in a row (with back-off), stops and shows a banner: "Lost contact with the app's engine. **Try again** (quit and reopen if it keeps happening; finished websites are saved)";
  - **Try again** restarts `watchSetup` and `poll`.
- `watchSetup()` renders `setup_problem`: progress hidden, **Retry download** shown, Start explains why it is off.
- Problem box on the current-run card and in history: the message, an action button (**Open Settings** switches tab and focuses the key field), and **Show details** with selectable text. After the key is saved, the Start button works again.

**UI test harness (new, `tests/ui/`):**
- Playwright (already a dependency) loads `ui/index.html` from a file. An init script defines `window.pywebview.api` as a proxy to `page.expose_function`, which calls the **real `Api`** with a fake installer, keychain and pipeline. This crosses the real JS ↔ Python boundary without pywebview.
- Launches Chromium from Playwright's own path; falls back to `/opt/pw-browsers/chromium`; skips cleanly if no browser.
- Scenarios:
  - (a) Install fails → Retry download → ready, Start enabled.
  - (b) Rejected key → problem with Open Settings, polling stops, history refreshed → save key → start again.
  - (c) The bridge throws 5 times → banner → Try again recovers.
  - (d) A note holding HTML is shown as text.

**Tests (Python):** `explain` per kind; `redact`; the envelope rule; `get_state` after a failed install and after a failed database open.

### PR 1.2: Schema v2 and stable run membership
**Migrations** (`db.py`):
- `init_db()` reads `user_version`. Below 2, if the database holds rows, it first backs up to `data/backups/pipeline-<time>-before-v2.db` with SQLite's backup API (`pipeline._backup_db` moves into `db.py`).
- It then migrates on a dedicated connection with `BEGIN IMMEDIATE`, checking the version again inside the transaction (the CLI and the app may start together), and sets `user_version = 2`.
- **Snapshot reconcile, at every init:** for each `authors` row with `analyze_status='done' AND author_emails IS NOT NULL` whose fields differ from its latest snapshot (or that has none), insert a `legacy=1` snapshot with `crawled_at = NULL`. One statement covers the first migration and any return from older code.
- **Rebuilding app runs** made before v2:
  - Membership = the rows still stamped with the run's batch, plus the URLs in the run CSV (matched by `page_key`), in CSV order first.
  - Sources come from the run CSV's own columns, or from `authors` only if its batch is still this run's.
  - Each site is pinned to its latest snapshot.
  - `history_note` is set (and shown as a warning) when: the CSV is missing or unreadable, a CSV URL matches no row, the count differs from `runs.sites`, a later run started before this run ended, or a member's `updated_at` is later than the run's end.
  - Run CSVs are copied to `data/backups/runs-before-v2/`; names are unchanged.
- **Rollback:** older code runs unchanged on a v2 database (new tables and columns are ignored; `authors` is intact). Coming back, the reconcile snapshots whatever the old code analyzed. Last resort: restore the backup.

**Stages:**
- `crawl`, `rescan` and `analyze` get `run_id=` (through a `db.scope()` helper). `batch_id=` is kept for compatibility and the CLI stays unscoped.
- `_mark_crawled` sets `crawled_at`.
- `_mark_done` inserts a snapshot with `email_sources` (from `emails.source_pages`, made per address) and the tokens of that reply. `Outcome` carries the usage of its own reply. All writes stay in the main coroutine.

**Ingest:**
- `read_list(path) -> ListPlan`: ordered unique sites by `page_key`, **all** (source_url, award) pairs including those of repeated rows, unusable cells with line numbers, blocked and repeated counts. Fatal problems raise `ListError` with today's wording (ambiguous columns, export file, `.xls`, no usable URL, unreadable file).
- `store_list(plan, run_id=None)`: inserts and restamps `authors` exactly as today (batch and provenance; the CLI is untouched), and with `run_id` also writes `run_sites` and `run_sources`.
- CLI `ingest()` = `read_list` + `store_list` + today's printed text. The existing ingest tests must pass unchanged.

**`runstate.py`:**
- `bind_results(run_id)` (rules above).
- `site_status(run_id)` → done, pending, failed, refreshing, refresh failed.
- `run_rows(run_id)`:
  - The same dict keys export uses today.
  - A pinned site gets its fields from the snapshot (`crawl_error` = the snapshot's `crawl_note`; a refresh failure is added to the note with both dates).
  - An unpinned site gets its live `authors` row.
  - Source columns take the first source.

**Runner and export:**
- `Api.start(path)` calls `read_list` in the API thread. A `ListError` is refused with its own message (the parser details now reach the window), and no run is created.
- `Run.start(plan)`: stage "ingest" = `store_list(plan, run_id)` in a worker thread, **then** preflight, so a bad key leaves a run that Resume can finish. Preflight is skipped when no work is queued.
- Then the stages with `run_id`, `bind_results`, and `export(run_id=…, out_path=run CSV)`.
- `export()` gains `run_id`; its CLI paths are byte-for-byte the same.
- Recording in `exported` keeps today's rules in Phase 1 (Phase 2 changes them).
- `_mark_listed` reads the run's pinned rows instead of `authors`.
- Resume binds the latest results and works the run's pending sites. It no longer needs `batch_id`.

**Tests:**
- **Acceptance:** A stopped (Alpha, Beta) → B finishes (Beta, Gamma) → resume A → A's CSV has Alpha and Beta, and Beta reuses B's result without a second crawl.
- Within one file, a site with two source pages keeps both.
- Pinning: B refreshing Beta doesn't change A's result.
- v1 → v2 migration from a fixture database (backup written, snapshots created, a run rebuilt with and without `history_note`); running `init_db` twice; older code reading a v2 database.
- A bad key at preflight gives a resumable run.
- All existing tests pass unchanged, except fakes that need the new `run_id` keyword.

### PR 1.3: Resume, Retry failed websites, Refresh
- `runstate.prepare(run_id, action, urls)`, run in the worker thread before preflight:
  - **retry:**
    - a failed crawl, a skipped analysis or an old-model row → crawl again;
    - a failed analysis → analyze again from the stored pages;
    - a pinned site with no author/rep address and a sub-page problem (`crawl_note`) → crawl again with `refresh_requested_at`;
    - a newer good result from another run is adopted instead.
  - **refresh:** mark the chosen (or all) sites `refresh_requested_at`, then crawl pending.
  - **resume:** bind only.
  - Old errors stay until a new outcome replaces them.
- `Run.continue_run(run_id, action, urls)`: prepare → preflight → stages → bind → CSV. Costs are added to the run's totals (from its stored tokens). One run at a time, Stop, the quit question and orphan recovery are unchanged.
- `list_runs` adds `counts_detail: {total, done, pending, failed, retryable, refresh_failed}`.
  - `can_resume` = stopped or failed with pending > 0 (or its CSV is missing).
  - `can_retry` = retryable > 0 and the run isn't active, for finished runs too.
- **UI:**
  - Each run in history shows "N not finished · M failed" with **Resume**, **Retry failed websites (M)** and **Refresh all…** (asks first, says how many sites and that Claude cost is added).
  - Results gets a per-row **Refresh** button and "Checked on DATE", plus a warning when a refresh failed (enriched from `runstate`, not new CSV columns).
  - Selection-based refresh comes with Phase 2's checkboxes; the API already takes a list.
- **Tests:**
  - an all-failed crawl → Resume is not offered, Retry is → Retry calls the fake crawl with those URLs;
  - an analysis-only failure is not crawled again;
  - a skipped site is crawled again, not re-analyzed;
  - a failed refresh keeps the old result with its date and the warning;
  - a stop during a retry, then resume, finishes the retry;
  - costs add up;
  - a UI harness test for the history buttons.

### PR 1.4: Pre-run review and reuse age
- `planning.classify(plan, threshold_days, today)` sorts each site:
  - **new** (no row);
  - **reuse**: the latest snapshot is at most the threshold old in local calendar days (day 180 counts as reused), or its age is unknown but the row was created within the threshold;
  - **outdated**: shows its age in days, or "age unknown";
  - **failed or unfinished**: no snapshot, row failed or pending (old-model rows included).
- `Api.preview_list(path)` returns a token and a summary: counts, unusable lines (first 10), blocked, repeated, the outdated list and the threshold. One preview is kept in memory; Cancel drops it. Nothing is written until Start.
- `Api.start(token, refresh="all"|"none"|[urls])`:
  - reused and reuse-chosen sites are pinned at once;
  - refresh-chosen sites are pinned to their old result with `refresh_requested_at`;
  - new and failed-or-unfinished sites are queued.
  - Old-model rows and earlier failures are attempted again by default (no Claude cost unless the crawl succeeds).
- `get_settings` / `save_settings` (`reuse_days`, an integer from 1 to 3650, default 180) and a Settings card. Viewing, importing, exporting and failed refreshes never touch `crawled_at`.
- **UI:** after Choose list, a review card:
  - "120 websites: 80 new, 30 reused, 6 older than 180 days, 4 failed or unfinished before";
  - the problems in the file;
  - for outdated sites: **Refresh all outdated** / **Choose websites** (checkboxes with ages) / **Reuse all**;
  - **Start** and **Cancel**.
- **Tests:** the 180/181 boundary; a custom threshold; unknown age with and without the `created_at` bound; a failed refresh doesn't make a result look new; a reimport doesn't change age; cancelling leaves the database untouched; reopening after a stop; a UI harness test of the review card.

---

## 5. Verification (each PR)
- Start: merge `origin/main` (the handoff commit) into the branch, `pip install -e ".[dev,app]"`, baseline `python3 -m pytest tests/ -q` (the review counted 702).
- Every PR: the full suite plus the new tests. Each fix lands with a test that fails without it. Only synthetic addresses and fake network and model calls; temporary databases only.
- UI: `python3 -m pytest tests/ui -q` (headless Chromium, real `Api`, fake services).
- Migration: run it on a copy of a v1 fixture database. Never on `data/pipeline.db`.
- CLI compatibility: the existing ingest, export, retry, status and run tests unchanged. The printed output is compared in tests.
- Docs per PR: `CLAUDE.md` (architecture), the README's desktop section, progress notes in `docs/HANDOFF-app-next.md`.
- Owner checks I can't do from here: the real pywebview window on a Mac (1.1, 1.3, 1.4); a small paid run from the window; the packaged second-Mac trial.

---

## 6. Phases 2 and 3: key design points (detailed when each starts)
- **2.1:**
  - `eligibility.evaluate(run)` is the only source of statuses, counts, filters and the mailing list. It works on pinned results, the do-not-email list as it is today, the MX cache, run exclusions and history.
  - Always enforced: the do-not-email list, duplicates, unverified addresses, dead domains.
  - Excluded by default but selectable: previously exported (legacy `exported` rows labelled as such).
  - Included and flagged: possible publisher.
  - Runs stop recording `exported`. The CLI `export` keeps its behaviour.
- **2.3 export:**
  1. Preview.
  2. On confirm, recheck the list and the MX records; if eligibility changed, refresh the preview and ask again.
  3. Write a temp file, insert `export_event(status='pending')`, `os.replace`, mark it done.
  4. A failed replace deletes the event. On startup, a pending event whose file exists is completed; otherwise it is dropped.
- **3.1:**
  - Recipes are bundled through the spec, and `RECIPES_DIR` resolves inside the frozen app; CLI `scrape NAME` is unchanged.
  - Award file = wrapper `{format, version, name, site, editions, start_pages, recipe}`. The strict recipe sits inside, without `discovery`. Local metadata (verification, collections) lives in the database, not in the file.
  - Editions come from template variables (bookfest: season × year; indie_excellence: ordinal), labelled seed URLs (pageturner: only the listed years) or user start pages (ibpa, naiwe); mca_store has one edition.
- **3.4:** user corrections and earlier approvals become labels for `derive_extract(labelled=True)`. Claude never writes a rule. A rule is accepted only if it selects exactly the labelled link on every labelled page and nothing on pages labelled "none"; otherwise discovery stops with the reason.

---

## 7. Decisions

**Need your input (none blocks PR 1.1):**
1. **Live trials:** the recipe check (3.0) needs your machine or allowed award hosts in this environment. A small paid run from the window and the second-Mac trial need you. When do you want them?
2. **Unknown-age legacy results** (recommendation 7): treat as outdated and ask, unless provably fresh. Confirm, or prefer "reuse silently"?

**Defaults I've chosen; say if you disagree:**
- Older results keep their addresses, per-address source page and dates, but not their page text.
- Previously failed or unfinished sites in a new list are attempted again automatically.
- Phase 1 keeps the CSV-backed Results screen; Phase 2 replaces it.
- In the run CSV, a site with several sources shows the first one; all of them are kept in the database and shown in Phase 2.
- The UI tests run in headless Chromium through the real `Api` and skip where no browser is installed.
- HyperMail format: one combined file with today's columns until you confirm the campaign workflow (Phase 2).
