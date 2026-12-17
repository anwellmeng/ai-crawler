# PR 2.3 spec (draft): recipient actions, and exports with a preview

Source: `docs/HANDOFF-app-next.md` Phase 2 §2–3, and `docs/app-next/plan.md` row 2.3 and §6. Built on
PR 2.1 (eligibility, history, exclusions) and PR 2.2 (the two views and the selection). Where this
file and the plan differ, this file wins.

## Goal
- Act on recipients from the Mailing List: exclude from this run, add to the do-not-email list,
  block a whole domain.
- **Export mailing list** is the main action: a preview of exactly what will be written, a recheck
  just before saving, then one file.
- **Export website report** is a secondary action under Websites.
- **Save…** goes, and so does saving both files at once. Saving one file never creates,
  overwrites or deletes another.

## 1. Recipient actions
These work on the ticked rows, or on one row from its own menu. Every message says what the
action reaches.
- **Exclude from this run** / **Undo**:
  - calls `exclude` / `include` (PR 2.1);
  - the message says: "Left out of this run's mailing list only. Other runs and the do-not-email
    list are unchanged."
  - Excluded rows stay in the list, unticked and labelled. The filter from PR 2.2 finds them.
- **Add to do-not-email list:**
  - adds the exact address (`suppress.add_do_not_email`);
  - the message says: "Never exported again, from any run. Undo it in Settings."
  - No confirmation, because Settings can take it off (with its backup).
- **Block entire domain:**
  1. adds `@domain`;
  2. first, an inline confirmation: "Block every address at `domain`? That's `n` addresses in
     this run, and it applies to every run and every future export."
  3. **Yes, block it** / **Cancel**.
  - A free-mail domain (`config.FREE_MAIL_DOMAINS`) is refused: "`gmail.com` is shared by many
    people. Block single addresses instead."
- After any action, the page reloads `review()`. The selection is kept for addresses that are
  still there.
- If the do-not-email list can't be read, the list actions are refused with the list's own
  message, and nothing is written.

## 2. Export mailing list
- **API:**
  - `export_preview(run_id, selection) -> {token, total, authors, reps, publisher_possible,
    not_included: {excluded, exported_before, unticked}, blocked: {listed, dead, unverified,
    repeat}}`.
    - Each address counts once, under one reason. The precedence is PR 2.1's for `blocked`, then
      excluded > exported before > unticked.
    - It uses the cached domain checks and writes nothing.
  - `export_mailing_list(token, dest_path=None)`:
    1. refuses an unknown or stale token;
    2. reads the do-not-email list again, and rechecks the mail domains of the addresses about to
       be written (`cached_problems(recheck=True)`);
    3. **if the result differs from the preview**, it writes nothing and returns
       `{changed: true, preview: <new preview>}`. The page shows the new numbers and asks again.
    4. otherwise it shows the save dialog. A cancel returns `{saved: false}` and records nothing.
    5. it writes **only** the mailing list: temp file, then `begin_export` → `os.replace` →
       `finish_export`, as in PR 2.1.
    6. it returns `{saved, path, written}`.

    The file name suggested is `mailing-list-<run name>.csv`, with the name made safe for a file
    name.
- **Page:**
  1. **Export mailing list…** opens a preview card: "`T` addresses: `a` authors, `r`
     agents/publicists (`p` possible publishers)", a breakdown of what is not included, then
     **Export** and **Cancel**.
  2. If something changed, the card reads "Something changed since the preview: here are the new
     numbers." and asks again.
  3. After a save, the history labels refresh at once (reload `review()`), so the addresses just
     written read "Exported before: today".
- **Failures:**
  - An unreadable do-not-email list blocks the export, with its message.
  - If the history can't be recorded before writing, nothing is written and the message says
    so.
  - If the move fails, the event is dropped and the message says "The file could not be saved
    there…".
  - A save whose recording was interrupted is put right at the next start (PR 2.1's
    `recover_exports`).

## 3. Export website report
- **API:** `export_report(run_id, dest_path=None)` writes the website report: every site, the
  report's columns, the do-not-email list applied and `scrub()` over every cell. It writes **only**
  that file and records nothing.
- **Page:** **Export website report…** in the Websites toolbar.

## 4. Removals
- `save_results` and the top-bar **Save…** go. Nothing calls `_copy_allowed` any more; remove it
  and its tests, and say so in the report.
- No export path may `unlink` or overwrite a file other than the one the user chose. Today's
  `save_results` deletes the companion mailing list first. That rule goes, because each file is
  now saved on its own.

## 5. Tests
- **One file only:** an existing `x-hypermail.csv` beside a chosen `x.csv` survives a report
  export, and the reverse. A mailing-list export creates no other file.
- **Preview equals written:** after an exclusion, a list add and a domain block, the preview's
  `total` equals the rows written, and so do the addresses.
- **Recheck:**
  - a domain that goes dead between preview and export gives `changed: true` and writes nothing;
  - the next export writes without it;
  - so does an address put on the list between preview and export.
- **History:**
  - only `export_mailing_list` adds history;
  - `export_report`, a cancel and a failed move add none;
  - after an export, `review()` shows "exported before" for exactly the written addresses.
- **Block domain:**
  - it asks first;
  - a free-mail domain is refused;
  - after it, no address at that domain is a recipient in any run.
- **Exclusions:** survive a restart (new `Api`), Retry and Refresh. Undo puts them back at their
  default selection.
- **UI harness:**
  - the preview card's numbers;
  - the changed-since-preview path;
  - the domain confirmation;
  - the scope messages;
  - every text shown as text.

## 6. Decisions made before the build (orchestrator, 2026-12-17)
- **Runs with no stored list.** After the v2 rebuild, a run has no list only when it never read
  one or its CSV was already gone, so `_copy_allowed` has nothing left to copy. Both exports refuse
  such a run: "This run has no list of websites to export." The page shows no export buttons for
  it (PR 2.2 already shows no Mailing List). The owner said old runs need no special care.
- **The preview token.** One preview is kept in memory, as `preview_list` does. A new preview
  replaces it; a token is used once (a save, a cancel at the dialog or a `changed` reply ends it;
  `changed` returns a new token). "Stale" means not the current token, or the run became active.
- **"Differs from the preview"** compares everything the preview returned except the token: the
  numbers, and the addresses that would be written. Same addresses and same numbers means no
  question.
- **List actions are API calls of their own**, so the server enforces the rules too:
  - `block_addresses(addresses)` adds exact addresses (`suppress.add_do_not_email`);
  - `block_domain(domain)` adds `@domain` and refuses a domain in `config.FREE_MAIL_DOMAINS`, or
    one that isn't a plain domain. The page asks first; the server doesn't.
  - Both refuse, writing nothing, when the list can't be read, with the list's own message.
  - Settings keeps `add_do_not_email` as it is.
- **File names.** The mailing list suggests `mailing-list-<run name>.csv`; the report suggests
  `websites-<run name>.csv`. The run name is the user's name for it, else the file name, else
  `run-<id>`, made safe: letters, digits, space, `-`, `_` and `.` kept, the rest replaced by `-`,
  cut to 80 characters.
- **The app's own folder.** Neither export writes into the app's data folder (as `_save_files`
  refused before): "Choose a folder outside the app's own data."
- **Exclude/Undo while a run is active** stay refused, as in PR 2.1 (`_idle_run`).
