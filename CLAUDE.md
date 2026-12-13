# CLAUDE.md

Guidance for Claude Code when working in this repository. This file describes **how the code works today**. Known bugs and planned work are in `docs/ROADMAP.md`. Don't duplicate roadmap content here; link to it.

## What this is

A four-stage CLI pipeline: a CSV of author-website URLs → headless-browser crawl (crawl4ai/Playwright) → LLM extraction of emails and contact-form links (OpenRouter via the `openai` SDK) → CSV of contacts. All inter-stage state is one SQLite table (`data/pipeline.db`); every stage is resumable because it only picks up rows in the status it expects.

Six standalone scraper scripts (`src/author_crawler/scrapers/*_crawl.py`) each scrape one book-award website to *produce* the input CSV. They are not wired into the pipeline.

## Commands

```bash
pip install -e ".[dev]"
crawl4ai-setup                                  # one-time: installs Playwright Chromium
cp .env.example .env                            # then set OPENROUTER_API_KEY

# Full pipeline (default input: data/inputs/authors.csv)
python3 -m author_crawler run [--input FILE] [--all] [--concurrency N]

# Individual stages
python3 -m author_crawler ingest [--input FILE]
python3 -m author_crawler crawl [--concurrency N]
python3 -m author_crawler analyze [--concurrency N]
python3 -m author_crawler export [--all]        # default: latest ingestion only

# Inspection / recovery
python3 -m author_crawler status
python3 -m author_crawler retry [--crawl] [--analyze]   # failed/skipped rows → pending
python3 -m author_crawler dump-md [URL]         # markdown → data/outputs/md_dumps/
python3 -m author_crawler debug-analyze URL     # send the same request analyze sends, print raw reply
python3 -m author_crawler reset [--yes]         # DESTRUCTIVE: wipes markdown + results, all rows → pending
python3 -m author_crawler reset --hard [--yes]  # DESTRUCTIVE: backs up to data/backups/, deletes the DB

# Tests (no network; no real API key)
python3 -m pytest tests/ -q
python3 -m pytest tests/unit/test_crawl.py::TestCrawl::test_crawl_stores_markdown_in_db

# Award scrapers — each is standalone; run with --help for its flags
python3 -m author_crawler.scrapers.pageturner_crawl --output data/inputs/pageturner_authors.csv
```

## Architecture

**Entry point** — `pipeline.py` (run via `__main__.py`). argparse CLI; `_COMMANDS` dict maps subcommand → `cmd_*`. Arguments are parsed before `_configure_logging()` and `init_db()`, so `--help` creates no files. `_preflight()` runs `analyze.check_llm()` and/or `crawl.check_browser()` before `run`, `crawl` and `analyze`. Ctrl-C exits 130. Logging goes to `logs/pipeline.log` only; user-facing text uses `print()`.

**Stages**

1. `ingest.py` — reads column 0 of the CSV. Row 1 is treated as a header if it is a known header word *or* doesn't parse as `scheme://netloc`. URLs on `BLOCKED_DOMAINS` (config) are skipped via `utils.is_blocked_url`. Each run computes `batch_id = MAX(batch_id)+1` and stamps it on **every** URL in the file — new and pre-existing — via `INSERT … ON CONFLICT(url) DO UPDATE SET batch_id`. Crawl/analyze columns are never touched by ingest. URLs are stored **verbatim** (no normalization).
2. `crawl.py` — one shared `AsyncWebCrawler`, one `asyncio.Semaphore(CRAWL_CONCURRENCY)`, one task per `pending` row, drained with `as_completed`. Per site: fetch the root with `crawler.arun()`, then fetch up to `CRAWL_MAX_PAGES-1` **same-host** internal links whose path or anchor text matches `CRAWL_KEYWORDS` (`contact`, `email`), sequentially inside the same semaphore slot. Markdown is joined with `\n\n` and stored in `authors.markdown`. There is no `BestFirstCrawlingStrategy` (removed in `4382e5c`) and no deep-crawl beyond one hop.
3. `analyze.py` — rows where `crawl_status='crawled' AND analyze_status='pending'`. Token-counts with tiktoken (`cl100k_base`); `< 20` tokens → `skipped`; `> LLM_TOKEN_LIMIT` (16 000) → **truncated** from the bottom, not skipped. `build_request()` is the one definition of the request (used by the stage, the preflight and `debug-analyze`). Calls `AsyncOpenAI(base_url=OPENROUTER_BASE_URL)` with `response_format={"type":"json_object"}` and `extra_body={"reasoning":{"effort":"low"}}`. Retries `RateLimitError/APITimeoutError/InternalServerError/APIConnectionError` up to 6 attempts (exponential, stretched to `Retry-After`, capped at 60 s; SDK retries are off). HTTP 401/402/404 raise `StageAbort`: the stage stops, returns 1, and unprocessed rows stay `pending`. Any other error marks the row `failed`. Parses JSON with a fallback that extracts the first `{…}` block. Writes `emails`/`contact_links` as `"; "`-joined strings.
4. `export.py` — `analyze_status='done'` rows, scoped to `batch_id = MAX(batch_id)` unless `--all`. Always overwrites `data/outputs/export.csv` with columns `url,emails,contact_links`. Re-filters `contact_links` through `is_blocked_url`. `dump_markdown(url=None)` writes `data/outputs/md_dumps/{md5(url)[:12]}.md`.

**DB** — `db.py`. Single `authors` table: `url` PK; `crawl_status`, `markdown`, `crawl_error`; `analyze_status`, `analyze_error`, `emails`, `contact_links`; `batch_id`; `created_at`, `updated_at`. `get_conn()` is the only access point (WAL, `row_factory=sqlite3.Row`, commit on clean exit / rollback on exception, new connection per call). `init_db()` is idempotent and migrates pre-`batch_id` DBs by adding the column and setting legacy rows to batch 0. There is no schema-version table.

**Config** — `config.py`. Paths, `CRAWL_*`, `LLM_*`, `BLOCKED_DOMAINS`. Pure constants; not env-overridable except `OPENROUTER_BASE_URL` (read in `analyze.py`). Live values: `CRAWL_CONCURRENCY=10`, `CRAWL_MAX_PAGES=8`, `LLM_MODEL="openai/gpt-oss-20b"`, `LLM_MAX_TOKENS=1_000`, `LLM_CONCURRENCY=10`, `LLM_TOKEN_LIMIT=16_000`. `CRAWL_MAX_DEPTH` and `CRAWL_KEYWORD_WEIGHT` are defined but **unused** (leftovers).

**`utils.py`** — `is_blocked_url(url)`: true if the host (minus `www.`) is in or under a `BLOCKED_DOMAINS` entry.

## Invariants and gotchas

- **Imports are package-relative** (`from .config import …`). Install with `pip install -e .`; tests work without it (`pythonpath` in `pyproject.toml`). `config.PROJECT_ROOT` is derived from the source path, so a non-editable install would put `data/` in the wrong place.
- **`.env` is loaded once at import of `analyze.py`** (`load_dotenv(PROJECT_ROOT / ".env")`). Only `OPENROUTER_API_KEY` and `OPENROUTER_BASE_URL` are read.
- **DB writes happen only in the main coroutine** after each `as_completed` yield, in both async stages. Keep it that way; worker coroutines return tuples, they never open connections.
- **Exit codes**: `crawl` and `analyze` return 1 when there was work and none of it succeeded, which makes `run` stop. So `run` right after `retry` can stop at crawl if every retried site is still dead; run `analyze` and `export` directly then.
- **`reset` destroys data** (markdown, emails, links) for every row in every batch. It asks first; `--yes` skips. `--hard` backs up to `data/backups/`.
- **crawl4ai prints to the terminal** — `BrowserConfig()` and `CrawlerRunConfig()` default `verbose=True`, and crawl4ai's logger bypasses Python `logging`. The crawl stage is noisy despite the "terminal stays clean" comment in `pipeline.py`.
- **`crawl.py` never logs.** `logs/pipeline.log` is mostly `httpx` INFO lines from the analyze stage.
- **Crawl failures all read `"No successful pages returned"`** — `root.error_message` is discarded.
- **Same-host check is strict** (`parsed.netloc != base_host`): sites that redirect between `example.com` and `www.example.com` may get no sub-pages crawled. See roadmap item 1.
- **`batch_id` means "the last input file that named this URL."** Re-ingesting an old CSV pulls its URLs into the newest batch. There is no record of which award site a URL came from.
- **Separator mismatch**: analyze joins with `"; "`, export splits on `";"`. Works because `urlsplit` strips leading whitespace on Python ≥ 3.11.
- **Dependencies are pinned** in `pyproject.toml`; there is no `requirements.txt`.
- The `new-award-scraper` skill (`.claude/skills/`) still has a wrong `arun` example and pagination pattern; see roadmap item 4.

## Testing

`unittest`-style classes run by pytest. Every DB-touching test does `patch.object(db, "DB_PATH", tmp_path / "x.db")` then `db.init_db()` — patch `db.DB_PATH`, not `config.DB_PATH`. crawl4ai and openai are replaced with fakes at the module attribute (`patch.object(crawl, "AsyncWebCrawler", Fake)`, `patch.object(analyze, "AsyncOpenAI", fake_cls)`). `tests/conftest.py` overrides the API key and base URL so no test can reach OpenRouter; tests that call `cmd_run` must fake or patch the preflight. Integration fixtures (`AUTHOR_URLS`, `make_authors_csv`) are in `tests/integration/__init__.py`. Nothing tests the award scrapers or the crawl-failure details.

## Data on disk

`data/pipeline.db` holds the only copy of the last real run (369 rows, 2026-06-25). Don't delete it. `data/` inputs, outputs and the DB, and `logs/`, are gitignored. `data/inputs/authors.csv` currently contains IBPA scraper output, not a hand-made list.

## Preferences

- Use `python3`, not `python`, in any command you run or show.
- Don't commit `data/` or `.env`.
