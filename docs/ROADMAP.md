# Roadmap

One item at a time: finish it, do a real run, then pick the next. Counts below come from the
2026-06-25 run (369 rows) as measured in the September–November 2026 audit.

## Next

### 1. Quieter, steadier crawl
- `verbose=False` on crawl4ai; log one line per site in `crawl.py`; silence `httpx` INFO.
- 30 s page timeout (default is 60) and a per-site time budget that keeps what was fetched.
- Delete the unused `CRAWL_MAX_DEPTH` and `CRAWL_KEYWORD_WEIGHT`.

### 2. Fewer bounces
- Check that each email's domain can receive mail (DNS MX lookup) before export. An address can be copied correctly from a page and still be dead.
- Block newsletter hosts and bookstores in `contact_links`; drop bare homepages.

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

## Future features (not now)

- **OpenRouter as a second fallback provider**, for when the Claude API is down or out of credit. Provider code in `analyze.py` is confined to `make_client()`, `build_request()`, `_create_with_retry()` and `_reply_text()`.
- **GUI groundwork:** a library API with progress and cancellation, run history, and `robots.txt` and per-host delay. Nothing in the pipeline depends on it.
- Progress bars and a richer `status`, schema versioning with timestamps and token/cost capture, a shared scraper framework, key/model profiles, CI, and `reset --batch` / `retry --batch --reason --dry-run`.

## Rules

- Each fix lands with a test that fails without it.
- Never delete `data/pipeline.db`. Never commit `data/` or `.env`.
