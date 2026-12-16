# Roadmap

One item at a time: finish it, do a real run, then pick the next. Counts below come from the
2026-06-25 run (369 rows) as measured in the September–November 2026 audit.

## Next

### 1. Scraper fixes
Recipes and the engine (`scrape`, `discover`) already dedup, stop on a repeated last page, use `is_blocked_url` and write the `source_url` column. The skill reference no longer has the wrong `arun` example or the looping offset pattern. What is left is for the six old `*_crawl.py` scripts only:
- Page Turner has no dedup (491 rows, 369 unique) and an unguarded `future.result()`.
- NAIWE uses `lstrip("www.")`, which strips characters, not the prefix; its link regex lets junk through.
- Use `is_blocked_url` everywhere instead of four blocklists. Logs to `logs/`, CSVs to `data/inputs/`, regardless of working directory.
- Name the second CSV column `source_url`.
- Or retire the scripts once their recipes are checked against the live sites (open question).

### 2. Check the six recipes against the live sites
Run each recipe in `recipes/` and compare with the old script's output. They were written by hand and have never run on the real sites.

## Future features (not now)

- **OpenRouter as a second fallback provider**, for when the Claude API is down or out of credit. Provider code in `analyze.py` is confined to `make_client()`, `build_request()`, `_create_with_retry()` and `_reply_text()`.
- **GUI groundwork:** a library API with progress and cancellation, run history, and `robots.txt` and per-host delay. Nothing in the pipeline depends on it.
- Progress bars and a richer `status`, schema versioning with timestamps and token/cost capture, a shared scraper framework, key/model profiles, CI, and `reset --batch` / `retry --batch --reason --dry-run`.

## Rules

- Each fix lands with a test that fails without it.
- Never delete `data/pipeline.db`. Never commit `data/` or `.env`.
