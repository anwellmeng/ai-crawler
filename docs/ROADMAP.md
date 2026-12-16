# Roadmap

One item at a time: finish it, do a real run, then pick the next. Counts below come from the
2026-06-25 run (369 rows) as measured in the September–November 2026 audit.

## Now

**Desktop app.** The plan, progress and next steps are in `docs/HANDOFF.md`.

## Next

### 1. Scraper fixes
- Page Turner has no dedup (491 rows, 369 unique) and an unguarded `future.result()`.
- NAIWE uses `lstrip("www.")`, which strips characters, not the prefix; its link regex lets junk through.
- Use `is_blocked_url` everywhere instead of four blocklists. Logs to `logs/`, CSVs to `data/inputs/`, regardless of working directory.
- Name the second CSV column `source_url`.
- Skill reference: the `arun(wait_for=3.0)` example is wrong, and its offset pagination loops on sites that repeat the last page.

## Future features (not now)

- **OpenRouter as a second fallback provider**, for when the Claude API is down or out of credit. Provider code in `analyze.py` is confined to `make_client()`, `build_request()`, `_create_with_retry()` and `_reply_text()`.
- `robots.txt` and a per-host delay.
- Upgrade `playwright` (and its Chromium 140) after comparing block rates on real sites.
- Progress bars and a richer `status`, schema versioning with timestamps and token/cost capture, a shared scraper framework, key/model profiles, CI, and `reset --batch` / `retry --batch --reason --dry-run`.

## Rules

- Each fix lands with a test that fails without it.
- Never delete `data/pipeline.db`. Never commit `data/` or `.env`.
