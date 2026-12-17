# PR 1.4 spec: pre-run review and reuse age

Source: `docs/app-next/plan.md` §4 PR 1.4, built on PR 1.2 (snapshots, pins, `store_list`) and PR
1.3 (`runstate.prepare`, refresh requests). This file settles the details the plan leaves open;
where they differ, this file wins.

## Goal
After choosing a list, the user sees what the run will do before anything is written:
- how many websites are new;
- how many will reuse a recent result;
- how many have a result older than the reuse age (default 180 days);
- how many failed or never finished before;
- what in the file couldn't be used.

For the older results the user chooses: refresh all of them, choose which, or reuse all. Nothing is
refreshed without that choice.

The CLI is unchanged.

## 1. Settings
- `db.get_setting(key, default)` and `db.set_setting(key, value)` use the `settings` table from PR 1.2.
- `reuse_days`: an integer from 1 to 3650, default 180.
- `Api.get_settings() -> {"reuse_days": int}`.
- `Api.save_settings(reuse_days)` checks the value. A bad one is refused with a sentence and nothing
  is written.
- A Settings card, "Reuse results", has a number field (days) and Save. Its message line works like
  the key card's.

## 2. Classifying a list (`planning.py`, new)
`classify(plan, reuse_days, today=None) -> Review`. It reads the database and writes nothing.
`today` is a local `date`, for tests.

Each site of the `ListPlan` is matched to a stored row by `page_key`, the way `store_list` matches.
Move the matching into an ingest helper both can use (e.g. `ingest.stored_urls(conn, keys) ->
{key: url}`) so they can't drift. Each site then gets one kind:

| kind | when |
|---|---|
| `new` | no stored row |
| `reuse` | latest snapshot (`MAX(id)`) has `crawled_at` and its age ≤ `reuse_days`; or the snapshot is legacy (no `crawled_at`) but the row's `created_at` is ≤ `reuse_days` ago. A crawl always comes after the row was made, so that result is provably fresh. |
| `outdated` | latest snapshot older than `reuse_days`: `age_days` = its age, or `None` ("age unknown") for a legacy snapshot whose row is older than `reuse_days` |
| `retry` | a stored row with no snapshot: pending, crawl failed, analysis failed or skipped, or an old-model row |

- **Age** is in local calendar days: the local date of today minus the local date of the UTC
  timestamp. Day 180 with `reuse_days = 180` is `reuse`; day 181 is `outdated`.
- **`Review`** holds:
  - `sites`: url, key, kind, `age_days`, and the stored url if any;
  - counts per kind;
  - `unusable` (all of them; the window shows the first 10 and the count), plus the `blocked` and
    `repeated` counts from the plan;
  - `reuse_days`.

## 3. Starting from a review
- `Api.preview_list(path)`:
  1. checks the path as `start` does;
  2. calls `read_list` and `classify` (with the stored `reuse_days`);
  3. keeps `{token, path, plan}` in memory, one at a time (a new preview replaces the last);
  4. returns `{token, file_name, counts, unusable: first 10 as [{line, text}], unusable_total,
     blocked, repeated, outdated: [{url, age_days}], reuse_days}`.

  A `ListError` is refused with its message. Nothing is written.
- `Api.cancel_preview()` drops the preview.
- `Api.start_reviewed(token, refresh)`, where `refresh` is `"all"`, `"none"` or a list of urls from
  the preview's outdated list:
  1. refuses an unknown or stale token ("Choose the list again.");
  2. **classifies again** against the database as it is now, with the stored plan;
  3. starts the run.

  The run stores its list with `store_list(plan, run_id)` as before, then, in the same worker step
  before the preflight, a new `runstate.apply_review(run_id, kinds, refresh_urls)`:
  - `reuse` sites, and outdated ones not chosen: pinned to their latest snapshot now;
  - outdated sites chosen: pinned to their latest snapshot, with `refresh_requested_at = now` and
    `crawl_status = 'pending'` (the same as `prepare("refresh")`);
  - `retry` sites: handled as `prepare("retry")` handles an unpinned site (crawl again, or analyse
    again for a failed analysis);
  - `new` sites: nothing (their row is pending already).

  Then preflight (only if `has_work`) → stages → bind → export, as now.
- `Api.start(path)` stays and means "preview + start with refresh none", so existing tests and
  callers keep working.
- **Pinned sites need no work.** `db.scope(run_id=…)` becomes "the run's sites that are unpinned or
  have a refresh request", and `runstate.has_work` uses the same set. Otherwise a reused site whose
  row happens to be pending (another run's stopped refresh) would cost Claude work this run can't
  use. Make sure PR 1.3's actions still reach every site they prepare: retry and refresh set a
  request or leave the site unpinned.

## 3b. The rescan after a stop (fixes a PR 1.2/1.3 gap)
Today a stopped run is bound at the stop (`_execute`'s fallback) and again by `prepare()` on Resume,
so every site analysed before the stop is pinned. Resume then runs the rescan over those pinned
sites: it fetches the contact page, analyses it again (Claude cost) and makes a newer snapshot, which
`bind_results` never adopts because the pin has no refresh request. With §3's narrower scope the
rescan wouldn't run at all, and those sites would lose it for good. Fix:
- `bind_results(run_id, *, final=True)`. With `final=False`, an **unpinned** site whose `authors`
  row matches `crawl.RESCAN_CANDIDATE` is left unpinned: its rescan hasn't been tried. With
  `final=True` everything is bound as today.
- `final=True` only in `run_pipeline`'s bind at the end of a pass (after the rescan stage, so a
  candidate still unrescanned there has no usable contact link and is pinned). `final=False` in
  `_execute`'s stop/failure fallback and in `prepare()` (all actions).
- `_status_of`: an unpinned site whose row is crawled, analysed (`analyze_status = 'done'`) and has
  `author_emails IS NOT NULL` is **pending**, not failed. (Only a deferred candidate can be in that
  state.) So it counts toward Resume, isn't retryable, and Retry never crawls it again.
- Such a site is unpinned, so it is in the run's scope and `has_work` sees it.
- `run_rows` already shows an unpinned site from its live row; no change.

Tests (each must fail on the PR 1.3 code, and say how you checked):
- stop after analyze, before the rescan → Resume → the rescan runs once for that site, and the run's
  CSV shows the rescanned result;
- a deferred site counts as pending, `can_resume` is true, `can_retry` is false for it, and Retry
  doesn't call the fake crawl for it;
- a candidate whose contact link isn't usable is pinned by the end-of-pass bind, so `has_work` is
  false afterwards.

## 3c. One worker step
`store_list(plan, run_id)` and `apply_review(...)` run in **one** `_in_thread` call, so a stop can't
fall between them (a thread can't be cancelled; a stop waits for it). `apply_review` matches the
review's sites to `run_sites` rows by `page_key`, not by the url as written in the file.

## 4. Page
All text goes in with `textContent`; no native dialogs.
- **After Choose list**, the page calls `preview_list` and shows a review card in place of the bare
  Start row:
  - a summary line: "`T` websites: `a` new, `b` reused, `c` older than `D` days, `d` failed or
    unfinished before". Zero parts are left out.
  - if the file had problems: "`n` lines could not be used", with the first 10 (line number and
    text) and "and `k` more".
  - **if there are older results**: the line "`c` websites have a result older than `D` days." and
    three buttons:
    - **Refresh all older** — select "all";
    - **Choose websites** — a checkbox list of url + "`age` days" or "age unknown", all unchecked;
    - **Reuse all** — select "none".
    One must be chosen before Start is enabled; until then `#start-why` says "Choose what to do with
    the older results."
  - **Start** and **Cancel**. Cancel calls `cancel_preview` and clears the chosen file.
- Choosing another list replaces the review. Start works as now once the run begins.

## 5. Tests (offline, temp databases, made-up addresses)
- **Boundary:** with `reuse_days = 180`, a snapshot crawled 180 local days ago is `reuse` and one
  181 days ago is `outdated` with `age_days = 181`. A custom `reuse_days` moves the boundary.
- **Unknown age:**
  - a legacy snapshot whose row was created 10 days ago is `reuse`;
  - one whose row was created 400 days ago is `outdated` with `age_days = None`.
- **Ages that must not move:**
  - a failed refresh doesn't make a result look new (`crawled_at` unchanged, still outdated);
  - a reimport (`store_list` again) doesn't change age;
  - export and `results` don't change age.
- `preview_list` and `cancel_preview` write nothing: compare a dump of every table before and after.
- **`start_reviewed`:**
  - with "none", outdated sites are pinned and the fake crawl isn't called for them;
  - with a url list, only those are crawled, their pins move on success, and the rest keep theirs;
  - with "all", every outdated site is crawled;
  - `retry` sites are crawled (or analysed) again;
  - a stale token is refused.
- **Reopening after a stop:** start with a refresh choice → stop → Resume → the chosen refresh still
  happens and nothing is asked again.
- **Scope:** a reused site whose row is pending is not crawled or analysed by this run.
- **Settings:** save/load, out-of-range and non-integer values refused, and the default is 180.
- **UI harness:**
  - the review card's summary and problems show as text;
  - with older results, Start stays off until a choice is made;
  - Choose websites → tick one → Start → only that site is refreshed;
  - Cancel clears the review;
  - the Settings card saves `reuse_days`.
- All existing tests pass unchanged.
