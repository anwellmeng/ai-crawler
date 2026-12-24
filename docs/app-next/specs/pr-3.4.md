# PR 3.4 spec: corrections as labels

Source: `docs/HANDOFF-app-next.md` Phase 3 §2 step 4, and `docs/app-next/plan.md` row 3.4. Built on
3.3 (the discovery job, its result card, `WindowAsker`, `save_discovered`). Where this file and the
plan differ, this file wins.

## Goal
After discovery proposes an award (3.3), the user can correct its sample before saving:
- For a row, choose **another link** on that page, or **None of these**.
- For a page where nothing was taken (no match, ambiguous), choose the author's link.

The app treats every answer as a **label**. Rows the user left unchanged count as approved, so they
are labels too. With these labels the app:
1. derives a rule again, with discovery's own derivation;
2. checks the rule against **every** label of the session, the earlier ones included;
3. runs the sample again and shows the revised sample, marking what changed.

If no rule fits the labels, the app says why, names the page that doesn't fit when it can tell, and
offers **Correct again** or **Discard**. It never falls back to a guessed link. Neither the user nor
Claude writes a rule: the user only picks among the links the page offers.

Claude is not asked in a correction, so a correction costs nothing.

Out of scope:
- correcting the structure (which listing or book pages are visited): the user discards and starts
  again from another page (3.3's **Try again**);
- combined awards (3.5);
- sharing (3.6).

## 1. The labels
- A label is `page URL → author URL`, or `page URL → None` ("None of these").
- **Candidates of a page:** the outside links discovery would consider, which are:
  - `eligible_outside(link, info)`, minus site chrome;
  - one entry per URL, preferring the occurrence worded like an author link, as `_classify` does
    today;
  - at most `ASK_MAX_LINKS`.
  - **Factor this out** of `_classify` into `discover.page_candidates(info, chrome_keys) ->
    list[Link]`, with no change in behaviour: the existing discover tests must pass unchanged.
- **Labels can only name a candidate.** `Api.correct_discovery` refuses a page that isn't in the
  session, and an author URL that isn't one of that page's candidates (matched by `page_key`).
  Nothing is added in either case.
- **The session's labels** (kept in memory with the discovery result, keyed by `page_key` of the
  page; the newest answer for a page wins):
  - every answer the user gave to discovery's extract question in 3.3, and a Claude proposal the
    user confirmed (it is then the user's answer). A Claude answer the user never saw doesn't count.
  - every correction;
  - every sample row shown when the user pressed **Check my corrections** and left unchanged: a
    positive label for that row's link.
- A label is never dropped silently. A label whose page can't be loaded during a check stays in the
  session and is listed as "not checked this time" (§2).

## 2. Re-deriving: `discover.relabel()`
`async def relabel(recipe: dict, labels: dict[str, str | None], fetchers, *, sample: int,
progress) -> Relabel`, in `discover.py`. It writes nothing to disk and nothing to the database.

### `per_page: "one"` recipes (detail pages)
1. **Load the labelled pages** through a `CachingFetcher` with a `FetchBudget` of 120.
   - The fetcher kind is the recipe's `fetcher`, from `make_fetchers`, as 3.3 does.
   - A page that fails to load goes to `unchecked`.
   - Running out of budget stops with the reason "too many pages to check".
2. **Chrome:**
   - `sample_chrome(loaded infos)`, plus the recipe's current `exclude_urls`;
   - **minus every positively labelled link**: the user said it is the author's, so it is never
     treated as chrome.
3. **Candidates per page** (`page_candidates`), then the labelled candidate lists:
   - a positive page gets `[that link]`;
   - a "None" page gets `[]`.
   - A positive label whose link is no longer on the page (the page changed) goes to `conflicts`
     with "the link you chose is no longer on this page", and the check stops (step 5).
4. **Enough to go on:** at least 2 positively labelled pages loaded. Otherwise stop: "Choose the
   author's website on at least two pages."
5. **Derive:** `derive_extract(infos, labelled_cands, chrome_urls, award, multi=<any loaded page has
   two or more candidate sites>, labelled=True)`.
   - This is the same derivation 3.3's labels use, so the rule selects exactly the labelled link on
     every positive page and nothing on every "None" page.
   - `None` means **stop**. Explain it with a leave-one-out pass, capped at 20 labelled pages: for
     each labelled page, derive without it. If that succeeds, name the page as a conflict: "Your
     choice on <page> doesn't fit your other choices". If no single page explains it, the reason is
     "No rule picks exactly the links you chose; check the pages below or discard."
6. **The corrected recipe:**
   - the old recipe with only `extract.rule` replaced;
   - everything else kept (`skip_publishers` included);
   - `discovery` dropped;
   - validated with `load_recipe`.
7. **Revised sample:** `run_recipe(recipe, cache, sample=sample)`, with the same `sample` 3.3 uses.
8. **Check the sample against the labels:** for every labelled page the sample visited:
   - **Blocking conflict:** a positive page without a row for its labelled site, or a "None" page
     with a row. The derivation rules this out, so it means the page changed between loads, or the
     engine treated the page differently from the check. Report it as a conflict with the page and
     what happened; the result is not ready.
   - **Warning, not blocking:** a positive link dropped by the engine's publisher filter
     (`result.publishers`). It costs one author (recall), never precision. The warning: "The
     publisher filter leaves out the link you chose on <page>; that author won't be collected."
9. Return `Relabel`:
   - `recipe` (or None);
   - `rule` in plain words (`_describe_rule`), `confidence`, `evidence`;
   - `sample` (`RunResult`);
   - `conflicts` (`[{page, problem}]`), `unchecked` (`[page]`), `warnings`, `reason` (when stopped).
   - `ready` = a recipe, no blocking conflict, and at least one row.

**Confidence:** a `url` rule with `exclude_urls` (the last resort in `derive_extract(labelled=True)`)
is `low`. The window then says: "Weak rule: it takes the only outside link on each page; pages with
more than one are skipped." That is the engine's ambiguity rule, so it never guesses.

### `per_page: "many"` recipes (a listing holds the author links)
- The user can mark a row **Not an author website** (a negative label on that link). The other
  rows of the listings shown count as approved.
- `derive_many` gains two optional parameters, `keep: set[str]` and `reject: set[str]` (page keys).
  - When either is given, a rule must select **every** `keep` link and **none** of the `reject`
    links on every page, and at most `RULE_STRAY` share of other links.
  - Without them, its behaviour is unchanged.
- The group is `best_outside_group` of each listing page, with chrome and rejected links removed.
- Steps 1, 6, 7, 8 and 9 as above. A rejected link that comes back in the revised sample is a
  blocking conflict.
- No rule → stop, with the reason. There is no leave-one-out pass here.

### Never
- **Never `first_external`**, never a selector or URL from the user or Claude, never a rule that
  wasn't verified on the labelled pages.
- **Engine filters keep applying unchanged:** award-site links dropped, `BLOCKED_DOMAINS`,
  `page_key` dedup, ambiguity.

## 3. The job and the API
- **A correction check is a job:** the one-job-at-a-time slot with runs, collections and
  discoveries. It waits for the app's browser like 3.3's discovery. It is the same `Discoverer`
  with a second entry point, `check(token, labels)`, or a small sibling class, whichever is
  simpler.
- **`Api.correct_discovery(token, labels)`:**
  - `token` is the current discovery result's token (3.3). `labels` is `{page_url: author_url |
    null}`, the user's answers from the result card, unchanged rows included.
  - It validates every label (§1) before anything starts; one bad label refuses the whole call.
  - It merges the labels into the session and starts the check.
  - The snapshot shows progress ("Loading the pages you labelled…", "Trying the corrected rule on
    a sample…").
- **At the end:**
  - the result gets a **new token**, and the old one is refused;
  - `snapshot()` gives the revised result in 3.3's shape (findings, sample, `recipe_ready`), plus:
    - `rule`, `confidence`;
    - `changes`: for each sample page, `new`, `changed` (old → new author), `removed` or
      `unchanged`, compared with the previous sample;
    - `conflicts`, `unchecked`, `warnings`, `reason`;
    - `labels_used` (count);
  - `findings` gains one entry: step `correction`, choice "the author link is selected by …",
    evidence "checked on N labelled pages (P with the author's website, Q with none)".
- **Stop** during a check keeps the previous result and its token, with its labels as before the
  check.
- `save_discovered(token)` (3.3) saves the corrected recipe when `recipe_ready`. Nothing else
  changes in saving. The award file holds no labels (3.6 shares it).
- **Candidates for the window:**
  - 3.3's discovery result, and every check result, carry `pages`: one entry per extract page the
    sample visited (row sources, `no_match`, `ambiguous`), at most 30. Each entry gives `{page,
    title, current: author URL or null, links: [{url, text, label, context}]}` (candidates from
    `page_candidates`).
  - **Where they are computed:** `discover.Discovery` gains `pages`. `_attempt` fills it right after
    its sample run, from its own `CachingFetcher`; the sample run fetched these pages through it, so
    this costs no extra fetch. `relabel` fills `Relabel.pages` the same way.
- **Tokens, as 3.3 built them:**
  - 3.3 gives a token only to a ready result.
  - 3.4 gives one to **every result that has a recipe**, so a sample with no row can still be
    corrected from its "nothing taken" pages.
  - `save_discovered` keeps refusing a result that isn't ready.

## 4. Window
- **The result card's sample table gains a Correct control per row** (`one` recipes):
  - It opens the page's candidates as radio buttons: URL, link text, label, and a line of context.
    The current link is chosen; **None of these** is last.
  - A changed row is marked "Corrected".
  - Pages with no row (no match, ambiguous) are listed under "Pages where nothing was taken", with
    the same control.
- **For `many` recipes:** a check box **Not an author website** per row.
- **Check my corrections** is enabled once something changed. It sends every row's answer (changed
  or not). While the check runs, the card shows its progress and **Stop**.
- **Revised result:**
  - the rule in plain words and its confidence (with the weak-rule line when low);
  - the sample with change marks (New, Changed from …, Removed);
  - the warnings;
  - **Approve and save** / **Correct again** / **Discard**.
- **When stopped:** the reason, the conflicting pages (each with the user's choice), the pages not
  checked this time, then **Correct again** / **Discard**. **Correct again** returns to the previous
  sample with the user's answers still chosen.
- **Text:** every page title, link text, label, context and URL goes on the page with
  `textContent`. URLs are shown as plain text, not links.

## 5. Tests
Offline, with `FakeFetcher` and fake award sites in `tests/sites.py`. Add sites where discovery's
first pick is wrong on some pages. **No Claude request in any correction test**: the fake client
counts calls, and the count stays 0.

**`page_candidates`:** the factored-out function gives what `_classify` used; the existing discover
tests pass unchanged.

**`relabel`, one:**
- **A correction fixes a wrong pick:**
  - the user labels the right link on 2 pages and leaves the others unchanged;
  - the new rule selects the labelled links and still matches every unchanged row;
  - the revised sample shows the corrected rows.
- **Earlier matches are kept:** a site where a rule fitting only the corrected pages would break an
  unchanged row. The check never returns that rule: it returns one that fits all labels, or stops.
- **None of these** on a page: the new rule selects nothing there, and the sample has no row for it.
- **Conflicting labels:** the stop reason names the page that doesn't fit (leave-one-out).
- **Fewer than 2 positive pages** → stop with its reason.
- **Labels accumulate across rounds:** round 2 still satisfies round 1's labels.
- **Pages that can't be checked:**
  - an unloadable labelled page is listed as unchecked, and the check goes on with 2 or more
    positives;
  - with fewer, it stops.
- **A positive link removed by the publisher filter** gives a warning and leaves the result ready.
- **A page that changes between the check and the sample run** gives a blocking conflict.
- **The positive is never chrome:** a labelled link on every sample page (which would count as
  chrome) is still selected.

**`relabel`, many:**
- A rejected row is gone from the revised sample, and every kept row stays.
- When no rule can drop it, the check stops with a reason.
- `derive_many` without `keep`/`reject` is unchanged (the existing tests).

**API:**
- A label naming a URL that isn't a candidate is refused, and nothing starts.
- A page not in the session is refused.
- A stale token is refused after a check.
- Stop keeps the previous result and token.
- One job at a time.
- Approve after a check saves the corrected rule, and the saved file has no labels.

**UI harness:**
- correcting a row and pressing **Check my corrections** shows the revised sample with its marks;
- **None of these**;
- a stop shows the reason and the conflicting page;
- **Correct again** keeps the answers;
- a candidate link text holding HTML is shown as text.

**Mutation checks (run, report, revert):**
- the check ignores unchanged rows (only corrections are labels);
- a non-candidate URL is accepted;
- a "None" label is ignored;
- a positive link is left in chrome.

Each one must make a test fail.
