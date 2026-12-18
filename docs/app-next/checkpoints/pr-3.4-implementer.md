# PR 3.4 implementer checkpoint (corrections as labels)

Branch local/pr-1.2, from e92d163. Spec: docs/app-next/specs/pr-3.4.md.

## Done (all committed as wip; suite was 1115 passed before the mutation round)
- discover.py: `page_candidates` (factored from `_classify`), `Discovery.pages` via `sample_pages`, `derive_many(keep, reject)`,
  `relabel` (one and many), `judge_sample`, `Relabel`.
- discovering.py: session labels (`_labels`, answers to the extract question), `Discoverer.check` + `_execute_check`, `_validated`,
  `compute_changes`, summary extras (`rule`, `confidence`, `changes`, `conflicts`, `unchecked`, `warnings`, `reason`, `labels_used`, `pages`, `per_page`),
  a token for every result with a recipe, snapshot `check` for a stopped check.
- window_api.correct_discovery; UI: Correct per row, untaken pages, Not an author website (many), Check my corrections, check box, Correct again.
- Tests: tests/unit/test_relabel.py, test_discovery_correct.py, tests/ui/test_correct_ui.py.

## Decisions / deviations
- For a `many` recipe `labels` is `{page: {link_url: bool}}`; a rejected link goes to chrome, so `exclude_urls` of a candidate link URL (taken from the page) can drop it.
- `Discoverer.check` adds every shown row left unchanged (the page's `current`, or every link of a listing) as a label itself, so the rule is checked
  against them even if the caller sends only corrections.
- A failed check (no recipe) keeps the previous pending result and token; its reason/conflicts are in `snapshot["check"]`. A check that has a recipe but
  isn't ready (blocking conflict / no rows) gets a new token and `recipe_ready` false.
- Stop during a check: state back to `finished`, notice "Stopped. Your earlier result is kept.", labels restored.
- `judge_sample` can't be reached by a changed page through `relabel` (same cache), so it is tested directly.
- UI: "Correct again" hides the check marks; the answers (in-page `corrections`) stay.

## Next
Mutation checks, final commit, report.

## Review round 1 (F1 to F5)
- F1 Approve hidden while corrections are unchecked (page); picking the original choice drops the correction (`pickAnswer`).
- F2 `sample_pages` always offers the page's current link (first, from the page's own Link; list stays capped).
- F3 malformed URLs in labels are a DiscoverError refusal; F4 wrong-shape session labels ignored then overwritten.
- F5 `judge_many` (pure) holds both listing conflicts; tested directly.
- The 3.4 UI tests no longer "confirm the same link" to enable Check: the stop and revised-sample tests use a site whose
  first pick missed two pages (Correct the untaken pages).
