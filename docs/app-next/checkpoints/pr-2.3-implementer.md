# PR 2.3 implementer checkpoint

- Session: https://claude.ai/code/session_01HfYrNykSD9yvexMsFc7Lr2; worktree /home/user/ai-crawler-1.2, branch `local/pr-1.2` (on 35827e3). No pushes.

## Done
- window_api.py: `export_preview`, `export_mailing_list` (token used once; rereads the list; `cached_problems(recheck=True)` for the domains to be written; compares summary + addresses; `changed` returns a new preview/token; writes through a private temp file → `begin_export` → `os.replace` → `finish_export`), `export_report` (one file, no history), `block_addresses`, `block_domain` (free-mail and non-domains refused). Removed `save_results`, `_save_files`, `_write_and_record`, `_copy_allowed`, `_mail_list`, `_unmention`, `_REMOVED_NOTE`, `_OLD_NOTE` (helpers only those used).
- Page: top-bar Save… gone; Mailing List has Exclude / Undo exclude / Add to do-not-email list / Block entire domain… (inline confirm) on ticked rows, plus the same per row ("Only this one" column), Export mailing list… with the preview card (changed path), Export website report… in Websites. Export and action buttons are hidden for an old run without a list.

## Decisions
- An explicit selection beats exclusion in the preview (the page unticks excluded rows itself).
- Temp files are `mkstemp` in the target folder (`.export-*.tmp`), so no other file of the user's is touched.
- File-name suggestion: run name, else the file name's stem, else `run-<id>`.
- An unreadable list message: "Nothing was exported. …" (preview, export, report).
- A wrong token does not clear the current preview.

## Tests
Full suite: 895 passed. Existing tests removed: see report.

## Review fixes (second commit)
1. `os.chmod(temp, 0o644)` before `os.replace` (test: both files 0644; fails without the chmod).
2. `block_addresses`: each element must be one plain address, and `typed_entries` must return exactly that many, no `@domain`; else "Nothing was added. Give email addresses." (file unchanged).
3. `review()` recipients carry `free_mail`; `askDomain` refuses a shared domain before the confirmation.
4. The preview-equals-written test now mirrors the page (defaults, one more unticked, excluded not written); fails with the `total` mutation.
Full suite: 899 passed.
