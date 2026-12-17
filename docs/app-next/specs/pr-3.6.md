# PR 3.6 spec: share one award by file

Source: `docs/HANDOFF-app-next.md` Phase 3 (sharing by file, approved), and `docs/app-next/plan.md`
row 3.6. Built on 3.1's award file format (`.award.json`, version 1, `load_award`, `save_award`,
`fingerprint`, `library()`). Where this file and the plan differ, this file wins.

## Goal
- **Share…** on any award in the library saves one `.award.json` file. It holds the award's reusable
  definition: name, site, editions and recipe.
- **Import award file…** reads such a file. The app checks it strictly, shows what it holds and how
  it compares with an award of the same id, and saves it only when the user confirms.
- The file holds **no local data**:
  - no collection history;
  - no discovery cost or labels;
  - no dates of use;
  - no paths;
  - no addresses.
- The file is the **definition, not a selection**. An award tried on one year on one Mac arrives on
  the other with every edition its definition gives.

Importing never collects, fetches or calls Claude. It only saves a file into the library folder.

## 1. Export: `Api.export_award(award_id, dest_path=None)`
- Any award can be shared: built in, local copy or yours.
- **Content:** `awards.award_to_dict(award)`, which is already only format, version, id, name, site,
  declared editions, `based_on` and recipe. An award with a `discovery` section can't exist (3.1
  refuses one), so a recipe never carries discovery findings.
- **Before writing, one guard:** the file's JSON text must not contain any of these. Otherwise
  refuse with a sentence and write nothing.
  - an email address (any spelling `diagnostics.redact` knows);
  - the user's home folder path;
  - `ANTHROPIC`, or a string shaped like an API key (`sk-ant-`).
  - A definition can't normally hold these, so the guard is a backstop.
- **Writing:**
  - the save dialog suggests `<id>.award.json`, starting in Downloads (the window's default);
  - the app writes through its own temp file beside the target (`mkstemp`, mode 0644, then
    `os.replace`), like 2.3's exports;
  - one file only; never into the app's own folder (the same check as the exports).
- Reply: `{saved: path}` or `{cancelled: true}`. A failure is an `error`, as for every call.

## 2. Import, step 1: `Api.preview_import(path=None)`
- With no path, an open dialog filtered to `*.award.json` and `*.json`.
- **Reading:**
  - refuse files over `awards.MAX_FILE_BYTES` before reading them whole;
  - read as UTF-8;
  - `awards.load_award(text)` checks everything 3.1 does: format, version (a higher version says
    "made by a newer version of the app"), unknown keys, id characters, site, editions on the site,
    edition count, recipe validity, no `discovery`.
  - **Also refused:**
    - the id `library` (reserved, as in 3.3);
    - a file whose `site` host is on `BLOCKED_DOMAINS`, which is no award site.
  - Every refusal comes back as `problem` text fit to show (the `AwardError` message, with the file
    name only, never the full path).
- **The comparison:**
  - The award: name, site, origin it would get, number of editions, the first ten edition labels,
    whether it is an input award (start pages).
  - Against the library, by id:
    - **New:** no award with this id.
    - **Same as a built-in:** same id, and `fingerprint` equal to the built-in's after setting the
      file's `based_on` aside. Nothing to import ("This award is already in the app as it is").
    - **Same as yours:** a local file with the same fingerprint. Nothing to import.
    - **Differs from a built-in** (no local copy yet): importing makes a local copy that replaces
      the built-in. `based_on` is the file's, or the current built-in's fingerprint when the file
      has none, so 3.1's `built_in_changed` keeps working.
    - **Differs from a local award** (copy or yours):
      - editions only in the file, only here, and in both (by key);
      - whether the recipe differs (compare `recipe_to_dict` forms);
      - whether the name differs.
- The preview is kept in memory under a token, one at a time, the same pattern as `preview_list`.
  `cancel_import` drops it. **Nothing is written.**

## 3. Import, step 2: `Api.confirm_import(token, choice)`
The token is used once and must match the kept preview.

- **For a new id, or one that differs from a built-in:** `choice = "save"` writes
  `awards.local_dir()/<id>.award.json` with `save_award`. Nothing else is offered.
- **For an id that differs from a local award:**
  - **`"replace"`:** the file's definition replaces the local one, under the same id.
    - Collection history is stored by `(award_id, edition_key)`, so editions with the same key keep
      their history.
    - The preview has already said how many local editions aren't in the file. They will no
      longer be listed; their history stays in the database.
    - **For an input award, replace keeps the local start pages:** the editions are the union of
      the file's and the local ones, matched by `page_key` (keys are page-based, so they agree).
      The recipe is the file's.
  - **`"keep_both"`:** saved under a new id (`<id>_2`, `_3`…, never `library`), with " (imported)"
    added to the name (cut to the name limit). Origin "yours", no `based_on`.
  - **`"cancel"`:** drops the preview.
- **Before writing, check again** that the library still matches the preview: a file with that id
  appeared, changed or vanished meanwhile. If not, refuse with "The library changed; preview the
  file again," and write nothing.
- **Writing:**
  - through `save_award` (temp file + `os.replace`);
  - the name on disk is always `<id>.award.json`, whatever the imported file was called;
  - the folder is `awards.local_dir()` only.
- Reply: `{saved: {id, name, origin}}`. The page then reloads the library.

## 4. Window (Run tab, Award Library card)
- **Share…** on every award row (built in, local copy, yours). After saving, the message is "Saved
  <file name>. Anyone with the app can add it with Import award file…".
- **Import award file…** in the card's header opens the dialog, then an import card:
  - the award (name, site, edition count, the first edition labels, "start pages" when it is an
    input award);
  - the comparison sentence, and for a local clash the three lists (only in the file, only here,
    both) with counts, recipe "same" or "different", and name;
  - buttons by case: **Add to library** / **Replace mine** / **Keep both** / **Cancel**.
  - **Replace mine** says what goes: "N editions you have aren't in the file and won't be listed
    any more (their collected sites stay in past runs)". For an input award: "Your start pages are
    kept."
- Every text from the file (name, labels, URLs) goes on the page with `textContent`.
- The library's `problems` list (3.1) is unchanged.

## 5. Tests
**Round trip in two isolated app homes** (two temp `DATA_DIR`s and databases, switched by
patching):
- **Home A:** a "yours" award with a template recipe (e.g. years 2020–2026 × two seasons); collect
  one edition (fake engine), so A has history and `award_meta`; then Share.
- **Home B:** Import → `save` → `library()` lists the award as "yours" with every edition, none
  collected, no `discovery_cost`.
- **Content:** the shared file's keys are exactly the format's; no collection, date, cost or path;
  the file loads with `load_award`.

**Refusals, each with nothing written:**
- malformed JSON;
- another `format`;
- a higher `version` (the "newer version" sentence);
- unknown keys;
- an edition off the site;
- a recipe with `discovery`;
- id `library`;
- a blocked site;
- over 2 MB;
- a bad id.

**Conflicts:**
- same as the built-in → nothing to import;
- differs from the built-in → saved as a local copy with `based_on`, and `built_in_changed` as 3.1
  defines it;
- differs from yours: replace keeps same-key history and drops the others from the list only;
- keep both → `_2` and " (imported)";
- an input award: replace keeps the local start pages and adds the file's;
- the library changed between preview and confirm → refused;
- a used or stale token is refused.

**Export guard:** a definition holding an email address, the home path or an `sk-ant-` string is
refused, and no file appears.

**Files:**
- the export never writes into the app's folder;
- mode 0644;
- one file;
- cancelling the dialog writes nothing.

**UI harness:**
- Share on a built-in award;
- Import a new award → Add to library → it appears as "yours";
- Import a clash → Replace mine / Keep both;
- an HTML-holding award name is shown as text.

**Mutation checks (run, report, revert):**
- confirm skips the second library check;
- replace drops an input award's local start pages;
- the export guard is removed.

Each one must make a test fail.
