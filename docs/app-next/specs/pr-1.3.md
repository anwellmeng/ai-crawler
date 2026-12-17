# PR 1.3 spec: Resume, Retry failed websites, Refresh

Source: `docs/app-next/plan.md` §4 PR 1.3, built on PR 1.2 (`run_sites` pins, `site_results`,
`runstate`). This file settles the details the plan leaves open; where they differ, this file wins.

## Goal
From Previous runs and Results, the user can finish, retry or refresh a run's websites, and the app
only offers an action that will do something:
- **Resume:** carry on with the sites that never finished.
- **Retry failed websites:** try again the sites that failed or came back with a problem.
- **Refresh:** fetch again sites that have a result, to get a newer one.

The run's CSV and mailing list are written again at the end, as after any pass. Costs add to the
run's totals.

The CLI is unchanged, including `retry`.

## 1. Site status in a run (`runstate.site_status(run_id) -> dict[url, str]`)
Exactly one status per site, from `run_sites` and the site's live `authors` row:

| status | when |
|---|---|
| `refreshing` | pinned, `refresh_requested_at` set |
| `refresh_failed` | pinned, `refresh_error` set (and no request) |
| `done` | pinned, neither of the above |
| `pending` | unpinned; row crawl-pending, or crawled and analyze-pending |
| `failed` | unpinned and not pending: crawl failed, analysis failed or skipped, or an old-model row (`analyze_status = 'done'` with `author_emails IS NULL`) |

`runstate.counts(run_id) -> {total, done, pending, failed, refreshing, refresh_failed, retryable}`.
`retryable` counts the sites that Retry would act on (§2): `failed`, plus `refresh_failed`, plus
`done` sites whose snapshot has no author or rep address and a non-empty `crawl_note` (a sub-page
problem).

## 2. Preparing a pass (`runstate.prepare(run_id, action, urls=None) -> dict`)
Runs in the worker thread, before the preflight, in one transaction. Then the run continues as a
normal pass (stages scoped by `run_id`, bind, export). Returns what it queued, for the log.

`bind_results(run_id)` runs first in every action. An unpinned site that another run has since
analysed is therefore adopted, not crawled again.

- **`resume`:** nothing more. The stages pick up the run's pending sites.
- **`retry`** (`urls` limits it to those sites; default: every retryable site):
  - `failed` because the crawl failed, the analysis was skipped, or it is an old-model row → crawl
    again (`authors.crawl_status = 'pending'`). A skipped analysis means the page text was too short,
    so analysing the same text again would do nothing.
  - `failed` because the analysis failed → analyse again from the stored pages
    (`analyze_status = 'pending'`).
  - `done` with a sub-page problem and no author/rep address, or `refresh_failed`:
    - if a newer snapshot exists that has an author or rep address, or an empty `crawl_note`, move
      the pin to it and clear `refresh_error`. This is an explicit user action, so the pin may move.
    - otherwise crawl again with `refresh_requested_at = now` and `refresh_error = NULL`.
- **`refresh`** (`urls`, default: every pinned site): set `refresh_requested_at = now` and
  `refresh_error = NULL` on the pinned ones, and `crawl_status = 'pending'` on their rows. An
  unpinned site in `urls` is treated as in `retry`.
- **Errors:** old error texts (`crawl_error`, `analyze_error`) stay until a new outcome replaces
  them. Earlier results always survive a failed attempt; that is an existing invariant.

### When a refresh attempt ends without a newer result
Add this rule to `bind_results`: a site with `refresh_requested_at` and no snapshot new enough,
whose row is no longer pending, gets `refresh_error` and its request cleared. "No longer pending"
means the crawl failed, or the analysis failed or was skipped. `refresh_error` is
`"<date>: <reason>"`, where reason is the row's `crawl_error` or `analyze_error`, or "no newer
result" if both are empty. The pin stays.

A site still pending (the run was stopped) keeps its request, so Resume finishes it.

`run_rows`: a pinned site with `refresh_error` adds to its note, after the snapshot's note: "Refresh
on <date> failed (<reason>); showing the result from <snapshot date>". The snapshot date is its
`crawled_at` (local date), or "an earlier check" for a legacy snapshot. The note must never contain
an email address.

## 3. Runner (`runner.Run`)
- `continue_run(run_id, action, urls=None)` replaces `resume`. Keep `resume(run_id)` as
  `continue_run(run_id, "resume")`.
- Order: `prepare` (worker thread) → preflight only if `has_work` → stages with `run_id` → bind → export.
- Refused (`ValueError`, the window turns it into a sentence) when:
  - the run doesn't exist;
  - the run is running;
  - it has no list;
  - the action wouldn't do anything: `resume` with no pending sites (unless the run's CSV is
    missing), `retry` with no retryable site among `urls`, `refresh` with no site.
- Allowed states: `resume` for stopped or failed runs; `retry` and `refresh` for finished, stopped or
  failed runs.
- Tokens and cost continue from the run's stored totals, as `resume` does today. The run's `state`,
  `error`, `ended_at` and `counts` are replaced by this pass's outcome.
- The stop, quit-question, orphan-recovery and `exported` recording rules are unchanged. A stop
  during a retry, then Resume, finishes the retry: the prepared rows are still pending and the
  refresh requests are still set.

## 4. Window API (`window_api.Api`)
- `list_runs`: add `counts_detail` (= `runstate.counts`), and set:
  - `can_resume` = stopped or failed, has a list, and (`pending > 0` or its CSV is missing);
  - `can_retry` = not the active run and `retryable > 0`;
  - `can_refresh` = not the active run, and `done + refresh_failed > 0`.
- `retry(run_id, urls=None)` and `refresh(run_id, urls=None)`: same guards and locking as `resume`
  (`_ready_to_run`, one run at a time), then `continue_run`. They return `{"run_id": …}` or the
  refusal.
- `results(run_id)`: each row gains, from `runstate`:
  - `checked_on`: the local date of the pinned snapshot's `crawled_at`, `"age unknown"` for a legacy
    snapshot, or `None` if unpinned;
  - `refresh_error`: the text, or `None`;
  - `refreshing`: bool.

  Match rows to sites the way `_mark_listed` already does (the scrubbed URL).

## 5. Page (`ui/`)
All text goes in with `textContent`. No native `confirm()`: pywebview's window may not show one, and
the UI tests dismiss dialogs.
- **Previous runs**, for each run:
  - a counts line: "`N` not finished · `M` failed · `K` refresh failed", leaving out any zero part;
  - buttons, shown only when the matching `can_*` is true: **Resume**, **Retry failed websites
    (M)**, **Refresh all…**.
  - **Refresh all…** opens an inline confirmation in the run's item: "Fetch all `N` websites again?
    Claude cost is added to this run." with **Refresh** and **Cancel**.
- **Results**: a "Checked" column showing `checked_on`, and a per-row **Refresh** button that calls
  `refresh(run_id, [url])`. It is disabled while a run is active. A row with `refresh_error` shows it
  as a warning line in the note cell. A row with `refreshing` shows "Refresh waiting".
- While a pass runs, the current-run card works as it does for a new run.

## 6. Tests (offline, temp databases, made-up `.test` addresses)
- `site_status` and `counts` for each status. `retryable` includes the sub-page-problem `done` site
  and excludes a clean `done` one.
- An all-failed crawl: `can_resume` false, `can_retry` true. Retry calls the fake crawl with exactly
  those URLs, and the run ends `finished` with their new results.
- An analysis-only failure is analysed again, not crawled. A skipped site is crawled again, not
  analysed again.
- Adoption: A fails on Beta, B succeeds on Beta, then A's Retry pins B's result and crawls nothing.
- A failed refresh keeps the old pin. Then:
  - `refresh_error` is set and the request is cleared;
  - `run_rows`' note has both dates and no address;
  - `results` shows the warning.
- A successful refresh moves the pin. Another run pinned to the old snapshot keeps it.
- A stop during a retry, then Resume, finishes it (the fake crawl sees the rest).
- Costs: the totals after a retry are the earlier totals plus this pass's tokens.
- Refusals: resume with nothing pending, retry with nothing retryable, any action while running.
- UI harness:
  - after a finished run with failures, the history shows the counts and **Retry failed websites
    (M)**; clicking it runs a pass and the counts update;
  - **Refresh all…** asks inline, and Cancel does nothing;
  - the Results "Checked" column shows text, not HTML.
- All existing tests pass unchanged, except where `resume` moved to `continue_run`; keep `resume` as
  a wrapper so they don't need to change.
