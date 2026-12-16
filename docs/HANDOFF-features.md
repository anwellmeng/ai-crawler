# Handoff: add-on features (separate from the desktop app in `docs/HANDOFF.md`)

For whoever continues this (for example a cloud session, on "continue the app features"). Delete this
file when the four features are merged.

**Last updated:** 2026-12-16, branch `feature/do-not-email`.

## Job
The owner picked all four of these. A Sonnet subagent writes code; the main session reviews, writes
tests and docs, verifies with data and does git. Branches are stacked on
`feature/app-packaging-proof` (PR #5), each PR's base is its parent branch, and the owner merges.
Don't work on the desktop app's branches. Non-major design choices are delegated; major ones wait.

| # | Feature | Branch | Status |
|---|---|---|---|
| 1 | `.xlsx` input, links in any column | `feature/looser-input` | PR #6 open |
| 2 | `hypermail.csv`, one address per row | `feature/hypermail-file` | PR #7 open |
| 3 | do-not-email list, "exported before" | `feature/do-not-email` | PR #8 open |
| 4 | publisher/shop pages not marked safe | `feature/publisher-pages` (off do-not-email) | in progress: flag only |

## Decisions
- Ambiguous input columns ingest nothing rather than guess.
- HyperMail's import format is unknown; the column names are plain guesses.
- "Exported before" only marks; it never removes. An unreadable do-not-email list stops the export.

## Feature 4
Intent: an email found through a book or product page on a publisher's or shop's site should go to
`check_emails`, not the sendable columns. 296 of the 620 links in the owner's IBPA list have a
product/book path, but many such paths are on the author's own site, so the URL alone is not enough.
The plan was to read a real run of that list before designing the rule, and to drop the feature if
wrong addresses turn out to be rare.

Result of that run (529 rows): no `author_emails` address from a book page looked wrong; about 6 of
45 addresses from inner (non-homepage) pages were publisher publicity staff, all already `rep`. A
"host listed several times" rule did not find them. **Decided:** flag, don't move: a `rep` address
whose input link is not a homepage gets `publisher_possible` = yes in `hypermail.csv` and a note in
`export.csv`.

## Watch out for
- A cloud session has no `data/` and no `.env`: it can write code and tests, not run real lists.
- The app's step 2 (`feature/app-engine`) also changes `export.py`, `config.py` and `db.py`
  (including a `repeat` status), so expect conflicts with these branches. Rebase mine onto
  whichever merges first.
- The public repo gets no keys, real addresses or personal details.
