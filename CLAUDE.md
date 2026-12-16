# CLAUDE.md

Guidance for Claude Code when working in this repository. This file describes **how the code works today**. Known bugs and planned work are in `docs/ROADMAP.md`. Don't duplicate roadmap content here; link to it.

## What this is

A four-stage CLI pipeline: a CSV of author-website URLs → headless-browser crawl (crawl4ai/Playwright) → extraction of emails and contact links with Claude Haiku 5.5 (`anthropic` SDK) → CSV of contacts. `export` also does DNS lookups. All inter-stage state is one SQLite table (`data/pipeline.db`); every stage is resumable because it only picks up rows in the status it expects.

**Outreach goes out in bulk, so a wrong email is worse than a missed one.** When a change trades recall against precision, choose precision.

A desktop app around the same code is being built (`app.py`, `packaging/`); the plan and its progress are in `docs/HANDOFF.md`.

Award sites are scraped to *produce* the input CSV, outside the pipeline's DB stages. Done with **recipes** (`recipes/*.json`): a JSON description of a site that one engine runs (`scrape`) and that `discover` can write for a new site. There is a recipe for each of six award sites; they are hand-written, and only `bookfest` and `mca_store` have been tried (samples) on the live sites. The six standalone scripts they replaced were retired.

## Commands

```bash
pip install -e ".[dev]"
crawl4ai-setup                                  # one-time: installs Playwright Chromium
cp .env.example .env                            # then set ANTHROPIC_API_KEY

# Full pipeline (default input: data/inputs/authors.csv)
python3 -m author_crawler run [--input FILE] [--all] [--concurrency N]

# Individual stages
python3 -m author_crawler ingest [--input FILE]
python3 -m author_crawler crawl [--concurrency N]
python3 -m author_crawler analyze [--concurrency N]
python3 -m author_crawler export [--all]        # default: latest ingestion only

# Inspection / recovery
python3 -m author_crawler status
python3 -m author_crawler retry [--crawl] [--analyze]   # failed/skipped rows, and sites without an email whose contact page failed → pending
python3 -m author_crawler dump-md [URL]         # markdown → data/outputs/md_dumps/
python3 -m author_crawler debug-analyze URL     # send the same request analyze sends, print raw reply
python3 -m author_crawler reset [--yes]         # DESTRUCTIVE: wipes markdown + results, all rows → pending
python3 -m author_crawler reset --hard [--yes]  # DESTRUCTIVE: backs up to data/backups/, deletes the DB

# Tests (no network; no real API key)
python3 -m pytest tests/ -q
python3 -m pytest tests/unit/test_crawl.py::TestCrawl::test_crawl_stores_markdown_in_db

# Desktop app (Mac; build in a clean virtual environment)
python3 -m author_crawler.app                              # the window; needs the app extra
pip install -e ".[app,build]" -c packaging/constraints.txt
pyinstaller packaging/author_crawler.spec --noconfirm      # → dist/Author Crawler.app
python3 -m author_crawler.app --self-check URL             # browser, one crawl, one Claude call, as JSON; no database

# Award scrapers: recipes (discover writes one, scrape runs one); neither needs the DB
python3 -m author_crawler discover URL --report-only         # read the site, print what was found, write nothing
python3 -m author_crawler discover URL [--name NAME] [--force] [--no-llm]   # write recipes/NAME.json
python3 -m author_crawler scrape NAME --sample 5             # dry run: a slice of the site, prints rows
python3 -m author_crawler scrape NAME [--output CSV]         # default: data/inputs/NAME_authors.csv
```

## Architecture

**Entry point** — `pipeline.py` (run via `__main__.py`). `cmd_run` runs `_preflight()`, then `runner.run_pipeline`. argparse CLI; `_COMMANDS` dict maps subcommand → `cmd_*`. Arguments are parsed before `_configure_logging()` and `init_db()`, so `--help` creates no files. `_preflight()` runs `analyze.check_llm()` and/or `crawl.check_browser()` before `run`, `crawl` and `analyze`. Ctrl-C exits 130. Logging goes to `logs/pipeline.log` only; user-facing text uses `print()`.

**Stages**

1. `ingest.py` — reads a CSV or `.xlsx`/`.xlsm` (first sheet; a cell's hyperlink stands in for non-URL text). The URL column is column 0 whenever it shows a URL; otherwise a column headed `url`/`website`…, else the only column with URLs, and if that is ambiguous (or another column holds bare domains) nothing is ingested (`_url_columns`). Outside column 0, `source_url` comes only from a column of that name. Row 1 is a header if its URL-column cell is a known header word *or* has neither `://` nor `.` in it. Cells that aren't exactly one http(s) URL are printed and logged, not ingested. URLs on `BLOCKED_DOMAINS` (config: shops, social media, bookstores) are skipped via `utils.is_blocked_url`. Returns 1, writing nothing, for an export CSV or a file with no usable URL (so `run` can't export the previous list by mistake). Each run computes `batch_id = MAX(batch_id)+1` and stamps it on **every** URL in the file, new and pre-existing. Crawl/analyze columns are never touched by ingest. New rows store `utils.clean_url(url)`; rows from before December 2026 are verbatim and are **not** migrated. Duplicates, in the file and against stored rows, are matched by `utils.page_key` (ignores scheme, `www.`, trailing slash, plain fragments; keeps `#!/route` fragments), so an old row is restamped, never inserted twice and mailed twice. `source_url` is column 1 if it is a URL, `source_award` its host, or else the file's stem; the latest file wins, but never erases a known `source_url`.
2. `crawl.py` — one shared `AsyncWebCrawler`, one `asyncio.Semaphore(CRAWL_CONCURRENCY)`, one task per `pending` row (`_run_browser`, shared with rescan). Per site: the root page, then up to `CRAWL_MAX_PAGES-1` **same-site** links whose path or anchor text matches `CRAWL_KEYWORDS` (`contact`, `email`), sequentially in the same semaphore slot. "Same site" ignores `www.` and uses the address after redirects. Every page goes through `check_page()`: `blank`, `blocked`, `parked` and `error_page` pages are never stored; blank and blocked ones are loaded once more after `CRAWL_RETRY_DELAY` seconds. A bad root fails the site; a bad sub-page is only noted in `crawl_error`. A page gets `CRAWL_PAGE_TIMEOUT`; after `CRAWL_SITE_BUDGET` seconds no further sub-page is started and the unread ones are noted as `out of time: <url>`. Each stored page starts with `<!-- page: FINAL_URL -->` (`emails.page_marker`), pages are joined with `\n\n`. There is no `BestFirstCrawlingStrategy` (removed in `4382e5c`).
   **Second pass** (end of `crawl()`): sites with a `blocked:` note are tried once more, one at a time with `CRAWL_SECOND_PASS_PAUSE` before each, using the browser's real identity (`_own_identity()`). A blocked homepage means a full crawl; otherwise only the blocked pages are fetched and appended.
   **Rescan** (`rescan()`, part of `run` only) fetches, once per site, the contact page the model named in `contact_page_url` when no email was found. The URL is untrusted model output: it must be on the same site, appear in the stored text, not be stored already and not be marked `blocked:`.
3. `analyze.py` — rows where `crawl_status='crawled' AND analyze_status='pending'`. Token-counts with tiktoken (`cl100k_base`, about 30% lower than Claude's count); `< 20` tokens → `skipped`; `> LLM_TOKEN_LIMIT` → **truncated** from the bottom. `build_request()` is the one definition of the request (used by the stage, the preflight and `debug-analyze`): structured output with `RESPONSE_SCHEMA`, effort from `LLM_EFFORT`, no sampling parameters (Haiku 5.5 rejects them). A refusal or a reply cut off at `max_tokens` marks the row `failed`. Retries rate limits, overload, timeouts and connection errors up to 6 attempts (exponential, stretched to `Retry-After`, capped at 60 s; SDK retries are off). HTTP 401/402/404 and spend-limit errors raise `StageAbort`: the stage returns `ABORTED` (2) and unprocessed rows stay `pending`. A 400 or 403 can be one bad page or your own spend limit, so the preflight request is sent to tell which. Provider-specific code is confined to `make_client()`, `build_request()`, `_create_with_retry()` and `_reply_text()`.
   **`emails.py`** then decides what is safe to send; the model only proposes. An address must be on the page, written plainly or obfuscated (`[at]`, `(dot)`, ` AT `…); otherwise, or if its type is `other`, it goes to `check_emails`. `on_page()` builds a regex from the address instead of rewriting the page. A bare " at " counts only for free-mail domains or with an obfuscated dot, because "visit me at janedoe.com" is not an address.
4. `export.py` — **every** row with `batch_id = MAX(batch_id)`, or all rows with `--all`, whatever its status. Always overwrites `data/outputs/export.csv` with columns `url,status,author_emails,rep_emails,check_emails,contact_links,note,source_award,source_url`. `mail.check_domains()` looks up the MX record of every sendable address's domain; an address whose domain doesn't exist, has no MX, refuses mail or can't be checked moves to `check_emails` **in the CSV only**, so every export checks again. `_status()` holds the rules for `ok` / `form only` / `check by hand` / `nothing found` / `do not email`. One address, one send: after listed and dead addresses are removed, an address stays in `export.csv` only on the first row that lists it (`_drop_repeats`); a row that would otherwise be `nothing found` gets `repeat`. The mailing list is built from each row before that step. Drops `contact_links` on `BLOCKED_DOMAINS`, on `BLOCKED_LINK_DOMAINS` unless that is the author's own site, and the site's own bare homepage (another site's may be a real contact page: 3 of the 4 links a blunter rule dropped on 900 sites were). `hypermail.csv`, next to it, lists the sendable addresses one per row (`email,type,publisher_possible,website,award,award_page,exported_before`), each once, author before rep; it is emptied before anything else so a stale list can't be sent. With another `out_path` (the app's runs) the list is `<name>-hypermail.csv` beside that file. Both files are written through a temp file and `os.replace`. A `rep` address whose input URL isn't a homepage is flagged `publisher_possible` (flag only: on a real run these were the publisher staff, but also real publicists). `suppress.py` holds the do-not-email list (`data/inputs/do_not_email.csv`/`.txt`: any address in it, plus `@domain` entries), removed from all three email columns in the CSVs only; status `do not email` when nothing is left. A list that can't be honoured (undecodable, no entries, `.xlsx`) makes export return 1 and delete the CSV it was about to write (`out_path`, by default `export.csv`). The `exported` table records each listed address with its batch, after both files are written; a later batch marks it `exported before`. `dump_markdown(url=None)` writes `data/outputs/md_dumps/{md5(url)[:12]}.md`.

**Scraper generator** — `scrapers/{recipe,rules,fetch,engine,publishers,discover,discover_llm}.py`, `recipes/`, specs and as-built notes in `docs/scraper-generator/` (`design*.md`). Output is the ingest CSV (`author_website_url,source_url`); nothing here reads or writes the DB.
- **Recipe** (`recipe.py`, strict: unknown keys, bad regex or selector are errors): `seeds` (`urls`, a `template` with `range`/`values` vars, or `input` for `scrape --input FILE`), `layers` (each: `pagination` of type `none`/`path`/`query`/`next`, and a `follow` rule), `extract` (`per_page` `one`/`many`, a `rule`, optional pagination for `many`, and for `one` an optional `skip_publishers` that drops likely publisher links by author name vs hostname, shared hosts and shop paths: a heuristic in `publishers.py`, see design.md for what it misses), and a free-form `discovery` section the engine ignores. Rules: `link_text`, `label`, `css`, `wraps_img`, `url`, `first_external`, with optional `scope`, `url_regex`, `exclude_regex`, `exclude_urls`; a list is a union. `rules.py` is pure (HTML in, links out).
- **Engine** (`engine.py`): layer by layer, concurrent within a layer, per-host `delay`. Links go through `utils.clean_url`, `utils.is_blocked_url` and `page_key` dedup; extracted links on the award site are dropped. A pagination walk stops on a failed fetch, on a page with no *new* links (sites that repeat their last page) or at `max_pages`. With `per_page: "one"`, a page whose links span more than one site is **ambiguous**: no row, counted in the report. `--sample N` reads the first seed only, 2 pagination pages per listing and N links carried into each next layer (and N extract pages), and prints instead of writing.
- **Discovery** (`discover.py`) reads the DOM and proposes a recipe; every choice is verified on fetched pages and recorded as a finding (`recipe["discovery"]`). It accepts the author link only on a telling signal: `link_text`/`label` in `AUTHOR_LINK_WORDS`, or (pages with one outside link) a class containing `AUTHOR_CLASS_HINTS`. A feature containing a `NON_AUTHOR_WORDS` word (publisher, press, buy, shop...) is never used. Anything else is `Unsettled`, and no recipe is written. Sponsor and social links that repeat across sampled pages are chrome and go in `exclude_urls`. No recipe is written either when the sample run yields no rows. Fetches go through `CachingFetcher` (each URL once, failures too) with a budget of 80 real fetches; running out is `Unsettled("budget")`. `requests` is tried first; the browser is started only for a page that looks like an empty JS shell or that requests can't fetch (`--browser`/`--no-browser` override).
- **Claude step** (`discover_llm.py`): only at an `Unsettled` `extract` or `structure` point, and only with `ANTHROPIC_API_KEY` (and not `--no-llm`). Claude **labels** (which candidate link is the author's own site, or which link leads to the winners list); discovery then derives a rule from the labels and checks that it selects exactly those links on every sampled page and none where Claude said none. At most one extract and one structure question per run, and one restart from the chosen link. Request: `client.beta.messages.create` with `config.DISCOVER_LLM_MODEL` (`claude-sonnet-5-5`), `DISCOVER_LLM_EFFORT`, the `server-side-fallback-2026-07-01` beta with `fallbacks="default"`, a JSON-schema output, no `thinking` and no sampling parameters. Client, retries and reply handling are imported from `analyze.py` (`make_client`, `_retry_delay`, `_reply_text`, ...). A reply that is invalid, out of range or a refusal counts as no answer; 401/402/404 and spend-limit errors stop all asking.

**DB** — `db.py`. Three tables. The pipeline's state is in `authors`: `url` PK; `crawl_status`, `markdown`, `crawl_error`; `analyze_status`, `analyze_error`, `author_emails`, `rep_emails`, `check_emails`, `contact_links`, `page_status`, `contact_page_url`, `email_pages`; `rescanned`; `batch_id`; `source_award`, `source_url`; `created_at`, `updated_at`. `emails` is the pre-Haiku column and is no longer written or read. `get_conn()` is the only access point (WAL, `row_factory=sqlite3.Row`, commit on clean exit / rollback on exception, new connection per call). `exported` is export's history of the addresses it has listed (kept by plain `reset`). `runs` has one row per app run (file name, batch, state, times, counts, tokens, cost, CSV path, error); `run` in the terminal doesn't write it. `stop_orphaned_runs()` marks runs left `running` by a crash as `stopped`; it is for app start, not `init_db()`. `init_db()` is idempotent and adds any column in `_ADDED_COLUMNS` that an older database lacks. There is no schema-version table.

**Runner** — `runner.py`. `run_pipeline()` is the one definition of the order: ingest → crawl → analyze → rescan → analyze again if the rescan gained a page → export. The `run` command calls it unscoped, so a stage takes every pending row; `scoped=True` limits the stages and the export to the batch ingest just stamped. `Run` is the app's side: one run at a time in a background thread with its own event loop (`start`, `stop`, `resume`, `snapshot`, `join`). It does its own preflight, records the run in the `runs` table and writes `data/outputs/runs/run-<id>.csv` and `run-<id>-hypermail.csv`, also after a stop or failure once the list has been read. `resume` works on a stopped or failed run's batch and never reads the CSV again. Ingest and export run on a worker thread (`_in_thread`); a thread can't be cancelled, so a stop waits for it to finish (export uses fixed temp file names, so two must not overlap).

**Config** — `config.py`. Paths, `CRAWL_*`, `LLM_*`, `BLOCKED_DOMAINS` (input URLs and contact links), `BLOCKED_LINK_DOMAINS` (newsletter and site-builder hosts, contact links only, since an author's own site may be hosted there), `JUNK_EMAIL_DOMAINS` (placeholders and website builders, dropped), `FREE_MAIL_DOMAINS`. Pure constants; not env-overridable except `ANTHROPIC_BASE_URL` (read in `analyze.py`). `LLM_EFFORT` is `medium` because `low` listed carts and homepages as contact links (tested on 342 sites). `CRAWL_PAGE_TIMEOUT` is 30 because the slowest of 992 good pages took 16 s.

**`utils.py`** — `is_blocked_url(url, domains=BLOCKED_DOMAINS)`: true if the host (minus `www.`) is in or under an entry. `clean_url`, `page_key` and `site` are the only URL normalization; `site`/`page_key` raise `ValueError` on malformed URLs.

**Desktop app** — `app.py` (window and `--self-check`), `window_api.py` (what the page can call), `ui/` (the page: Run, Results, Settings; package data), `keychain.py` (the API key, via `keyring`), `awake.py` (`caffeinate` during a run). `setup_environment()` points Playwright, crawl4ai and tiktoken at the per-user app folder (`AUTHOR_CRAWLER_HOME` overrides it) and must run before they are imported, so `app.py` imports them, and `window_api`/`crawl`/`analyze`, inside functions only. `install_browser()` runs at every start and downloads only what is missing. `Api` methods return a dict and never raise; every public attribute is exposed to the page, so state has underscore names. `save_results` applies today's do-not-email list to both saved files and saves nothing if it can't be read. The key in the keychain is put into the environment before a run (`.env` or the shell is the fallback). `packaging/author_crawler.spec` adds `ui/` and keyring's backends and metadata, leaves the browser out and filters out `patchright`, whose own PyInstaller hook adds it back.

Page and window rules:
- **Scraped text goes on the page with `textContent` only**, never `innerHTML`; links stay plain text.
- **The CSP needs `'unsafe-eval'`**: pywebview builds its bridge with `new Function` and `eval`, and without it the page can't call Python. Nothing else is loosened; no inline or outside scripts.
- **Quit mid-run**: the `closing` handler runs on the UI thread, where `create_confirmation_dialog` would deadlock. So it returns False, asks from another thread, then `api._shutdown()` and `window.destroy()` (which calls no handler). This covers the close button and Cmd+Q. Don't call `_shutdown()` after `webview.start()` only: Cmd+Q ends the process without returning.

## Invariants and gotchas

- **Imports are package-relative** (`from .config import …`). Install with `pip install -e .`; tests work without it (`pythonpath` in `pyproject.toml`). `config.PROJECT_ROOT` is derived from the source path, so a non-editable install would put `data/` in the wrong place.
- **`.env` is loaded once at import of `analyze.py`** (`load_dotenv(PROJECT_ROOT / ".env")`). Only `ANTHROPIC_API_KEY` and `ANTHROPIC_BASE_URL` are read. A variable already set in the shell wins over `.env`.
- **DB writes happen only in the main coroutine** after each `as_completed` yield, in both async stages. Keep it that way; workers return their result, they never open connections.
- **`author_emails` NULL means "never analyzed by Haiku"; `''` means "nothing found".** Export relies on the difference.
- **Earlier results survive** a failed re-crawl or re-analysis; only a new successful analysis (or `reset`) replaces them. A successful crawl always sets `analyze_status` back to `pending`.
- **Exit codes**: `crawl` and `analyze` return 1 when there was work and none of it succeeded. `run` then still exports the reasons and returns 1 at the end. Only a failed preflight, a failed ingest or `ABORTED` stops `run` before export.
- **`reset` destroys data** (markdown, emails, links) for every row in every batch. It asks first; `--yes` skips. `--hard` backs up to `data/backups/`.
- **crawl4ai prints to the terminal unless told not to** — pass `verbose=False` to every `BrowserConfig` and `CrawlerRunConfig`; its logger bypasses Python `logging`.
- **`crawl.py` logs one line per finished site** (outcome and seconds). The reasons are also in `crawl_error` and the export's `note`.
- **`result.status_code` is the first hop's status** in crawl4ai, so any redirect reads 301. `check_page()` trusts it only from 400 up; the page text decides.
- **WordPress.com walls**: "Checking your browser" clears after a few seconds, but is often followed by a "Confirm you are human" page. The crawler stops there on purpose: no CAPTCHA solving, no stealth mode.
- **Two browser identities, in this order on purpose.** crawl4ai's default claims Chrome 116 on Linux while page scripts see version 140 on a Mac; WordPress.com's check reacts to that. The real identity says `HeadlessChrome`, which clears WordPress.com (1 of 27 sites blocked instead of 8 to 12, at any speed; December 2026) but is refused by some sites that load with the default. So: default first, real one only for blocked sites. Never the reverse: falling back to a false identity after an honest refusal is evasion.
- **`brotli>=1.2` is needed** by the Anthropic SDK; with 1.1 every API call fails as a "Connection error" (after being billed).
- **`batch_id` means "the last input file that named this URL."** Re-ingesting an old CSV pulls its URLs into the newest batch.
- **Lists are stored joined with `"; "`** and split on `";"`, so a URL containing `;` would be torn apart.
- **Dependencies are pinned** in `pyproject.toml`; there is no `requirements.txt`. `packaging/constraints.txt` fixes every version for app builds only.
- **`playwright` decides the browser version** (1.55.0 is Chromium 140), and bot checks react to that. All crawl results so far are from 140; compare on real sites before upgrading.
- **`scrape` and `discover` never touch the DB** (`pipeline._NO_DB_COMMANDS` skips `init_db()`); `scrape` needs no API key, `discover` needs one only for the Claude step.
- **Recipes are config, not code, but treat them as untrusted-ish**: `load_recipe` validates everything. Claude's output is never used directly as a rule, selector or URL; it only picks among links discovery offered, and the DOM derives and verifies the rule.
- **`first_external` is for hand-written recipes only.** Discovery never emits it (the first outside link is usually the publisher's); `follow` may not use it.
- **Only `bookfest` and `mca_store` have been sampled on the live sites.** The other recipes may not match what the retired scripts produced. If one is wrong, restore the script from git (`git show be5a71d:src/author_crawler/scrapers/<name>_crawl.py`; names: awards, bookfest, ibpa, mca_store, naiwe, pageturner) to compare. See `docs/ROADMAP.md`.
- The `new-award-scraper` skill (`.claude/skills/`) starts with `discover --report-only` and falls back to a standalone script only when the recipe format can't express the site.

## Testing

`unittest`-style classes run by pytest. Every DB-touching test does `patch.object(db, "DB_PATH", tmp_path / "x.db")` then `db.init_db()` — patch `db.DB_PATH`, not `config.DB_PATH`. crawl4ai and anthropic are replaced with fakes at the module attribute (`patch.object(crawl, "AsyncWebCrawler", Fake)`, `patch.object(analyze, "AsyncAnthropic", fake_cls)`); the Anthropic fakes are in `tests/fakes.py`. `tests/conftest.py` overrides the API key and base URL so no test can spend money, and replaces `export.check_domains` so no test does DNS lookups; tests that call `cmd_run` must fake or patch the preflight. Integration fixtures (`AUTHOR_URLS`, `make_authors_csv`) are in `tests/integration/__init__.py`. Scraper tests (`test_recipe`, `test_rules`, `test_engine`, `test_fetch`, `test_discover*`, `test_scrape_cli`) are offline: fake award sites (URL → HTML, with nav, footer and sponsor chrome) are built in `tests/sites.py`, and `FakeFetcher` in `tests/fakes.py` serves them. The discover CLI tests patch `discover.make_fetcher`, the factory behind `make_fetchers` (returning a `FakeFetcher`), and `analyze.AsyncAnthropic` (conftest sets a key, so an unpatched run would reach the Claude step). The repo is public: use made-up addresses in tests, never real ones.

## Data on disk

`data/pipeline.db` holds every run's pages and results. Don't delete it; use a copy for experiments. Rows from before the Haiku switch (June 2026) have been processed and exported; they need no repair or migration. `data/` inputs, outputs and the DB, and `logs/`, are gitignored. `data/inputs/authors.csv` currently contains IBPA scraper output, not a hand-made list.

## Preferences

- Use `python3`, not `python`, in any command you run or show.
- Don't commit `data/` or `.env`.
