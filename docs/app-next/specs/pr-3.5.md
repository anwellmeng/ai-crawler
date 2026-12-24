# PR 3.5 spec: combined awards, new editions only, retry a partial edition

Source: `docs/HANDOFF-app-next.md` Phase 3 §3, and `docs/app-next/plan.md` row 3.5. Built on 3.1
(library, editions, `history`) and 3.2 (`Collector`, `collections`, `plan_from_collections`,
`preview_collection`). Where this file and the plan differ, this file wins.

## Goal
- **Collect several awards in one go.** Each award is configured on its own with one of:
  - **All editions**;
  - **Choose editions** (a custom subset);
  - **New editions only**: every edition with no complete collection yet.
- **Review several awards' collections as one list.**
  - A site found by two awards, two editions or two pages is one website with **every** source kept:
    award, edition and page.
  - Recipients are de-duplicated across sites as today (eligibility's `_drop_repeats`; nothing new).
- **Show the latest complete collection and the latest attempt of each edition separately**, and let
  the user **Retry** an edition whose latest attempt was partial or failed. A retry never discards
  the sites an earlier attempt found.

Out of scope:
- new editions that the award's definition doesn't list yet (e.g. a 2027 that isn't in the
  recipe's range): they appear when the definition is updated, by a new app version or by
  importing an award file (3.6);
- sharing (3.6).

## 1. Choosing editions: `awards.select_editions`
`select_editions(award, mode, keys=None, history=None) -> list[str]`, pure apart from reading
`history` when it isn't given.

- `mode = "all"`: every edition, in the award's order.
- `mode = "custom"`: `keys`, in the award's order.
  - An unknown key raises `AwardError` naming it.
  - An empty list raises "Choose at least one edition."
- `mode = "new"`: every edition with **no complete, non-sample collection** (`awards.history`).
  - So a partial, failed, stopped or sample-only edition, or one never collected, is included.
  - It may come out empty: "Every edition of <award> has been collected. Choose editions to
    collect one again."
- **Input awards** (user start pages): the editions are the start pages saved so far; all three
  modes work on them. With none saved, `needs_start_pages` as today.
- An award with one edition `all` works the same: "new" includes it until it is complete once.

## 2. Collecting several awards: `Collector`
- **`start_many(requests) -> job`**:
  - `requests` is a list of `(award, [edition keys])`, already resolved by `select_editions`, in
    the order chosen.
  - Awards are collected one after the other, and each award's editions in order. Each edition is
    collected exactly as 3.2 does it: its own `collections` row; complete, partial, failed or
    stopped; its pairs in `collection_sites`.
  - The whole Collect click shares one `job`.
- **`start(award, keys, sample=)` stays** as the one-award entry point, now a thin wrapper.
  - A sample is still one award and one edition.
  - `start_many` refuses `sample`.
- **Checks before anything starts**, refused with a sentence and nothing recorded:
  - an award with no editions chosen;
  - an award that needs start pages;
  - the same award twice;
  - more than 20 awards.
- **Browser:** if any chosen award's recipe uses the browser, the job waits for the app's browser,
  as 3.2 does for one award.
- **`snapshot()`:**
  - keeps 3.2's fields for the award being collected now;
  - adds `awards: [{award_id, name, state, editions: [...]}]`, one entry per award in the job, with
    its editions' states. An award's `state` is `waiting`, `running`, `done` (every edition
    finished, whatever their states) or `stopped`.
- **Stop** stops the current edition (`stopped`). Later editions and later awards get no rows, as
  in 3.2. Editions finished before the Stop keep their results.
- **An exception in one award's edition** marks that edition `failed` and goes on, as 3.2 does
  within an award. The job is `failed` only for an error outside an edition.

## 3. History per edition: complete and latest attempt
`awards.history(award_ids)` keeps its return value (the latest complete, non-sample collection).
**New `awards.attempts(award_ids)`:** for each `{award_id: {edition_key: …}}` it gives the latest
non-sample collection in any finished state: `{id, state, date, sites, failed_pages, error}`.
- `running` collections are left out (after a crash they are `stopped` already).
- Samples are left out. A sample never marks an edition complete and never shows as an attempt.

**`list_awards`** adds, per edition:
- `complete`: `{date, sites}` or null (from `history`, as `collected_at`/`sites` today; keep those
  keys too);
- `attempt`: the latest attempt, or null;
- `retry`: true when the latest attempt is `partial`, `failed` or `stopped`, **and** is newer than
  the latest complete collection.

## 4. Retry a partial or failed edition
- **Retry** is a Collect of that one edition (custom mode, one key) through the same job slot, so
  the edition gets a new `collections` row.
- Nothing is deleted and no earlier row changes.
- **Reviewing an edition: which collections are used.** `review_ids(award_id, edition_key) ->
  list[int]`:
  - Take the newest complete, non-sample collection, if any. **Plus** every partial collection
    newer than it (or every partial, if there's no complete one).
  - A partial retry therefore **adds** to what was found before, and never hides it.
  - A failed collection has no sites to add, and a stopped one is not used.
  - **Why the union is safe:** every pair was found by the same recipe on the award's own pages;
    planning de-duplicates by `page_key`; a site found twice keeps both sources.
- `ingest.plan_from_collections(ids)` **accepts collections of several awards.**
  - Lift 3.2's "one award at a time" refusal.
  - Every other refusal stays: samples, and states other than complete or partial.
  - Sites are matched by `page_key` across all of them, in the order of the ids given.
  - Each site carries every page it was found on, with `(award, edition, page)` in
    `PlannedSite.awards`.
  - `file_name` joins the awards: "BookFest: Spring 2026, Fall 2026 + Page Turner: 2025", cut to
    `MAX_FILE_NAME` with "…".
- **`Api.review_editions(choices)`:**
  - `choices` is `[{award_id, editions: [keys]}]`.
  - It turns each edition into its `review_ids`, then calls `preview_collection(ids)` (3.2), so the
    one review (counts, problems, estimate, refresh choice, `start_reviewed`,
    `export_website_urls`) works unchanged.
  - An edition with no reviewable collection is refused, by name: "Page Turner 2025 hasn't been
    collected yet."
- **`preview_collection`'s `source`** lists each award with its editions: the state, sites, failed
  pages, and the collection ids used.

## 5. Window (Run tab, Award Library card)
- **Each award row gets a check box.** With one or more ticked, **Collect selected…** opens a panel
  with one block per award:
  - **All editions** / **New editions only** / **Choose editions** (the edition check boxes as in
    3.2);
  - under it, "N editions will be collected", or the "every edition has been collected" sentence.
  - An award that needs start pages shows its 3.2 note and blocks Start until they are added.
  - Already-complete editions in **All** or **Choose** show "collected on DATE (N sites): will be
    collected again".
- **Progress:** one line per award (waiting, collecting <edition>, done), and under it its editions
  with their states, as in 3.2. **Stop** as in 3.2.
- **Edition list per award:**
  - "Collected <date>: N sites" (the latest complete collection);
  - when `attempt` differs from it, "Last try <date>: partial, 12 pages couldn't be read" (or
    failed or stopped) with **Retry**;
  - the attempt's error in `textContent`.
- **Review selected…** takes the ticked editions across ticked awards and calls `review_editions`.
  - It is disabled with a reason when a ticked edition has nothing to review.
  - The review card (3.2) shows each award with its editions and states in its source block.
- After a multi-award collection, the page offers **Review** for what was just collected (every
  complete or partial edition of the job).

## 6. Tests
Offline (`FakeFetcher` with fake award sites, temp database).

**`select_editions`:**
- all and custom keep the award's order;
- custom with an unknown key, or an empty list;
- **new includes partial, failed, stopped, sample-only and never-collected editions, and skips only
  complete ones**;
- new on an award with everything collected gives the sentence;
- input awards.

**`start_many`:**
- two awards, editions in order, one `job`;
- per-award snapshot states;
- one edition raising doesn't stop the others;
- Stop during award 2 keeps award 1's results and records no row for later editions;
- the same award twice, or more than 20 awards, are refused;
- a sample is refused;
- one job at a time, also against a run and a discovery.

**`attempts` / `list_awards`:**
- complete then partial gives `retry` true, and the complete stays shown;
- partial then complete gives `retry` false;
- samples never show.

**`review_ids`:**
- the newest complete plus later partials;
- no complete: every partial;
- failed and stopped are not used;
- **a retry that finds fewer sites never hides the sites an earlier partial found.**

**Multi-award plan:**
- a site found by two awards is one site with both sources and both `(award, edition, page)`
  entries in `run_sources` after Start;
- the file name joins the awards;
- a sample among the ids is still refused.

**`review_editions`:** an uncollected edition is refused by name.

**UI harness:**
- tick two awards → Collect selected → each block's modes → progress per award;
- the Retry button appears for a partial latest attempt and starts a one-edition collection;
- Review selected opens the review card with both awards in its source block.

**Mutation checks (run, report, revert):**
- "new" skips partial editions;
- `review_ids` uses only the newest collection;
- `plan_from_collections` keeps only the first source of a duplicate site.

Each one must make a test fail.
