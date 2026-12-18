# PR 3.5 implementer checkpoint (combined awards, new editions only, retry)

Branch local/pr-1.2, from d076b1a. Spec: docs/app-next/specs/pr-3.5.md.

## Done (committed wip)
- collect.py: `Collector.start_many`, `_plan` checks (none, needs pages, twice, >20), `_launch`, `_execute(plan, sample, job)`, snapshot `awards`
  with per-award `waiting/running/done/stopped`; `start()` is a wrapper; `past_collections` adds `award_ids`, `by_award`, edition `award_id`.
- awards.py: `select_editions`, `all_collected_message`, `attempts`, `complete_ids`, `review_ids`.
- ingest.plan_from_collections: several awards (the one-award refusal lifted), file name joins awards, cut with an ellipsis.
- window_api: `collect_many`, `review_editions`, per-edition `complete`/`attempt`/`retry` in `list_awards`, `preview_collection` source
  now `{awards: [{award_id, award, editions: [{label, state, sites, failed_pages, ids}]}]}` (3.2's single `award`/`editions` shape changes: spec §4).

## To do
page (select boxes, Collect selected panel, per-award progress, Retry, Review selected, Review after a multi-award job), tests, mutations.

## Decisions
- `select_editions(..., history_of=None)`: the spec's `history` parameter is named `history_of` (it would shadow the function).
- "new" returns [] when everything is collected; `all_collected_message` gives the sentence; the API refuses with it.
- Stop marks the award being collected and all later awards `stopped`.

## Progress (later)
Page done (ticks, Collect selected panel, per-award progress, Retry, Review selected, review after a job); tests: tests/unit/test_collect_many.py,
tests/ui/test_multi_ui.py. 3.2's `preview["source"]` assertion changed to the new `{awards: [...]}` shape (spec §4).
Left: mutation checks, full suite, final commit.
