# PR 2.1 implementer checkpoint

- Session: https://claude.ai/code/session_01HfYrNykSD9yvexMsFc7Lr2; worktree /home/user/ai-crawler-1.2, branch `local/pr-1.2` (on top of 2f1c3ca). No pushes.

## Progress (all five milestones done, each committed locally)
1. Schema v3 (`db.py`: `_V3_TABLES`, `_migrate` in steps, backup only below v2), `mail.cached_problems/store_problems/checked_at`, conftest DNS fake, tests/unit/test_schema_v3.py.
2. `history.py` (+ tests/unit/test_history.py); `Run._execute` no longer records; `export(run_id=…)` never records, fills the domain cache and reads "exported before" from history; `recover_exports()` called in `Api._startup` beside `stop_orphaned_runs()` (that is where it lives; app.py only calls `_startup`).
3. `eligibility.py` (`evaluate`, `load`, `chosen`, `mailing_rows`, `report_rows`), tests/unit/test_eligibility.py, tests/unit/runfix.py (builds a pinned run).
4. Window API: `results` (evaluation for a run with a list, CSV fallback otherwise), `review`, `exclude`/`include`, `save_results(run_id, dest_path, selection)`.
5. tests/unit/test_review_api.py, one UI test.

## Decisions and deviations
- `evaluate` reads the run's pinned rows itself (`run_rows`, `run_sources`, `email_sources`); the list, problems, history and exclusions are passed in. `load(..., entries=)` lets save_results read the list once and share it.
- `save_results` evaluates twice: a preview (cached domains) to find the selected addresses and their domains, then `load(recheck_domains=…)`; the files come from the second. `dropped` counts each wanted name that the final evaluation keeps out and whose states include `listed` (first) or `dead`; unverified or unknown names count nowhere.
- Write order: both temp files, `begin_export`, unlink old mail list, replace report, replace mail list, `finish_export`; any failure → `drop_export`. The event's `path` is the mailing list (what recovery checks).
- `review` with an unreadable do-not-email list returns `websites: []` too (spec says only "no recipients"): statuses without the list could show a listed site as ok.
- `results` for a list-run adds `recipient_counts`; listed addresses are put back into the email columns for display (marked in `do_not_email`), as before. Non-email cells are `scrub`bed.
- `counts.blocked.repeat` is always 0: a repeat address is always eligible on its first site. Kept for shape.
- `counts.recipients.publisher_possible` counts all eligible recipients (not only selected).
- A run without a list: `save_results` keeps the old file copy and records nothing; a selection is refused there.
- `Evaluation.recipients[i]` also carries `website`, `award`, `award_page` (first site), used for the mailing rows.
- Existing tests touched (all because the spec changes the behaviour they pinned):
  - user_version 2 → 3: test_migration_v2.py, test_schema_v2.py (asserts only).
  - runs no longer record: test_runner.py (2 asserts → `[]`), test_run_membership.py (B's save is simulated with `record_exported`).
  - conftest `_no_dns` fakes `mail.check_domains` too, except in test_mail.py (that file tests it with a fake resolver).
  - TestRuns fake pipeline (tests/unit/test_window_api.py) deletes the run's `run_sites` so that run is "from before lists were kept"; its CSV-reading assertions are unchanged.
  - UI harness: `note` is also written as the sites' crawl note (the page now shows the evaluation's note).

## Mutation checks (each reverted)
- Reported bug: `results` ignoring the list → bug test, preview-equals-saved and the UI test fail.
- History: run export recording again → test_review_api history test and 3 test_runner tests fail.
- Protections: list not applied → 3 fail; dead domains not applied → 2 fail; selection not cut to eligible → 4 fail.
- Preview equals saved: save using the CSV path → fails.

## Changed files
src/author_crawler/{db,mail,export,runner,window_api}.py; new eligibility.py, history.py. Tests: conftest.py, tests/ui/{harness,test_window_ui}.py, unit/{test_migration_v2,test_schema_v2,test_runner,test_run_membership,test_window_api}.py; new unit/{runfix,test_schema_v3,test_history,test_eligibility,test_review_api}.py.

## Tests
Full suite: 872 passed.

## Not checked / next
- No real DB, DNS, API or crawl. The page (ui/) is unchanged except for one test; PR 2.2 builds the views.
- `results`/`review` for a very large run do DNS lookups for never-checked domains on first view.

## Review fixes (suite 876 passed)
1. `_write_and_record` tracks `replaced`; a failing `finish_export` after both files are in place keeps the event pending, logs, and `save_results` replies `history_pending: true`.
2. `recover_exports` finishes a pending event only if the file's mtime >= the event's `created_at` minus 2 s; else drops it.
3. `store_problems` stores "could not be checked" too; `cached_problems` (no recheck) looks it up again only after `mail.RETRY_UNANSWERED_MINUTES` (15); `checked_at` ignores unanswered rows. The old "never cached" test was rewritten for this.
