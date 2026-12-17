# PR 1.2 implementer checkpoint

Session: https://claude.ai/code/session_01HfYrNykSD9yvexMsFc7Lr2 · branch `local/pr-1.2` (worktree /home/user/ai-crawler-1.2)

## Plan
Milestones per the brief: (1) schema/migration/snapshots/reconcile/crawled_at/reset; (2) read_list/store_list;
(3) db.scope, runstate, export(run_id); (4) runner + window; (5) rebuild of pre-v2 runs; (6) remaining tests.

## Decisions / deviations
- `Run` still calls `ingest.ingest(...)` (now with `plan=`, `run_id=`, `on_batch=`) in the worker thread, so the existing
  tests that wrap `ingest.ingest` keep passing unchanged.
- Stages get both `batch_id` and `run_id`; `db.scope` lets `run_id` win.
- Snapshot-driven tests use `.test` domains: `example.com/.org` are in JUNK_EMAIL_DOMAINS and would be dropped by `sort_emails`.

- `rebuild_runs` lives in `src/author_crawler/rebuild.py`; run notes are one sentence listing plain reasons, never addresses.
- `run_rows` falls back to the `authors` provenance only when the authors row is still stamped with the run's batch (spec §6 rule 2); new runs always have `run_sources` rows.
- `Api._mark_listed` falls back to the live `authors` row only for a run with no stored list.
- Preflight failure still writes the run CSV (fallback export now runs whenever the run has a list).
- `reset` also clears `authors.crawled_at` (the markdown it dated is gone).

## Progress
- [x] M1 schema, migration framework, snapshots, reconcile, crawled_at, reset
- [x] M2 read_list / store_list, CLI output unchanged
- [x] M3 db.scope, runstate.py, export(run_id)
- [x] M4 runner (Run.start(plan|path), preflight after ingest and only with work, resume by membership), window (start reads list, list_runs, _mark_listed)
- [x] M5 rebuild of pre-v2 runs + v1 fixture migration tests
- [x] M6 remaining tests (test_schema_v2, test_run_membership, test_migration_v2, test_runstate)

## Existing tests
- Only fakes in tests/unit/test_runner.py were edited (accept `run_id=None`).
- ONE existing test fails and is left unchanged: `tests/unit/test_window_api.py::TestRuns::test_results_mark_listed_addresses_and_put_back_those_left_out_of_the_run`.
  It inserts `authors` row `https://a.example.com` itself after a run with a faked `run_pipeline`; the run now stores its list
  (real `store_list`) before the pipeline, so the row already exists (UNIQUE). Suggested edit: `INSERT OR REPLACE` / UPDATE.

## Test results
Full suite: 750 passed, 1 failed (the test above).
Acceptance test (tests/unit/test_run_membership.py) verified to FAIL against PR 1.1 code (git archive of cdff2e1 in the scratchpad + this test file): A shows only Alpha.
