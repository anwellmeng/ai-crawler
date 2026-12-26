# Roadmap

One item at a time: finish it, do a real run, then pick the next. Counts below come from the
2026-06-25 run (369 rows) as measured in the September–November 2026 audit.

## Now

**Desktop app.** The plan, progress and next steps are in `docs/HANDOFF.md`.

**Private web app.** Design, decisions and status are in `docs/WEB.md`.

## Next

### 1. Check the recipes against the live sites
Run each recipe in `recipes/` with `scrape NAME --sample 5`, then in full. They were written by hand; only `bookfest` and `mca_store` have been sampled on the real sites. To compare with the retired scripts' output, restore one from git (`git show be5a71d:src/author_crawler/scrapers/<name>_crawl.py`).

### 2. Small fix: an award file whose recipe is a text

The desktop's **Import award file…** passes `"recipe": "some text"` to `load_recipe`, which reads a text as the path of a file on this computer. Only a valid recipe file would load, and nothing is sent anywhere, but an imported file shouldn't choose what is read. The web app refuses it (`web/shelf.py`); `sharing.check_award` should too.

## Future features (not now)

- **Mac download of the app** (was step 4 of the app plan). A public `.dmg` on GitHub Releases with no key or contact data inside, Apple silicon first; Intel needs its own build. No paid Apple signing, so each user approves the app in System Settings.
- **Windows download** (was step 5). Built on GitHub's Windows machines, unsigned, and tried on a real Windows PC. A windowed build has no stdout, so `--self-check` needs another way to report there.
- **OpenRouter as a second fallback provider**, for when the Claude API is down or out of credit. Provider code in `analyze.py` is confined to `make_client()`, `build_request()`, `_create_with_retry()` and `_reply_text()`.
- `robots.txt` and a per-host delay.
- Upgrade `playwright` (and its Chromium 140) after comparing block rates on real sites.
- Progress bars and a richer `status`, schema versioning with timestamps and token/cost capture, key/model profiles, CI, and `reset --batch` / `retry --batch --reason --dry-run`.

## Rules

- Each fix lands with a test that fails without it.
- Never delete `data/pipeline.db`. Never commit `data/` or `.env`.
