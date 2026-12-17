# PR 1.3 implementer checkpoint

- Session: https://claude.ai/code/session_01HfYrNykSD9yvexMsFc7Lr2; worktree /home/user/ai-crawler-1.2, branch `local/pr-1.2` (on top of eda8c92). No pushes.

## Plan / milestones
1. runstate: site_status, counts, prepare, refresh-failure rule in bind_results, run_rows note — DONE
2. runner: Run.continue_run (resume = wrapper) — DONE
3. window API: list_runs fields, retry, refresh, results fields — DONE (tests/unit/test_window_passes.py)
4. page (index.html / app.js / style.css) — DONE
5. remaining spec §6 tests (window + UI harness) — DONE (3 UI tests; harness `sites` option)

## Decisions and deviations
- An unpinned site whose live `authors` row is analysed (another run did it) is `failed` by the spec's table; `retry` is therefore offered and `prepare` adopts it (bind first) and queues nothing.
- `resume` refusal for "nothing pending": a *stopped* run is never refused (existing test: stop in rescan with all sites done still needs resume to record exported addresses). Failed runs with nothing pending, nothing for the rescan and a CSV are refused. `refreshing` sites count as work for Resume.
- A failed refresh's note is appended to `crawl_error` in `run_rows`, so export shows "check by hand" instead of "nothing found" for it (conservative).
- `refresh_error` text goes through `diagnostics.redact` and is cut to 200 chars.

## Progress / tests
- M1+M2: tests/unit/test_run_passes.py (21 tests). Suite 776 passed.
- M3: Suite 783 passed. `can_resume` for stopped runs is always true (see runner deviation).
- M4+M5: page + UI tests. Suite 786 passed. Next: mutation checks of the 3 named tests, final report.
- Mutation checks done (each named test fails without its fix): retry no longer queues the crawl; skipped treated as analysis-only; refresh-failure rule removed from bind_results. Files restored.
- Final: 786 passed. Nothing blocked.

## Changed files
src/author_crawler/{runstate,runner,window_api}.py, ui/{app.js,index.html,style.css}; tests: new tests/unit/test_run_passes.py, test_window_passes.py; tests/ui/harness.py (new `sites` option), test_window_ui.py (3 tests added).
