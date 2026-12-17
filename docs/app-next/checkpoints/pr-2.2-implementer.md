# PR 2.2 implementer checkpoint

- Session: https://claude.ai/code/session_01HfYrNykSD9yvexMsFc7Lr2; worktree /home/user/ai-crawler-1.2, branch `local/pr-1.2` (on 90617bf). No pushes.

## Progress
All four milestones done in one commit (page only; no Python changes).
- index.html: Results has run picker, Rename, Save…; view switch (aria-pressed) Websites / Mailing List + Back; per-view toolbars.
- app.js: rows built once per load (`buildViews`), filtering by `hidden`, sorting by moving rows; selection kept per run in `picks`; jumps push a snapshot (view, both filter sets, sort, marks, scroll of both wraps) on `backStack`; matches hidden by filters are forced visible only for themselves; Save sends the ticked addresses and reloads review.
- tests/ui/test_results_views.py (10 tests), harness `pinned_run`, `open_results`, `save_to`.

## Decisions / deviations
- A **Note** column is added to Websites (existing test pins the note on screen); the failed-refresh warning stays in it, so Checked is a date only (existing test).
- Runs with no stored list (review refuses): the page falls back to `results` rows, no Mailing List rows, Save writes the old copy (no selection).
- Filters and selection stay put while ticking (a row does not vanish under the "Selected" filter until the filter is re-applied).
- "Mail domain problem" badge text: "Mail domain problem: <reason>".

## Existing test touched
tests/ui/test_window_ui.py: `nth(7)` → `nth(6)` (Checked column index, same behaviour).

## Tests
Full suite: 886 passed.
