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

## Progress
- [x] M1 schema, migration framework, snapshots, reconcile, crawled_at, reset (tests/unit/test_schema_v2.py)

## Test results
M1: 719 existing + new passed.
