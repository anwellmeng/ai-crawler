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
| 3.4 Corrections as labels | in PR #19 (its own commit), waiting for the owner | `specs/pr-3.4.md`. Accepted deviations: a listing's labels are `{page: {link: bool}}` and a rejection drops that exact address (via `exclude_urls`); `check` adds the unchanged rows itself; a check with no rule keeps the previous token, its reason in `snapshot.check`; the blocking-conflict rules are tested on `judge_sample`/`judge_many` directly (the check and its sample share one cache, so a page can't change between them). Review fixes: Approve hidden while a correction is unchecked; the taken link always offered (a prolific author counted as chrome, or past the 20-link cap, refused every check); malformed addresses refused; wrong-shaped session labels ignored; `judge_many`. |
| 3.5 Combined awards, new editions, retry | in PR #19 (its own commit), waiting for the owner | `specs/pr-3.5.md`. Accepted deviations: `select_editions`' history argument is `history_of`; "new" with nothing left returns `[]` and the API refuses with `all_collected_message`; `preview_collection`'s `source` is now `{awards: [...]}` (one 3.2 test updated); Stop marks the current and later awards `stopped`; `review_ids` orders by id; Review selected with no edition ticked uses every reviewable edition of that award. Review: a test that an unexpected error in one edition doesn't stop the job (the existing one only made a page fail to load, which the engine handles). |
| 3.6 Share an award by file | in PR #19 (its own commit), waiting for the owner | `specs/pr-3.6.md`. Accepted deviations: the export also refuses the local award folder and the database's folder (the other exports refuse only the runs folder); a local file with the award's id that can't be loaded counts as "differs from yours"; a built-in shared to a Mac with another version of it becomes a local copy marked as based on the receiving Mac's built-in. Review fixes: a file whose JSON is a string was read by `load_award` as the path of another file (now "Not an award file"); a wrong token, or a choice that doesn't fit, threw the import preview away (now kept). The implementer also made a 3.4 UI test wait for the new result instead of a title that already said "Done", and `pollDiscovery` polls again when a job starts while its last loop is ending. |

## Changed files (PR 1.1)
- New: `src/author_crawler/diagnostics.py`, `tests/unit/test_diagnostics.py`, `tests/ui/` (harness and four
  page scenarios), `docs/app-next/plan.md`, `docs/app-next/progress.md`, `docs/app-next/checkpoints/`.
- Changed: `window_api.py` (`explain`, `_problem`, `problem`/`setup_problem` instead of `error`),
  `ui/app.js` (`watch()`, `renderProblem`, lost-contact banner), `ui/index.html`, `ui/style.css`,
  `tests/unit/test_window_api.py`, `CLAUDE.md`, `README.md`.

## Test results
- 2026-12-24, owner's second 3.3 try: choosing "19th Annual" (an overview page that only links to the winners) was a dead end, because the list question was asked once. Now it is asked again with that page's own links first, at most 3 times; Claude at most once. The 3.4 message for two contradicting rows promised "the pages below" with none listed; it now says no single page stands out. 1220 passed, each part removed fails a test. 3.4 and 3.6 checked by the orchestrator through the real page and Api in throwaway folders (3.4 on the live Mom's Choice store and Indie Excellence); not checked: the native open/save dialogs. Found: the built-in `indie_excellence` recipe gives no websites (`scrape --sample 5`): the site was rebuilt. Not fixed here.
- 2026-12-24, owner's 3.3 check: adding Indie Excellence from its home page ended in "No way to read this site could be worked out". Its winners pages list many authors, but every entry has its own category class, so discovery saw about 21 lists of one link; not seeing a list, it took the menu's pages for book pages and asked for one author link on each. Fixed: such entries are one list, a menu that mixes lists and other pages leads to "which link leads to the list?", and the messages say "you" when the owner answered, not Claude. Live rerun (no Claude, nothing saved) from the home page and the 19th winners page: 19th to 17th winners, 38 author websites in the sample. Each part of the fix removed fails a test. Tests only: export-history dates assumed UTC and failed in US time zones; the "while a run goes" test's second run reused a finished website and could end early. 1215 passed. The owner's design notes (own tab for the library, clearer progress, marking unanswered questions) wait until after the merge.
- 2026-12-20, owner's 3.2 check: **Review websites** after a collect "did nothing". It worked, but the review card fills at the top of the Run tab, about 800 px above the button at the window's size (1000x700); the tests only checked that it was shown. Same for Review again, Review selected and the collection card's Export website URLs, and since 3.1 the run's progress card sat below the Award Library, so Start/Resume/Retry/Refresh scrolled to the top and showed no progress. Fixed: the progress card is back under New run, and a review opened from below scrolls to its card and moves focus there; the stale "comes in the next update" line is gone. The UI tests now check the card is inside a 1000x700 window; each fails without the fix (the orchestrator's mutations too). 1204 passed.
- 2026-12-19: `test_rejected_key_ends_the_run_and_can_be_fixed` (PR 1.1, on `main`) failed about once in four full runs. Cause: a run's error shows while its thread is still finishing, so the page polls once more (correctly: Start must wait for the thread), and the test's "no more polling" check could catch that last call. Reproduced every time by keeping the thread alive 1.2 s after the error; the test now waits for Start to come back (only after the last poll) before checking. Passes with that delay, and still fails if polling never stops. Test only; the app was right.
- PR 3.6 (on top of 3.5): 1203 passed. The implementer's mutations (confirm without the second library check, Replace dropping an input award's start pages, the export guard removed, Keep both reusing a taken id, and the three review fixes reverted) each fail a test. The orchestrator's own: the size check removed, the blocked-site refusal removed, a JSON string let through to `load_award`, and a wrong token using the preview up each fail a test. Not checked: the real macOS open and save dialogs, a transfer between two Macs.
- PR 3.5 (on top of 3.4): 1167 passed. "New" skipping partial or sample-only editions, `review_ids` using only the newest collection, a duplicate site keeping one source, and samples shown as attempts each fail without their fixes. The orchestrator's own: Collect selected during a run, and stopped collections reviewed, each fail a test; an unexpected error ending the whole job didn't, so a test was added. Not checked: a live award site, the page's per-award progress mid-run (covered by the collector's snapshot test).
- 2026-12-18: three pre-run-review tests (`test_review_runs.py`, from PR 1.4, already on `main`) failed from the day after their fixed date: they dated results from 2026-12-17 while the preview ages them from the real clock. The tests now date from the real local day (passes as if on 2026-12-17, 2026-12-18 and 2027-03-01); the app was right.
- PR 3.4 (on top of 3.3): 1126 passed. Unchanged rows ignored, a non-candidate link accepted, "None" ignored, a positive left in chrome, a rule that fits only the corrected pages, the taken link not offered, malformed addresses, wrong-shaped labels, a picked-back link counted as a correction and Approve shown with unchecked corrections each fail without their fixes. The orchestrator's own mutations (Stop not restoring labels, no new token, a "None" page with a row, a rejected or kept link in a listing) each fail a test; the rejected-link one didn't at first, hence `judge_many`. No correction test makes a Claude request. Not checked: a real browser, live award sites.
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
- 3.6: **Share…** on BookFest → save outside the app's folders → open the file in a text editor: no email address, no folder path, no run or cost. Start a second app home (`AUTHOR_CRAWLER_HOME=/tmp/ac-share python3 -m author_crawler.app`) → **Import award file…** → "already in the app as it is". Edit a copy (change the name) and import it → differs from the built-in → **Add to library** → listed as a local copy. Import it again after another edit → **Replace mine** / **Keep both** ("(imported)"). A run CSV renamed to `.award.json` is refused with its file name only.
- 3.5: tick two awards (e.g. Page Turner and BookFest) → **Collect selected…** → New editions only on one, Choose editions (one) on the other → progress per award → **Review** → the review card says "From: …" with both awards. Ticking an edition collected before shows "will be collected again".
- 3.4: Add a new award (no Claude) on a site with a book page per author → **Correct** one row to another link and one to **None of these** → **Approve and save** is hidden until **Check my corrections** → the revised sample marks the changes → Approve → Collect. Then contradict one row on purpose: the card names the page that doesn't fit (with two, it says no single page stands out), and **Correct again** keeps your answers.

## Next steps
1. PRs 1.2 to 2.2 were merged as #17 and 2.3 as #18; the owner tests them together on the Mac. PR #19
   holds 3.1 to 3.6, one commit each, from `claude/clever-wozniak-1s2tvz`.
2. Owner asleep (2026-12-17): keep building Phase 3 on the backup branch (`local/pr-1.2` in the
   worktree), 3.4, 3.5 and 3.6 done: Phase 3's code is complete. 3.0, the live recipe check, needs the owner's machine.
3. Owner checks above, when the owner is at the Mac.
