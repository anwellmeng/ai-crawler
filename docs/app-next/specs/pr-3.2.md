# PR 3.2 spec: collect from an award, and one review for every list

Source: `docs/HANDOFF-app-next.md` Phase 3 §1, §3 and §4, and `docs/app-next/plan.md` row 3.2. Built
on PR 3.1 (awards, editions, the collection tables). Where this file and the plan differ, this file
wins.

## Goal
- **Collect** from an award in the window: choose editions, see progress, **Stop**. Every edition is
  recorded as complete, partial, failed or stopped. No Claude call, no API key, no preflight.
- A collection leads to **the same review** as a spreadsheet (PR 1.4's card), which now also shows
  where the list came from and an **estimate** of the Claude cost.
- **Export website URLs** from any review: an ingest-compatible CSV. This is not a mailing-list
  export and records nothing.
- A past collection can be **reviewed again** without collecting again, so it serves as the saved list.
- Every (author site, source page, award, edition) association survives into the run's
  `run_sources`.

Out of scope: several awards at once, "new editions only", retrying a partial edition (3.5);
discovery in the window (3.3).

## 1. Engine: keep every source
- `RunResult.pairs: list[tuple[str, str]]` holds every (author_url, source_page_url) after publisher
  filtering. It is deduplicated by (`page_key(author)`, `page_key(source)`), in extract order.
- `RunResult.rows` stays exactly as today ("first wins"), so the CLI's `scrape` output is unchanged.
  A test pins this: one author on two pages gives one row and two pairs.

## 2. Collecting (`collect.py`)
- **One collection = one award and the chosen editions.** Each edition is collected on its own:
  the recipe runs with `dataclasses.replace(recipe, seeds=Seeds(urls=edition_urls))`, using
  `engine.scrape` and the recipe's own fetcher.
  - A `collections` row per edition: `running` at its start.
  - At its end, one row per pair goes into `collection_sites`, with `url` = the author site (already
    `clean_url`'d by the engine), `source_url` and `position`.
  - Then `sites` is set (distinct `page_key`s), and the state:
    - `complete`: no failed fetches and at least one site;
    - `partial`: at least one site, and some pages failed (`error` names how many);
    - `failed`: no site, or an exception. `error` holds a plain sentence, e.g. "No author websites
      were found on these pages." A zero yield never counts as complete, so 3.5's "new editions only"
      will not skip it;
    - `stopped`: the user pressed **Stop** while this edition ran. Editions after it are not started
      and get no row.
- **Sample:** **Try a sample** collects the first chosen edition with `sample=5`. Its row has
  `sample = 1`, and `history()` never counts it (3.1). The sample's pairs are shown in the window
  (author site, page it was found on), not reviewed.
- **`Collector`**, like `runner.Run`: one background thread with its own event loop; `start`,
  `stop`, `snapshot`, `join`.
  - DB writes happen only in its main coroutine, after each edition.
  - **One job at a time:** a collection can't start while a run is busy, and a run can't start
    while a collection is busy. Use the existing `BUSY`-style refusals, worded for the case.
  - A recipe with `fetcher: "browser"` (five of the six) needs the app's browser: refuse with the
    setup problem until `get_state()` says it is ready.
  - `snapshot()`: award, sample flag, current edition, and for each chosen edition its state, sites
    and failed-page count; `busy`; the engine's last progress line.
- **Orphans:** at app start, collections left `running` become `stopped` (`db.stop_orphaned_collections`,
  called where `stop_orphaned_runs` is).
- **Input awards** (ibpa, naiwe):
  - The user types start pages, one URL per line. Each must be on the award's site, and duplicates
    are dropped by `page_key`.
  - Each page becomes an edition: key `p` + the first 10 hex digits of the sha1 of its `page_key`;
    label = the URL without its scheme.
  - They are saved as a local copy of the award (`save_award` into `awards.local_dir()`, with
    `based_on` = the built-in fingerprint), merged with the pages already there, so next time
    they're listed as editions.
  - An invalid line refuses the whole request, with the line number, and saves nothing.

## 3. From a collection to the review
- `planning`/`ingest` get **`plan_from_collections(collection_ids) -> ListPlan`**:
  - one `PlannedSite` per `page_key`, in collection order (editions in the order chosen), with every
    pair as a source (`source_url`, `source_award` = the source page's host, as for a spreadsheet);
  - `PlannedSite.awards: list[tuple[award_id, edition_key, source_url]]` carries the associations;
  - `file_name` = "`<award name>`: `<edition labels, joined by ', '>`", cut to 120 characters;
  - `blocked` counts sites on `BLOCKED_DOMAINS` (dropped, as ingest drops them), and `repeated`
    counts pairs that repeat a site.
  - Only `complete` and `partial` collections can be planned; anything else is refused.
- `store_list(plan, run_id)` also writes `run_sources.award_id` and `edition` from
  `PlannedSite.awards`. For a spreadsheet they stay `''`. The CLI is unchanged.
- **API:**
  - `preview_collection(collection_ids)` returns what `preview_list` returns, plus `source`:
    `{award, editions: [{label, state, sites, failed_pages}]}`.
  - It keeps the plan in the same one-preview slot, so `start_reviewed(token, refresh)` and
    `cancel_preview` work unchanged.
  - The run's `file_name` is the plan's.

## 4. The estimate (every review)
- `planning.estimate(review, refresh) -> {sites, low, high, per_site}`:
  - `sites` = new + failed-or-unfinished + the outdated ones chosen for refresh; reused sites cost
    nothing.
  - `per_site` = the median cost of the last 500 snapshots that have tokens (`site_results`), priced
    with `LLM_PRICE_INPUT`/`LLM_PRICE_OUTPUT`;
  - `low`/`high` = sites × the 25th/75th percentile.
  - With fewer than 20 such snapshots, `per_site` is None and the page says "No estimate yet".
- `preview_list` and `preview_collection` return the estimate for "none" refreshed. The page
  recomputes it locally as the refresh choice changes, using `per_site`, `low` and `high` per site.
- **Page:** "About `$low`–`$high` for `n` websites (estimate; the run shows the actual cost)."

## 5. Export website URLs
- `export_website_urls(token, dest_path=None)` writes the previewed plan as an ingest CSV:
  - header `author_website_url,source_url,source_award`;
  - one row per (site, source) pair; a site with no source gets one row with empty source cells;
  - `scrub()` over every cell, with today's do-not-email list (refuse, writing nothing, if it can't
    be read).
- It writes through `mkstemp` in the target folder, mode 0644, then `os.replace`, as PR 2.3 does.
  - The suggested name is `websites-<file name>.csv`, made safe.
  - It refuses the app's own folder.
  - It records nothing, and doesn't end the preview.
- Reading the written file back with `read_list` gives the same sites and every source.

## 6. Window
- **Award Library** rows get **Collect…**, which opens an inline panel:
  - edition check boxes with **All** / **None**, or for an input award a text box for start pages
    (the saved ones listed as editions);
  - **Try a sample**, **Collect**, **Cancel**.
  - The panel says collecting is free (no Claude cost) and may take a while per edition.
- **Collection card** (where the current run shows):
  - per edition, its label, a state badge, the site count and failed pages; the progress line;
    **Stop**.
  - At the end:
    - a summary, then **Review websites** (opens the review card) and **Export website URLs…**
      (exports via a preview);
    - after a sample, the sample's pairs.
- **Past collections:**
  - `list_collections(award_id)` returns the newest 20, with editions, state, sites, sample and date.
  - The library row shows "Last collection: date, n websites" with **Review again**, which previews
    that collection's complete and partial editions.
- **Review card:** a "From: …" line for collections, the estimate line, and **Export website URLs…**
  for spreadsheets too.
- Everything from a site, a file or a collection goes on the page with `textContent`.

## 7. Tests
- **Engine:** `pairs` vs `rows`; publisher-dropped links aren't in `pairs`.
- **Collector** (with `FakeFetcher` and `tests/sites.py`, no network):
  - two editions both complete;
  - one with a failed page is partial;
  - an empty edition is failed;
  - **Stop** mid-edition: earlier editions complete, the current one stopped, later ones absent;
  - a sample is never counted by `history()`;
  - a run and a collection refuse each other;
  - a browser recipe is refused until the browser is ready;
  - orphan recovery.
- **Input awards:**
  - start pages off the site are refused with the line number and nothing is saved;
  - accepted pages become a local copy listed as "local copy", with stable keys, merged on a second
    call.
- **Plan:**
  - two editions sharing an author give one site with two sources and two award associations;
  - `store_list` writes `award_id`/`edition`;
  - blocked and repeated counts;
  - a failed or stopped collection is refused;
  - `start_reviewed` after `preview_collection` makes a run whose `run_sources` hold every
    association.
- **Estimate:**
  - fewer than 20 snapshots gives None;
  - percentiles on a fixture;
  - reused sites cost nothing;
  - a refresh choice changes the count.
- **Export website URLs:**
  - a round trip through `read_list`;
  - scrubbed cells;
  - one file only;
  - mode 0644;
  - an unreadable do-not-email list writes nothing;
  - no history.
- **UI harness** (fake collector or `FakeFetcher`):
  - the Collect panel;
  - progress and Stop;
  - Review websites opens the review card with "From:" and the estimate;
  - Review again;
  - an input award's start-page error;
  - all text as text.
- Every fix lands with a test that fails without it.
