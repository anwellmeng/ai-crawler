# PR 3.6 implementer checkpoint (share one award by file)

Branch local/pr-1.2, from 44407b0. Spec: docs/app-next/specs/pr-3.6.md.

## Done (wip commit)
- sharing.py: `export_text` (guard: `redact(text) != text`, ANTHROPIC, sk-ant-), `read_award_file`, `compare`, `differences`, `describe`, `apply`
  (second library check by `_signature`, save / replace / keep_both).
- awards.py: `builtin_awards`, `local_awards`, `RESERVED_IDS`.
- window_api: `export_award`, `preview_import`, `cancel_import`, `confirm_import`, `pick_award` dialog (app.py, harness).

## To do
Tests (unit round trip in two homes, refusals, conflicts, guard, files), page (Share…, Import award file…, import card), UI tests, mutations.

## Decisions
- Import preview reads the file with `json.loads` then `load_award(dict)` (a string would be taken as a path).
- The second check compares a signature: the built-in's fingerprint and the sha256 of the local file's bytes (or None).
- Export refuses the app's own folders: OUTPUTS_DIR/runs, `awards.local_dir()` and the database's folder.

## Done
Page (Share…, Import award file…, import card), tests (tests/unit/test_sharing.py, tests/ui/test_share_ui.py), four mutations all caught.
No existing test changed.

## Review round 1 (R1 to R3)
- R1 `read_award_file` refuses a non-dict top level ("Not an award file.") before `load_award`, which would read a string as a path.
- R2/R3 `confirm_import` checks token and choice (`sharing.choice_error`) under the lock without using the preview up; only a matching token
  with a fitting choice consumes it. A changed library still consumes it.
- Also: `pollDiscovery` re-polls if a job starts while the last poll loop is finishing; a racy 3.4 UI test now waits for Approve, not the title.
