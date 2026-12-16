# Worklog

Newest last. One entry per milestone: what was done, by whom, review findings, test counts.

## 2026-12-16

- Read codebase; proposed approaches A/B/C. User picked A with DOM-first discovery.
- Wrote stage 1 and stage 2 specs (`design.md`, `design-stage2.md`).
- Installed deps (`pip install -e ".[dev]"`); baseline 218 tests pass.
- Stage 1 subagent (Sonnet 5.5, medium) started: recipe.py, rules.py, fetch.py, engine.py, `scrape` CLI,
  six recipes, tests.
- Stage 1 delivered by subagent: 380 tests pass (218 → 380). Reviewed rules.py, engine.py, fetch.py, CLI diff,
  six recipes. Recipes faithful to the old scrapers; engine fixes Page Turner dedup and MCA offset loop.
- Review findings sent back (round 2):
  - label rule: `<br>` joined without separator ("Publisher: Foo<br>Website:" missed); suffix match let
    "Publisher website:" match label "Website" (precision bug: would take the publisher's link); dt/dd,
    th/td and nested-span layouts missed. New semantics: label must equal the whole last field; ancestor climb ≤ 3.
  - spec gap (mine): extract pages could not paginate (paginated listing of outside author links). Adding
    `extract.pagination`, valid only with per_page "many".
