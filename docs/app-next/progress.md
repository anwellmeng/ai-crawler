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
| 1.1 Window recovery | PR #16 open, waiting for the owner | Implementer restarted at medium effort (the first launch had no effort set and was stopped; the second one reviewed and kept the Python files the first had begun). |
| 1.2 Schema v2, run membership | reviewed; waiting for #16 to merge | Spec: `specs/pr-1.2.md`. Built in the worktree `/home/user/ai-crawler-1.2` (local branch `local/pr-1.2`), pushed for safety to `claude/app-pr-1.2-wip` with the owner's OK (no PR). Carried onto the main branch after #16 merges. |
| 1.3 Resume / Retry / Refresh | reviewed; waits for 1.2 to merge | `specs/pr-1.3.md`. Built on top of 1.2 in the same worktree; commits after `eda8c92` on `claude/app-pr-1.2-wip` are PR 1.3's. |
| 1.4 Pre-run review, reuse age | reviewed; waits for 1.3 to merge | `specs/pr-1.4.md` (with §3b: the rescan after a stop, a PR 1.2/1.3 gap). Built on top of 1.3 in the same worktree; commits after `df95235` on `claude/app-pr-1.2-wip` are PR 1.4's. |
| 2.1 Eligibility core, export history | reviewed; waits for 1.4 to merge | `specs/pr-2.1.md`, on the backup branch after `cbad37f`. |
| 2.2–2.3 Review and export UI | specs drafted | `specs/pr-2.1.md`, `pr-2.2.md`, `pr-2.3.md`. Owner decision (2026-12-17): old `exported` records count as previously exported (option A); old runs need no special care. |
| Phase 3 | not started | |

## Changed files (PR 1.1)
- New: `src/author_crawler/diagnostics.py`, `tests/unit/test_diagnostics.py`, `tests/ui/` (harness and four
  page scenarios), `docs/app-next/plan.md`, `docs/app-next/progress.md`, `docs/app-next/checkpoints/`.
- Changed: `window_api.py` (`explain`, `_problem`, `problem`/`setup_problem` instead of `error`),
  `ui/app.js` (`watch()`, `renderProblem`, lost-contact banner), `ui/index.html`, `ui/style.css`,
  `tests/unit/test_window_api.py`, `CLAUDE.md`, `README.md`.

## Test results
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

## Owner checks waiting (owner away from the Mac, 2026-12-17)
Do these together when back at the Mac; none blocks merging #16 on review alone.
- #16: wrong key → run ends with Open Settings → save the right key → start again.
- #16: first start offline → Retry download → back online → retry works.

## Next steps
1. PRs 1.2, 1.3 and 1.4 are built, reviewed and documented (worktree; backup branch `claude/app-pr-1.2-wip`; 1.2 ends at `eda8c92`, 1.3 at `df95235`). 2.1 is built and reviewed too. Next to build: 2.2 from `specs/pr-2.2.md`, on top. PR 1.2 is open as #17 (1.1 merged as #16).
2. After the owner merges #16: restart `claude/clever-wozniak-1s2tvz` from `main`, carry the PR 1.2
   commits over (squashed), push, open the PR.
3. Owner checks above, when the owner is at the Mac.
