# PR 3.1 implementer checkpoint (Award Library foundation)

Branch local/pr-1.2 (worktree /home/user/ai-crawler-1.2), from fbbd4a9. Spec: docs/app-next/specs/pr-3.1.md.

## Decisions
- `ordinal`/`var_values` moved from `scrapers/engine.py` into `scrapers/recipe.py` (engine re-imports them, old names kept):
  importing the engine pulls in crawl4ai/playwright, which `window_api` must not import before `setup_environment()`.
- Edition order follows `expand_seeds` (first template variable outermost): bookfest starts `spring-2026`, `spring-2025`
  (the spec's example "spring-2026, fall-2026" contradicts its own "expand_seeds order" rule; the rule won).
- `built_in_changed` is only True when the copy has a `based_on` that differs (no `based_on` = unknown, not flagged).
- Award `verified` is set by the library from the manifest, not stored in the file. A local copy has none.
- Recipe `site` must be on the award's `site`. A template that expands off-site, or to more than 500 editions, is refused
  (counted before expanding). Award files over 2 MB are refused.
- Two local files with one id: the first (by name) lists, the second is a problem.
- `history().sites`: the `collections.sites` column, else distinct urls in `collection_sites`.
- Page loads the library once at start (`loadAwards` in `init`).

## Changed files
config.py (bundled_recipes_dir), db.py (v4), awards.py (new), scrapers/recipe.py + engine.py (var_values move),
window_api.py (list_awards), ui/{index.html,app.js,style.css}, recipes/library.json, packaging/author_crawler.spec
(recipes data + `awards` hidden import), tests: unit/test_awards.py, unit/test_schema_v4.py, ui/test_awards_ui.py;
changed: tests/ui/harness.py (patches awards.local_dir), user_version asserts 3 -> 4 in test_migration_v2,
test_schema_v2, test_schema_v3; test_recipe.py shipped-recipes test skips library.json.

## Tests
Full suite: 958 passed. Mutation checks (each fails the named tests): off-site URL, version 2, history sample/state, frozen path, textContent.
Not checked: a real PyInstaller build.

## Review round 1 (second commit)
- Edition order: `year` is the outermost loop (bookfest: spring-2026, fall-2026, spring-2025 … fall-2020); no `year` keeps recipe order.
- `library` is a reserved recipe name: `scrape library` and `discover --name library` (also a derived name, or a target of recipes/library.json) refuse.
- A recipe file with no manifest entry is listed under its id (no `verified`) with one warning; a manifest entry with no recipe still raises.
  The repo test that every shipped recipe has an entry stays.
- Mutation (unlisted recipe raises again) fails test_a_recipe_without_an_entry_is_listed_under_its_id. Suite: 962 passed.
