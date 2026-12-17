# PR 2.1 spec (draft): eligibility core, mail-domain cache, run exclusions, export history

Source: `docs/HANDOFF-app-next.md` Phase 2 §2–3, and `docs/app-next/plan.md` §3 (row 2.1) and §6. Built
on PRs 1.2–1.4: pinned results, `run_rows` and `run_sources`. Where this file and the plan differ,
this file wins.

## Goal
One set of rules decides, for a run:
- each website's status;
- which addresses can be emailed;
- which are picked by default;
- what the counts are;
- what the saved mailing list holds.

The screen, the counts and the saved files then can't disagree. The bug where a site still shows
**Ready to email** after its only address goes on the do-not-email list is fixed here for good.

Only a successful, explicit save records addresses as exported. Runs stop recording.

The CLI is unchanged. `export` still writes `export.csv` and `hypermail.csv` and records in
`exported` as today.

PR 2.2 builds the two linked views on `Api.review`. PR 2.3 adds the recipient actions and
replaces Save with an export that has a preview and a recheck.

## 1. Schema v3 (additive)
New tables (`CREATE TABLE IF NOT EXISTS`), then `PRAGMA user_version = 3`:
- `run_exclusions(run_id, address, excluded_at)`, with primary key `(run_id, address)`. The address
  is stored lowercase.
- `domain_checks(domain PRIMARY KEY, problem TEXT NOT NULL, checked_at)`. `problem` is `''` for a
  domain that takes mail, else the reason `mail._problem` gives.
- `export_events(id, run_id, path, created_at, status)`, where `status` is `pending` or `done`.
- `export_recipients(event_id, address, type, site_url)`, with primary key `(event_id, address)`
  and the address stored lowercase.

Going from v2 to v3 only adds empty tables, so it makes no backup. A v1 database still gets the v2
backup first. Older code ignores the new tables. Running `init_db` twice changes nothing.

## 2. Mail-domain cache (`mail.py`)
- `cached_problems(domains, *, recheck=False) -> {domain: reason}`. It has the same meaning as
  `check_domains`: only bad domains are in the result.
  - It looks up only the domains with no cache row, or every domain when `recheck` is true, and
    stores definite answers (takes mail, or a definite problem) with `checked_at`.
  - "could not be checked" is stored with its time but treated as unknown: it is looked up again
    only after 15 minutes (`RETRY_UNANSWERED_MINUTES`; changed in review so an offline screen isn't
    slow on every open). Until it is answered it is returned as a problem, so the address goes to
    check by hand, as now.
- `export(run_id=…)` (the run's own files at the end of a pass) fills the cache from its check.
  The CLI export doesn't use the cache and is unchanged.
- The views use the cache and look up only the domains never checked. An explicit save rechecks
  the domains of the addresses it is about to write (§6).

## 3. Export history (`history.py`, new)
- `previously_exported(keys) -> {key: {"date", "run_id", "run_name", "legacy"}}`:
  - from a done `export_events` row: its local date and run, with `legacy` false. The newest
    export wins.
  - otherwise from the old `exported` table: `first_exported_at`, with `legacy` true and no run.
- `begin_export(run_id, path, recipients) -> event_id`: one transaction that inserts the event as
  `pending` and its recipients.
- `finish_export(event_id)` marks it `done`. In the same transaction it adds each address to
  `exported` (`INSERT OR IGNORE`, with the run's batch), so the CLI's "exported before" knows too.
- `drop_export(event_id)` deletes a pending event and its recipients.
- `recover_exports()` runs at app start, beside `stop_orphaned_runs()`. A pending event whose file
  exists is finished; one whose file is missing is dropped.

**Legacy rows count as previously exported** (owner's decision, 2026-12-17: option A), including
rows from the run's own batch (every PR 1 app run recorded its own list automatically when it
finished). They are excluded by default. Keep their handling minimal: the label is "Exported before
(old record, DATE)", no run lookup and no extra UI for old runs. The owner's old results were
already handed on; old runs need no special care.

## 4. Runs stop recording
- `Run._execute` no longer records anything in `exported`; the `record` callback and the `listed`
  bookkeeping go.
- The run's own files are still written as now: `run-<id>.csv`, and its hypermail list with
  `exported_before` filled from `previously_exported`. They are internal: the runner records
  nothing, and Save reads the database, not these files.
- The CLI `run` and `export` still record.
- `export(run_id=…)` itself never records (today it falls back to `record_exported` when no `record` is given); only the CLI paths (`run_id` None) record, as now.

## 5. Eligibility (`eligibility.py`, new)
`evaluate(run_id, *, entries, problems, history, exclusions) -> Evaluation`. It is pure: the caller
loads the do-not-email list, the cached domain problems, the history and the run's exclusions.
`load(run_id, *, recheck_domains=None)` does that loading and then calls `evaluate`. It works on
`run_rows(run_id)`, the pinned results, and reuses the export helpers unchanged, in export's order:
1. `_remove_listed`;
2. `_move_dead`;
3. `_add_recipients`, which runs before step 4 and so keeps every site an address is on;
4. `_drop_repeats`;
5. `_filter_links`;
6. `_status`, with the "repeat" rule.

Import them; don't copy them.

**`Evaluation.websites`** has one entry per site, in list order:
- `url`;
- `status` (the effective status, by the same rules as the report);
- `note` (the report's note);
- `links`;
- **every source** of the site, from `run_sources`;
- `checked_on`, `refresh_error` and `refreshing`;
- `addresses`: `[{address, column, state, page, also_on}]`.
  - `state` is one of `eligible`, `listed` (shown marked, on screen only), `dead` (with its
    reason), `unverified` (a check-by-hand address) or `repeat`.
  - `page` is the page the address was found on, from the snapshot's `email_sources`. It is `None`
    for a legacy result: never guess a page for an address.
  - `also_on` lists the other sites that have the same address.

**`Evaluation.recipients`** has one entry per unique address that passed the protections that are
always on (the do-not-email list, dead domains, unverified addresses, repeats):
- `address`;
- `type` (author beats rep, as `_add_recipients` decides);
- `publisher_possible`;
- `sites` (every site that lists it);
- `pages` (`{site: page}` where known);
- `previously_exported` (from `history`, or `None`);
- `excluded` (the time of the run exclusion, or `None`);
- `selected_by_default`: true unless excluded or previously exported. A possible publisher is
  selected by default and flagged.

**`Evaluation.counts`**:
- websites per status;
- recipients: `eligible`, `selected`, `authors`, `reps` (both among the selected),
  `previously_exported`, `excluded` and `publisher_possible`;
- `blocked`: unique addresses kept out, each under one reason, first match wins:
  listed > dead > unverified > repeat.

An address that is both excluded and previously exported counts once, under `excluded`. No address
is ever counted twice.

`mailing_rows(evaluation, selection=None)` gives the HyperMail rows. `None` means the default
selection. A selection is cut to the eligible recipients, so it can never add an address the
protections keep out. The columns and their order are today's `_MAIL_COLUMNS`: author before rep,
`award`/`award_page` from the first source, `exported_before` = the history date.

## 6. Window API
- `results(run_id, status=None)` keeps its reply shape: rows with the CSV column names, `counts`,
  `total`, `list_error`, `do_not_email`, `checked_on` and the rest. For a run with a list it builds
  the rows from `eligibility.load`, so the status is the effective one. A run without a list keeps
  reading its CSV through today's code (`_mark_listed`, `_unmention`). If the do-not-email list
  can't be read, results show without marks and with `list_error`, as now.
- `review(run_id) -> {websites, recipients, counts, list_error, checked_domains_at}`: the data for
  PR 2.2's views. It is refused while the run is going, as `results` is. An unreadable do-not-email
  list makes it return `list_error`, and **no** recipients.
- `exclude(run_id, addresses)` and `include(run_id, addresses)` write and delete `run_exclusions`.
  They are allowed for any run that isn't running, and return the new counts. An exclusion lasts
  through restarts, Retry, Refresh and Resume.
- `save_results(run_id, dest_path=None, selection=None)`:
  1. reads the do-not-email list as it is now (if it can't be read, nothing is saved, as now);
  2. runs `load(run_id, recheck_domains=<domains of the selected addresses>)`;
  3. writes the website report (every site, with the list applied, `scrub()` over every cell) and
     the mailing list from **that one evaluation**, each through a temp file;
  4. records the export: `begin_export` → `os.replace` both files → `finish_export`. If `replace`
     fails, it calls `drop_export`. If `begin_export` fails, nothing is written and the reply says
     the history couldn't be recorded.
  5. replies `{saved, csv_path, mail_list_path, written, dropped: {dead, listed}}`. `dropped`
     counts the selected addresses that the recheck kept out.

  Cancelling the dialog records nothing. The "outside the app's own data" rule stays.

## 7. Rules that must hold
- No file the app writes contains a listed address. `scrub()` runs last, over every cell. Listed
  addresses are never logged.
- Viewing, cancelling, a failed save and the run's own files add no history. Only `finish_export`
  does.
- A site's status on screen equals its status in the saved report.
- The selection can't override the do-not-email list, dead domains, unverified addresses or
  repeats.
- Earlier pinned results are never changed by any of this.

## 8. Tests (offline, temp databases, made-up addresses, `check_domains` faked)
- **The reported bug:** put a site's only address on the list. Then `results` shows `do not email`,
  `review` has no recipient for it, and the saved mailing list has no row for it. This fails on the
  PR 1.4 code: the CSV status says `ok`.
- **Preview equals saved:** after a change to the list, `review()["counts"]["selected"]` equals the
  number of rows in the saved list, and so do the addresses.
- **History only on an explicit save:**
  - a finished run, a stopped run, a failed run, `results`, `review`, a cancelled save and a save
    that fails with `OSError` all leave `export_events` empty and `exported` unchanged;
  - a successful save leaves one done event with exactly the written addresses, and adds them to
    `exported`.
- **A second save:** the addresses saved the first time are previously exported and left out by
  default. A selection that names them saves them, and they are recorded again.
- **Legacy:** a row from another batch, and one from the run's own batch, are both previously
  exported and labelled legacy, with their date.
- **Exclusions:** they survive `continue_run` (retry and refresh) and a new `Api`; `include`
  undoes them.
- **Protections:** a selection naming a listed address, a dead-domain address or a check-only
  address writes none of them.
- **Many-to-many:**
  - one address on two sites is one recipient with both sites, and each site lists it with
    `also_on`;
  - two addresses on one site are both listed under that site.
- **Evidence:** `page` is set from `email_sources`, and is `None` for a legacy snapshot.
- **The cache:**
  - definite answers are cached;
  - "could not be checked" isn't cached;
  - `save_results` rechecks exactly the domains of the selected addresses;
  - a domain that is dead at the recheck is dropped and counted in `dropped`.
- **Recovery:**
  - a pending event whose file exists is finished at start;
  - one whose file is missing is dropped;
  - if `begin_export` fails, no file is written.
- **Schema:** v2 → v3 adds the tables without a backup, and `init_db` twice is a no-op.
- **CLI:** the existing export tests pass unchanged, and the CLI export still records.
- **UI harness:** the Results screen shows the effective status after a list change.

## 9. Test infrastructure
- `tests/conftest.py`'s `_no_dns` fakes only `export.check_domains`. Extend it to fake `mail.check_domains` too, so the cache's lookups never reach DNS (an allowed edit). `cached_problems` must look `check_domains` up in `mail` at call time, so that patch covers it.
- Existing tests must pass unchanged. If a `results` test of a run with a list expects text the evaluation computes differently, stop and explain it in your report rather than changing the test.
