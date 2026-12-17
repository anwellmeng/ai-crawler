# PR 3.2 implementer checkpoint (collect from an award, one review for every list)

Branch local/pr-1.2, from ddb26ae. Spec: docs/app-next/specs/pr-3.2.md. Done; suite 1020 passed (962 before).

## Decisions / deviations
- `collections.job TEXT` added (CREATE TABLE and `_ensure_column` after `_migrate`, no version bump): the spec's
  columns have no way to say which edition rows came from one click of Collect, and "past collections"/"Review again"
  need that. Rows without a job (inserted by hand) group alone.
- Editions are collected in the order the page sends (library order); a Stop that lands between editions starts nothing.
- `planning.estimate` also returns `low_each`/`high_each` (one site's 25th/75th percentile): the page needs them to
  recompute when the refresh choice changes.
- `plan_from_collections` also refuses sample collections and a mix of awards; `blocked` counts distinct sites,
  `repeated` counts pairs that repeat a site.
- `list_awards` adds `input` and `last_collection` ({date, sites, ids}: the newest non-sample collection with a
  complete/partial edition). Past collections are grouped by `job`; failed-page counts are read from `error` ("N pages could not be read").
- Collect runs `engine.scrape`, so tests patch `engine.make_fetcher`. A `fetcher: "browser"` recipe is refused until
  the setup says the browser is ready; other recipes need no browser, no key, no preflight.
- `export_website_urls`: a site/pair with no source page gets one row with empty source cells; refuses `OUTPUTS_DIR/runs`.
- Estimate on the page uses the plain-JS sum (n * low_each ...); "No estimate yet" below 20 snapshots.

## Changed files
New: collect.py, tests/unit/test_collect.py, test_collect_review.py, tests/ui/test_collect_ui.py.
Edited: scrapers/engine.py (RunResult.pairs), db.py (job column, stop_orphaned_collections), ingest.py (PlannedSite.awards,
plan_from_collections, run_sources award_id/edition), planning.py (estimate), window_api.py (collector, preview_collection,
collect/stop_collection/get_collection/add_start_pages/list_collections/export_website_urls, busy checks), ui/{index.html,app.js,style.css};
tests/ui/test_awards_ui.py (an input award now has a Collect… button).

## Mutation checks (each fails the named tests)
zero yield complete; Stop not marking stopped; history counting a sample; store_list dropping award_id/edition;
export_website_urls without scrub; pairs collapsed to first-wins.
