# Roadmap

One item at a time: finish it, do a real run, then pick the next. Counts below come from the
2026-06-25 run (369 rows) as measured in the September–November 2026 audit.

## Next

### 1. Crawl finds the contact page
- `crawl.py` compares hosts strictly with the **input** URL, so absolute `www.` links are rejected when the input has no `www.` (and the reverse). Compare without `www.`, using the post-redirect URL. 39 of 347 sites had a contact link on the homepage rejected this way; 28 of those have no email.
- All 22 failures say `No successful pages returned`. Store `error_message` and the status code with a short prefix (`dns:`, `timeout:`, `blocked:`, `gone:`, `local-network:`).
- `verbose=False` on crawl4ai; log one line per site in `crawl.py`; silence `httpx` INFO.
- 30 s page timeout (default is 60) and a per-site time budget that keeps what was fetched.
- Delete the unused `CRAWL_MAX_DEPTH` and `CRAWL_KEYWORD_WEIGHT`.

### 2. Cleaner export
- Skip bot-wall, parked and placeholder pages before the LLM. 10 "Checking your browser" pages were billed and exported blank.
- Drop placeholder emails, `wix.com` support links, bare homepages and URLs with an email glued on. Keep agent and publicist emails, flagged.
- Block newsletter hosts and bookstores.
- One row per input URL, with status and reason. 28 of 369 are currently missing.
- One shared `"; "` separator for `analyze.py` and `export.py`. Raise `LLM_MAX_TOKENS` (reasoning tokens share it).

### 3. Cleaner input
- Normalize URLs (lowercase host, trailing dot, fragment, tracking parameters).
- Report cells that are not exactly one URL; count in-file duplicates separately from rows already in the database.
- Refuse an export CSV as input.
- Record the source award and its page URL (two new columns on `authors`).

### 4. Scraper fixes
- Page Turner has no dedup (491 rows, 369 unique) and an unguarded `future.result()`.
- NAIWE uses `lstrip("www.")`, which strips characters, not the prefix; its link regex lets junk through.
- Use `is_blocked_url` everywhere instead of four blocklists. Logs to `logs/`, CSVs to `data/inputs/`, regardless of working directory.
- Name the second CSV column `source_url`.
- Skill reference: the `arun(wait_for=3.0)` example is wrong, and its offset pagination loops on sites that repeat the last page.

## Tabled

GUI groundwork (library API with progress and cancellation, run history, robots.txt and per-host
delay), progress bars and a richer `status`, schema versioning with timestamps and token/cost
capture, a shared scraper framework, key/model profiles, CI, and `reset --batch` /
`retry --batch --reason --dry-run`.

## Rules

- Each fix lands with a test that fails without it.
- Never delete `data/pipeline.db`. Never commit `data/` or `.env`.
