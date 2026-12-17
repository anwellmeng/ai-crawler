# App phases 1–3: progress checkpoint

Durable notes for whoever continues this work (a later session or a restarted one). Updated at each
milestone. The approved plan is in `plan.md` beside this file; the product handoff is
`docs/HANDOFF-app-next.md`. Delete this folder when phase 3 is merged.

**Last updated:** 2026-12-17 · session `session_01HfYrNykSD9yvexMsFc7Lr2` · branch `claude/clever-wozniak-1s2tvz`

## Working rules (owner's choices)
- Opus session: plans, orchestrates, integrates, writes tests, reviews, verifies, does docs and git.
- Implementer: a subagent on Sonnet 5.5 at **medium effort** writes all code and fixes. It gets these
  rules in its prompt and keeps its own checkpoint in `checkpoints/`.
- One PR at a time from `claude/clever-wozniak-1s2tvz`; after the owner merges, restart the branch
  from `main`. No PR is merged by us.
- No extra charges without the owner's approval (no paid API trials, no live runs).
- External research, if any: write a standalone prompt for the owner to run in Gemini; keep working
  on independent parts meanwhile.
- Public repo: no keys, real addresses or personal details. Never touch `data/pipeline.db`.

## Environment facts (this container)
- `pip install -e ".[dev]" keyring==25.7.0` works; the `app` extra's `pywebview` does not build here
  (`proxy_tools` wheel fails). The tests don't need pywebview.
- Python Playwright 1.55 can't find its own Chromium here; launch with
  `executable_path="/opt/pw-browsers/chromium"` (Chromium 158). The UI harness falls back to that path.
- Baseline before phase 1: `python3 -m pytest tests/ -q` → 702 passed.
- GitHub: push access to `anwellmeng/ai-crawler` confirmed.

## Decisions taken in planning
See `plan.md` §1 and §7. Decided 2026-12-17: legacy `exported` rows count as previously exported, and old runs need no special care (the owner's old results were already handed on). Open for the owner: when to run the live trials (recipe check, small
paid run from the window, second-Mac trial); confirm "unknown-age results count as outdated".

## Status
| PR | State | Notes |
|---|---|---|
| 1.1 Window recovery | merged as #16 | |
| 1.2 Schema v2, run membership | merged with #17 | Spec: `specs/pr-1.2.md`. Built in the worktree `/home/user/ai-crawler-1.2` (local branch `local/pr-1.2`), pushed for safety to `claude/app-pr-1.2-wip` with the owner's OK. Carried onto the main branch as one commit (`b22a1b6`). |
| 1.3 Resume / Retry / Refresh | merged with #17 | `specs/pr-1.3.md`. Built on top of 1.2 in the same worktree; commits after `eda8c92` on `claude/app-pr-1.2-wip` are PR 1.3's. |
| 1.4 Pre-run review, reuse age | merged with #17 | `specs/pr-1.4.md` (with §3b: the rescan after a stop, a PR 1.2/1.3 gap). Built on top of 1.3 in the same worktree; commits after `df95235` on `claude/app-pr-1.2-wip` are PR 1.4's. |
| 2.1 Eligibility core, export history | merged with #17 | `specs/pr-2.1.md`, on the backup branch after `cbad37f`. |
| 2.2 Results: Websites and Mailing List | merged with #17 | `specs/pr-2.2.md`, on the backup branch after `a149996`. Accepted deviations: a Note column (a failed refresh shows there); a run with no stored list shows its saved rows and no Mailing List; ticking doesn't re-filter, so a row doesn't vanish under the pointer. |
| 2.3 Recipient actions and exports | merged as #18 | `specs/pr-2.3.md`. Owner decision (2026-12-17): old `exported` records count as previously exported (option A); old runs need no special care. |
| 3.1 Award Library foundation | in PR #19 (its own commit), waiting for the owner | `specs/pr-3.1.md`. Accepted deviations: `ordinal`/`var_values` moved to `recipe.py` (the engine imports crawl4ai); extra strictness (recipe site on the award site, 500 editions, 2 MB); a recipe with no manifest entry is listed under its id. |
| 3.2 Collect and the shared review | in PR #19 (its own commit), waiting for the owner | `specs/pr-3.2.md`. Accepted deviations: `collections.job` groups one Collect's editions; `estimate` also returns one site's range; `plan_from_collections` also refuses samples and mixed awards; failed-page counts of past collections come from the stored error text. |
| 3.3 Guided discovery | in PR #19 (its own commit), waiting for the owner | `specs/pr-3.3.md`. Accepted deviations: the structure question offers the start page's internal links (what discovery hands an asker), not the candidate groups; the discovery and collection snapshots report a job failure as `problem`, not `error` (a 3.2 latent bug: the page read it as a lost bridge); only a ready result gets a token; `award_meta` is written at Approve in the API thread (the award doesn't exist before). Prices filled in at review: 2 / 10 US dollars per million tokens. |
| 3.4 Corrections as labels | spec drafted (`specs/pr-3.4.md`) | |
| 3.5 Combined awards, new editions, retry | spec drafted (`specs/pr-3.5.md`) | |
| 3.6 Share an award by file | spec drafted (`specs/pr-3.6.md`) | |

## Changed files (PR 1.1)
- New: `src/author_crawler/diagnostics.py`, `tests/unit/test_diagnostics.py`, `tests/ui/` (harness and four
  page scenarios), `docs/app-next/plan.md`, `docs/app-next/progress.md`, `docs/app-next/checkpoints/`.
- Changed: `window_api.py` (`explain`, `_problem`, `problem`/`setup_problem` instead of `error`),
  `ui/app.js` (`watch()`, `renderProblem`, lost-contact banner), `ui/index.html`, `ui/style.css`,
  `tests/unit/test_window_api.py`, `CLAUDE.md`, `README.md`.

## Test results
- PR 3.3 (on top of 3.2): 1068 passed. Claude's proposal used without confirmation, Claude asked without permission, a stale question id, Approve without `recipe_ready`, a `library` or clashing id, and innerHTML for a link text each fail without their fixes; the orchestrator added a test for "Claude isn't asked again once it can't be" (it passed under the mutation before) and re-checked an answer naming a page not asked. Not checked: a real browser, a real Claude call.
- PR 3.2 (on top of 3.1): 1020 passed. Zero yield, Stop, samples in history, `store_list` associations, unscrubbed URL export and first-wins pairs each fail without their fixes; a run starting during a collection fails without its guard (re-checked by the orchestrator). Not checked: a live award site, a real browser fetcher's Stop.
- PR 3.1 (on `main` after #18): 962 passed. Off-site editions, version 2, history ignoring sample/partial, the frozen path, textContent, year-major order and unlisted recipes each fail without their fixes (year order re-checked by the orchestrator). Not checked: a real PyInstaller build.
- PR 2.3 (on `main` after #17): 899 passed. One file only, preview equals written, changed-since-preview writes nothing, history only from the mailing-list export, the export file mode, exact-address blocks and the free-mail refusal before asking each fail without their fixes (free-mail re-checked by the orchestrator).
- PR 2.2 (local, on top of 2.1): 886 passed. View website highlights both sites, Back restores filters and scroll, and Save sends only the ticked addresses: each fails without its fix (Save re-checked by the orchestrator).
- PR 2.1 (local, on top of 1.4): 876 passed. The reported bug, "runs record nothing", the protections and preview-equals-saved fail without their fixes ("runs record nothing" re-checked by the orchestrator).
- PR 1.4 (local, on top of 1.3): 828 passed. The 180/181 boundary, "none never crawls outdated", the narrower scope and the three §3b tests fail without their fixes (scope and §3b re-checked by the orchestrator).
- PR 1.3 (local, on top of 1.2): 786 passed. Retry-visits-failures, skipped-is-recrawled and failed-refresh-keeps-pin tests fail without their fixes.
- PR 1.2 (local): 755 passed, 238 subtests. The acceptance test (overlapping lists) fails on the PR 1.1 code; so do the exported-before, rescan-work, bind-before-fallback and history-note tests without their fixes.
- Baseline 702 passed (2026-12-17).
- PR 1.1: 719 passed, 238 subtests (full suite, about 31 s; `tests/ui` about 18 s).
- Checked that the new UI tests fail on the old page and API: 3 of 4 fail (download retry, rejected key,
  lost contact); the HTML-as-text test passes on both, as a guard.

## Blockers
- None. Owner-only checks later: real pywebview window on a Mac, any paid run.

## Owner checks waiting (owner back at the Mac, 2026-12-17)
- Install the app extra first (`python3 -m pip install -e ".[app]" -c packaging/constraints.txt`): the window failed with `No module named 'webview'` without it.
- #17: `data/backups/` holds a `pipeline-<time>-before-v2.db`; `PRAGMA user_version` is 2; `status` works (369 authors, seen).
- #16: wrong key → run ends with Open Settings → save the right key → start again.
- #16: first start offline (`AUTHOR_CRAWLER_HOME=/tmp/ac-test`) → Retry download → back online → retry works.

## Next steps
1. PRs 1.2 to 2.2 were merged as #17 and 2.3 as #18; the owner tests them together on the Mac. PR #19
   holds 3.1, 3.2 and 3.3, one commit each, from `claude/clever-wozniak-1s2tvz`.
2. Owner asleep (2026-12-17): keep building Phase 3 on the backup branch (`local/pr-1.2` in the
   worktree), next 3.4 from its spec. 3.0, the live recipe check, needs the owner's machine.
3. Owner checks above, when the owner is at the Mac.
