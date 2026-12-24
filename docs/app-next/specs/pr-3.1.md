# PR 3.1 spec: Award Library foundation

Source: `docs/HANDOFF-app-next.md` Phase 3 §1, §3 and §5, and `docs/app-next/plan.md` row 3.1 and §6.
Built on PR 2.3. Where this file and the plan differ, this file wins.

## Goal
- The packaged app carries the six built-in award definitions. Today `RECIPES_DIR` points into the
  source tree and the PyInstaller spec bundles only `ui/`, so a built app has no recipes.
- One award format, `.award.json`, portable from the start. 3.6 shares it by file. Collecting
  comes in 3.2, guided discovery in 3.3.
- A read-only **Award Library** in the Run tab: name, site, editions, verification, last collection
  and yield.
- Collection history tables, so the library can show "never collected" now and 3.2 can fill them.

Nothing here crawls, calls Claude or changes the CLI's `scrape` and `discover`.

## 1. Bundled definitions
- `recipes/*.json` stays the one source of recipes. The CLI's `scrape NAME` is unchanged.
- **New `recipes/library.json`:** what a recipe doesn't say about an award.
  - Format: `{"version": 1, "awards": {"<recipe name>": {"name": ..., "editions": [...]?, "verified": "sample"?}}}`.
  - `name`: the display name. Use these; the owner can correct them in the file:
    - bookfest: "The BookFest"
    - ibpa: "IBPA Book Awards"
    - indie_excellence: "National Indie Excellence Awards"
    - mca_store: "Mom's Choice Awards store"
    - naiwe: "NAIWE"
    - pageturner: "Page Turner Awards"
  - `editions`: only for a recipe whose seeds are `urls`. It is a list of `{key, label, urls}` whose
    URLs together are exactly the recipe's `seeds.urls`, each URL once. Pageturner gets `2022`,
    `2023`, `2024` and `2025`; 2025 has both of its pages.
  - `verified`: `"sample"` for `bookfest` and `mca_store`, the two sampled on the live sites (CLAUDE.md).
    Leave it out for the rest.
  - It is validated strictly, like a recipe: unknown keys, a missing or extra award, and edition URLs
    that don't match the seeds are all errors. A test checks that every recipe file has an entry and
    every entry a recipe file.
- **PyInstaller:** `packaging/author_crawler.spec` adds `recipes/` as data at `author_crawler/recipes`.
- **`config.bundled_recipes_dir()`:** returns `Path(sys._MEIPASS) / "author_crawler" / "recipes"`
  when `sys.frozen`, else `RECIPES_DIR`. It is a function, so a test can fake a frozen app without
  reloading `config`.

## 2. The award file (`.award.json`, version 1)
```json
{"format": "author-crawler-award", "version": 1,
 "id": "pageturner", "name": "Page Turner Awards", "site": "https://pageturnerawards.com",
 "editions": [{"key": "2022", "label": "2022", "urls": ["https://pageturnerawards.com/2022-award-winners"]}],
 "based_on": "<sha256>",
 "recipe": { "...": "the strict recipe, as recipe_to_dict gives it, without discovery" }}
```
- `load_award(source) -> Award` is strict, like `load_recipe`, and raises `AwardError` (a `ValueError`)
  with a message fit to show:
  - It refuses unknown keys and a `format` that isn't this one.
  - It refuses a `version` above 1: "This award was made by a newer version of the app."
  - It refuses a recipe that has `discovery` (the file carries the rule, not how it was found).
  - It refuses an `id` that isn't a plain name (`[a-z0-9_]+`).
- **Editions** depend on the recipe's seeds:
  - **template:** computed from the variables, one edition per combination, in `expand_seeds`
    order. The key is the values joined by `-` (`spring-2026`, `19th`). The label is the values
    joined by a space, first letter capitalised (`Spring 2026`, `19th`). An `editions` key in the file
    is refused for these.
  - **urls:** taken from `editions`. If there is none, there is one edition, key `all`, label
    "All pages", with every URL.
  - **input:** taken from `editions`, which hold the user's start pages. With none, the award
    `needs_start_pages`.
  - Every edition URL must be http(s) and on the award's site: the same host as `site`, or under it,
    ignoring `www.` (`utils.site`). Keys must be unique, and the URLs must agree with the seeds for a
    urls recipe.
- `Award.edition_urls(keys) -> list[str]` gives the start URLs for the chosen editions, in edition
  order and deduplicated by `page_key`. 3.2 runs the recipe with these as its seeds.
- `award_to_dict` and `save_award(award, path)` write through a temp file and `os.replace`.
  `save_award` drops nothing and adds nothing beyond the format.
- `based_on` is optional, for a local copy of a built-in award: the sha256 of the built-in award's
  `award_to_dict` (with `based_on` left out, keys sorted) when the copy was made.

## 3. The library
- `awards.library() -> Library(awards, problems)`:
  - **Built-in awards** come from `bundled_recipes_dir()`: `library.json` plus each recipe.
  - **Local awards** come from `DATA_DIR / "awards" / *.award.json`: the per-user app folder in the
    app (`AUTHOR_CRAWLER_HOME`), the repo's `data/` in a terminal.
  - A local award with the id of a built-in one replaces it in the list, with `origin = "local copy"`.
    Any other local award has `origin = "yours"`. Built-in awards have `origin = "built in"`.
  - A local copy whose `based_on` differs from the current built-in fingerprint has
    `built_in_changed = True`: the app was updated, and the user's copy is kept.
  - A local file that can't be loaded is not listed, does not stop the others, and is reported in
    `problems` as `{file, message}` (file name only, not the full path).
  - A broken built-in definition is a bug: it raises, and a test covers all six.
- Upgrades never write to the local folder, and nothing in this PR writes there. 3.2, 3.3 and 3.6
  create local awards with `save_award`.

## 4. Collection history (schema v4)
- `collections`:
  - `id INTEGER PRIMARY KEY`, `award_id TEXT NOT NULL`, `edition_key TEXT NOT NULL`;
  - `started_at`, `finished_at` (ISO text);
  - `state TEXT NOT NULL` (`running`, `complete`, `partial`, `failed`, `stopped`);
  - `sample INTEGER NOT NULL DEFAULT 0`, `sites INTEGER`, `error TEXT`.
- `collection_sites`: `collection_id`, `url`, `source_url` (default `''`), `position`, with primary key
  `(collection_id, url, source_url)`.
- The migration is a stepwise v3 → v4, additive, in the same `BEGIN IMMEDIATE` pattern, with no
  backup (the v2 backup rule is unchanged). `SCHEMA_VERSION = 4`. Older code keeps working on v4.
- `awards.history(award_ids) -> {award_id: {edition_key: {collected_at, sites}}}`: the latest
  `complete` collection that is not a sample, per edition. Partial, failed, stopped, running and
  sample collections never count. Nothing writes these tables yet; tests insert rows directly.

## 5. Window
- `Api.list_awards()` returns `{awards: [...], problems: [...]}`. Each award:
  - `{id, name, site, origin, built_in_changed, verified, needs_start_pages}`;
  - `editions: [{key, label, collected_at, sites}]`;
  - `last_collected`: the newest `collected_at`, or None;
  - `last_yield`: the unique sites of that collection.
  It reads only.
- **Page**, Run tab: under New run, a card **Award Library**.
  - One row per award: name, site, an origin badge, "Sampled on the live site" or "Not checked yet",
    the number of editions with the first and last label, and "Never collected" or the date and yield.
  - **Editions** expands the full list.
  - An input award says "Needs its start pages."
  - Problems are listed under the card: "`file`: message".
  - A muted line says "Collecting from an award comes in the next update."
  - All text goes in with `textContent`.

## 6. Tests
- **Bundled:**
  - all six load, from `bundled_recipes_dir()` normally and from a faked frozen app (a temp
    `_MEIPASS` holding a copy of `recipes/`);
  - the spec file's datas include the recipes mapping;
  - manifest and recipe files agree.
- **Editions:**
  - bookfest: 14, starting `spring-2026`, `fall-2026`;
  - indie_excellence: `19th` … `13th`;
  - pageturner: 4, with 2025 holding two URLs;
  - mca_store: one, `all`;
  - ibpa and naiwe: `needs_start_pages`;
  - `edition_urls` order and deduplication.
- **Strict loading:** each refusal in §2 is a test, including an off-site edition URL, a duplicate key,
  version 2, `discovery`, and `editions` on a template award.
- **Library:**
  - a local copy replaces the built-in and sets `built_in_changed` when the fingerprint differs;
  - a "yours" award is listed;
  - a broken local file goes to problems and the others still list.
- **Schema:**
  - v3 → v4 on a v3 fixture;
  - `init_db` twice;
  - `history` ignores sample, partial, failed, stopped and running collections.
- **UI harness:**
  - the card lists the six with their editions;
  - an award name holding HTML shows as text;
  - a problem line shows.
- Every fix lands with a test that fails without it.
