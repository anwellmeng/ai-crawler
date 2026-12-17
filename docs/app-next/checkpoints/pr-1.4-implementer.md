# PR 1.4 implementer checkpoint

- Session: https://claude.ai/code/session_01HfYrNykSD9yvexMsFc7Lr2; worktree /home/user/ai-crawler-1.2, branch `local/pr-1.2` (on top of 03da9e3). No pushes.

## Plan / milestones
1. settings + `ingest.stored_urls` — DONE (802 passed)
2. `planning.classify` + tests — DONE
3. §3b (`bind_results(final=)`, `_status_of`), narrower `db.scope(run_id=)` / `has_work`
4. `apply_review`, one worker step, `preview_list`/`cancel_preview`/`start_reviewed`, `start` = preview + none
5. page
6. remaining §5 tests, mutation checks

## Decisions and deviations
(see below, updated as work goes)
