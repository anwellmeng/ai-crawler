# PR 1.4 implementer checkpoint

- Session: https://claude.ai/code/session_01HfYrNykSD9yvexMsFc7Lr2; worktree /home/user/ai-crawler-1.2, branch `local/pr-1.2` (on top of 03da9e3). No pushes.

## Progress (all milestones done; suite 827 passed)
1. settings (`db.get_setting/set_setting`, `Api.get_settings/save_settings`), `ingest.stored_urls` shared with `_store` — DONE
2. `planning.classify` / `Review` / `reuse_days()` + tests/unit/test_planning.py — DONE
3. §3b + narrower scope — DONE (tests/unit/test_rescan_after_stop.py)
4. `runstate.apply_review`, one worker step in `Run._execute` (`store()` = ingest + apply_review), `Api.preview_list/cancel_preview/start_reviewed`, `Api.start` = preview + "none" — DONE (tests/unit/test_review_runs.py)
5. page: review card, Settings "Reuse results" card — DONE
6. UI tests (5 added), settings tests (tests/unit/test_settings.py) — DONE

## Decisions and deviations
- `_status_of` "deferred" rule: spec says an unpinned crawled+analysed+author_emails-not-NULL site is pending. That broke the existing test `test_adoption_pins_the_other_runs_result_and_crawls_nothing` (an unpinned row analysed by another run must stay `failed`/retryable). Narrowed to rows matching `crawl.RESCAN_CANDIDATE` (query column `deferred` in `_site_rows`). Existing test unchanged.
- `bind_results(final=False)` also leaves unpinned a site whose rescanned page waits for its second analysis (`crawled`, `pending`, `rescanned = 1`); otherwise a stop between rescan and re-analysis loses that page the same way. Not in the spec.
- `db.WORK_SITES` holds the scope subquery; `scope()` and `has_work` share it.
- `apply_review(run_id, kinds{page_key: kind}, refresh_urls)` normalises refresh urls with `ingest._key`.
- Page: after a successful start the review is dropped and the same file is previewed again when the run ends (kept so the old UI test that restarts after a failed run still works).
- `preview_list` also returns `total`; unusable text cut to 200 chars. The reuse form has `novalidate` so the app's own message shows.
- Settings changes re-preview the open list.

## Mutation checks
- 180/181 boundary: `<` and `<= +1` both fail the two boundary tests.
- "none" test: apply_review not pinning outdated sites → 6 review tests fail incl. it.
- Scope test: old scope → "reused site whose row is pending…" and the "none" test fail.
- §3b: PR 1.3 runstate/runner/scope swapped back → all 5 tests in test_rescan_after_stop.py fail (the 3 named ones included).

## Changed files
src/author_crawler/{db,ingest,planning(new),runner,runstate,window_api}.py, ui/{app.js,index.html,style.css}; tests: new test_planning, test_settings, test_rescan_after_stop, test_review_runs; tests/ui/test_window_ui.py (5 tests added).

## Review fixes
- Choose websites with nothing ticked keeps Start off (`#start-why` text; checkbox change calls `renderStart`).
- Blocked wording now "websites left out".
- `start_reviewed` validates urls against the outdated set stored at preview time, then intersects with the current set (a site refreshed meanwhile is reused).
