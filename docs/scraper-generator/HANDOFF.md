# Scraper generator — handoff

Read this first if you are picking this work up in a fresh session.

## Goal (from the user)

Give the app an award-site link; it works out the site's structure before crawling and produces a
scraper for it — a generator for the award-site crawlers in `src/author_crawler/scrapers/*_crawl.py`.

## Decisions made

| Decision | By | Notes |
|---|---|---|
| Approach A: JSON **recipe** + one shared **engine** (not generated `.py` files) | user | |
| Discovery is **DOM-first**: structure from rendered HTML (link groups by URL shape, pagination, comparing sample detail pages); Claude only when DOM signals don't settle it | user | |
| Workflow: a Sonnet 5.5 subagent (medium effort) writes code; the Opus session reviews and tests | user | |
| Existing six `*_crawl.py` scrapers were left untouched while building; six recipes re-express them | orchestrator | superseded: the user chose to retire them (see open question 2); ROADMAP "Scraper fixes" item removed |
| Recipes live in `recipes/` at repo root (committed), `config.RECIPES_DIR` | orchestrator | |
| Discovery fallback model: `claude-sonnet-5-5`, one config constant (was `claude-opus-5-5`) | user, 2026-12-16 | request unchanged; Sonnet 5.5 accepts the same shape |
| Precision over recall: ambiguous detail pages skipped; discovery writes no recipe when unsettled | orchestrator | per CLAUDE.md |
| Tests are offline only (fake sites); this container's proxy blocks award sites | constraint | live check needs the user's machine or allowed hosts |

## Specs

- `design.md` — recipe format, rules, engine, fetchers, `scrape` CLI (stage 1)
- `design-stage2.md` — DOM-first discovery + `discover` CLI (stage 2)
- Stage 3: `design-stage3.md` (written). Summary: Claude fallback at the `Unsettled` points. Plan: `client.beta.messages.create`
  with `model=DISCOVER_LLM_MODEL`, `betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`,
  `output_config={"effort": "high", "format": {"type": "json_schema", ...}}`, no sampling params, no
  `thinking` param (adaptive by default on both Opus 5.5 and Sonnet 5.5). Claude only picks among discovered candidates or fills a
  rule from the fixed vocabulary; its answer goes through `load_recipe` + the sample run like any other.
  Page text is untrusted input: say so in the system prompt. Reuse analyze.py's client/retry conventions
  (max_retries=0 + own retry, StageAbort-style handling of 401/402/404). Tests with `tests/fakes.py`.
  SDK: anthropic 2.21.0 has `fallbacks`, `betas`, `output_config` on `beta.messages.create` (checked).
- Stage 4: docs — CLAUDE.md (architecture + commands), README, ROADMAP (scraper fixes item), the
  `new-award-scraper` skill (point it at `discover`/`scrape`).

## Status

- [x] Proposal, approach chosen (A, DOM-first)
- [x] Stage 1 — engine/recipes/scrape — done, reviewed, 409 tests pass
- [x] Stage 2 — discovery — done, reviewed (2 rounds), 512 tests pass
- [x] Stage 3 — Claude fallback — done, reviewed, 566 tests pass
- [x] Stage 4 — docs (CLAUDE.md, README, ROADMAP, new-award-scraper skill) — done, reviewed
- [x] Retire the six old scrapers (user decision) — scripts removed; CLAUDE.md, README, ROADMAP (live check is now item 1), skill, design.md and the recipe notes updated; 566 tests pass
- [x] Final review, push (566 tests; no data/, .env or old-scraper changes). No PR unless the user asks.

Baseline before this work: 218 tests passing (`python3 -m pytest tests/ -q`).
Branch: `claude/optimistic-brahmagupta-bivbgu`.

## Open questions for the user (non-blocking)

1. ~~Discovery fallback model: Opus 5.5 or Sonnet 5.5?~~ **Answered 2026-12-16: Sonnet 5.5.** Switched in `config.DISCOVER_LLM_MODEL`.
2. ~~Retire the six old `*_crawl.py` scripts?~~ **Answered 2026-12-16: retire them.** Done on this branch;
   restore any from git with `git show be5a71d:src/author_crawler/scrapers/<name>_crawl.py`.
3. Allow a few award hosts in the cloud environment for a live end-to-end check, or run it locally?

## Worklog

See `worklog.md`.
