# Roadmap

One item at a time: finish it, do a real run, then pick the next. Counts below come from the
2026-06-25 run (369 rows) as measured in the September–November 2026 audit.

## Next

### 1. Check the six recipes against the live sites
Run each recipe in `recipes/` with `scrape NAME --sample 5`, then in full. They were written by hand and have never run on the real sites. To compare with the retired scripts' output, restore one from git (`git show be5a71d:src/author_crawler/scrapers/<name>_crawl.py`).

## Future features (not now)

- **OpenRouter as a second fallback provider**, for when the Claude API is down or out of credit. Provider code in `analyze.py` is confined to `make_client()`, `build_request()`, `_create_with_retry()` and `_reply_text()`.
- **GUI groundwork:** a library API with progress and cancellation, run history, and `robots.txt` and per-host delay. Nothing in the pipeline depends on it.
- Progress bars and a richer `status`, schema versioning with timestamps and token/cost capture, key/model profiles, CI, and `reset --batch` / `retry --batch --reason --dry-run`.

## Rules

- Each fix lands with a test that fails without it.
- Never delete `data/pipeline.db`. Never commit `data/` or `.env`.
