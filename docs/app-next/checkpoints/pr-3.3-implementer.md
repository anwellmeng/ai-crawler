# PR 3.3 implementer checkpoint (add a new award: guided discovery)

Branch local/pr-1.2, from 1e5240b. Spec: docs/app-next/specs/pr-3.3.md. Done; suite 1067 passed (1020 before).

## Decisions / deviations
- Structure question: the user picks among the start page's internal *links* (what `_ask_structure` hands an asker, answer = a link index),
  not the candidate groups the spec describes; the groups are only in discovery's own `unsettled` (shown in the result).
- Snapshots of Collector (3.2) and Discoverer use `problem`, never a top-level `error`: the page's `call()` reads a top-level `error` as
  "the call failed". This was a latent 3.2 bug (a whole-collection failure would have shown as a lost bridge); fixed + tested.
- `Discoverer` keeps a pending result with a `ready` flag; only a ready one gets a token on the page. `save_discovered` re-checks `ready`.
- `award_meta` is written when the user approves (API thread), not in the job's coroutine: the award doesn't exist before that.
- `LLMAsker.usage` records every reply; `tests/fakes.message()` takes an optional `usage=(in, out)`.
- `DISCOVER_LLM_PRICE_*` are placeholders (TODO(orchestrator)); also `DISCOVER_QUESTIONS`, `DISCOVER_ESTIMATE_*_TOKENS`.
- Ids: `discover.derive_name`, lower-cased, `_2`, `_3` on a clash with the library, never `library`.
- New panels use class `panel`, not `collect-panel`, so the 3.2 selectors stay unique.
- Schema v5 `award_meta`; existing `user_version` asserts 4 -> 5 (test_migration_v2, test_schema_v2/v3/v4).

## Changed files
New: discovering.py, tests/unit/test_discovering.py, test_discovering_api.py, tests/ui/test_discovery_ui.py.
Edited: db.py, config.py, scrapers/discover_llm.py (usage), collect.py (problem key), window_api.py, ui/*, tests/fakes.py,
tests/unit/test_collect.py (problem test), schema tests.

## Mutation checks (each fails tests)
proposal used without confirmation; Claude asked without use_claude; stale question id accepted; Approve without ready;
library/clashing id saved; innerHTML for a candidate link text.
