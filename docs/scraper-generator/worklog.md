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
- Round 2 delivered: label rule now "whole last field" + separators + ancestor climb (≤3), extract pagination
  (per_page "many" only), one shared `_walk` for layers and extract. 409 tests pass. Orchestrator spot-checked
  9 label layouts (incl. dt/dd and th/td with a second "Publisher" row, a label far above unrelated text): all correct.
  Known nit, left: with query pagination a failed first extract page can be counted in both `failed` and `no_match`.
- Stage 1 committed.
- Stage 2 delivered: discover.py (1264 lines), tests/sites.py, 92 new tests; 501 pass.
- Stage 2 review (orchestrator ran adversarial fake sites, scratch script):
  - PRECISION: pages whose only outside link is the publisher's produced a recipe exporting publishers
    (link_text "publisher's website" at high confidence; css on p.imprint). Fix sent: accept without Claude only
    on telling signals (AUTHOR_LINK_WORDS text/label, author-ish class hints); NON_AUTHOR_WORDS never used;
    otherwise Unsettled("extract") for stage 3. first_external removed from discovery; labelled last resort is
    `url` + exclude_urls so the engine's ambiguity check protects unseen pages.
  - RECALL: an author with several books among the samples had their link treated as chrome. New chrome rule:
    ≥2 samples and in a chrome region wherever seen, or on all samples.
- Stage 2 round 2: 512 tests pass; adversarial script now gives Unsettled for publisher-only and unlabelled
  byline sites, and a correct label recipe for the repeated-author site. CLI report checked by hand. Committed.
- Stage 3 delivered (discover_llm.py, asker seam in discover.py, CLI --no-llm): 565 → 566 tests after one review
  fix (labelled `url` last resort reported "low", caution line in the CLI). Orchestrator ran discover end to end
  on the byline site with a fake Claude: css rule p.byline derived from labels, verified on 5/5 samples, exact
  authors; request shape checked (opus-5-5, server-side fallback beta, fallbacks "default", effort high,
  json_schema, no thinking/sampling). Committed. For stage 4: the no-key note says "label the links yourself",
  which has no mechanism — reword to "write the recipe by hand".
- Stage 4 (docs) subagent hit the 5-hour usage limit partway (reset 09:30 UTC); session worker restarted.
  On resume (10:51 UTC): CLAUDE.md, README, ROADMAP and the pipeline wording fix were done; the
  new-award-scraper skill was not. Resumed the same subagent to finish it and re-verify doc claims.
- Stage 4 finished after resume: skill rewritten (discover --report-only first; script fallback; arun and offset
  examples fixed), doc claims re-verified (make_fetcher patch target, --sample wording, browser fallback wording).
  Orchestrator checked README diff, the skill, and claims (budget 80, six hand-written notes). 566 tests pass.
  Committed.
- Final branch check: 34 files vs main, no data/.env/old-scraper changes, help runs without creating files, all six recipes load, 566 tests pass. Work complete pending the user's open questions.
- 19:48 UTC: user answered open question 2 — retire the six old scrapers. Subagent removing them and fixing
  references; last commit containing them is be5a71d. The live `scrape bookfest --sample 5` check is left for the
  user's Mac (cloud can't reach award sites).
- Retire done. The six script deletions landed in 22e2e95 (staged when that handoff commit was made, so its
  message undersells it); the reference fixes are in the next commit. Orchestrator reviewed the diff, checked the
  `git show be5a71d:...` restore hint for all six names, loaded all six recipes, removed a stray blank line in
  CLAUDE.md's command block. Left the skill's `{site_name}_crawl.py` naming for future standalone scripts as is.
  566 tests pass.
- 20:10 UTC: user answered open question 1 — discovery fallback uses Sonnet 5.5. Subagent changed
  `DISCOVER_LLM_MODEL`, the six test expectations, README, CLAUDE.md and an as-built line in design-stage3.md.
  Orchestrator checked the Claude API reference: Sonnet 5.5 runs adaptive thinking when `thinking` is omitted,
  takes effort "high" and `fallbacks="default"` with the same beta, so the request is unchanged. 566 tests pass.
  Still open: how to do live checks (question 3); the bookfest sample and a discover run wait for the user's Mac.

## 2026-12-16 — first live run (local machine)

- `scrape bookfest --sample 15`: 11 author URLs, 4 pages without one, 0 failed.
- `discover https://store.momschoiceawards.com/category/6 --report-only`: first run crawled the site menu instead
  of the products. Fixed: menu-like groups deferred, duplicate outside links keep the author-worded one, recipe
  name skips `store.`/`news.`. Second run: products and pagination found, label "website", no Claude call.
- Open: MCA's "Website" field is often a publisher's product page (also true of the hand-written recipe).

- Added `extract.skip_publishers` (on for `mca_store`): live `--sample 200` gave 117 author URLs and dropped 25
  publisher or shop links. The "Publisher/Creator" link is not a usable signal (it matches many authors' own sites).
  Known misses: a publisher seen for one author with a plain URL (e.g. boystownpress.org, apa.org).
