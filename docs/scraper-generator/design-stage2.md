# Stage 2 — DOM-first discovery (`discover.py` + `discover` CLI)

Read design.md first (recipe format, engine, fetchers). Discovery turns one URL into a recipe by reading
the DOM. No LLM in this stage: when the DOM doesn't settle a decision, discovery says so and writes nothing
(stage 3 will add a Claude fallback at exactly those points — keep them as explicit, named "unsettled" results).

Precision over recall everywhere: a decision is accepted only when it's verified on fetched pages.

## API

```python
@dataclass
class Finding:            # one decision, for the report and recipe["discovery"]["findings"]
    step: str             # "fetcher" | "seeds" | "pagination" | "layer 1" | "extract" | ...
    choice: str           # human-readable, e.g. 'follow links matching ^/book/[^/]+/?$ (24 on page)'
    evidence: str         # why, e.g. "5/5 sampled pages have exactly one outside link: 'Author's Website'"
    confidence: str       # "high" | "medium" | "low"

@dataclass
class Unsettled:          # a decision the DOM could not make (stage 3 hands these to Claude)
    step: str
    question: str         # e.g. "Which link on these detail pages is the author's website?"
    candidates: list[dict]  # concrete options with evidence (rules, sample URLs/texts)
    page_urls: list[str]  # pages the question is about

@dataclass
class Discovery:
    recipe: dict | None   # validated recipe dict (load_recipe passes), or None
    findings: list[Finding]
    unsettled: list[Unsettled]
    sample: RunResult | None   # engine run with sample=N on the proposed recipe

async def discover(url: str, fetchers: dict[str, Fetcher], *, name: str | None = None,
                   max_samples: int = 5, max_fetches: int = 80, progress=print) -> Discovery
```
`fetchers` has "requests" and optionally "browser" (tests inject fakes). All fetches go through a
`CachingFetcher` wrapper (each URL fetched once; failures cached too) that also counts fetches; exceeding
`max_fetches` stops discovery with an Unsettled("budget", ...). The sample run reuses the cache.

## Page model
`parse_page(page) -> PageInfo` with `links: list[Link]`; `Link(url, text, wraps_img, signature, in_chrome_region, internal)`.
- url: normalised exactly as the engine/rules do (reuse rules.py helpers — do not reimplement normalisation).
- internal: on the award site (reuse the engine's award-site test).
- signature: CSS-ish path of the anchor's 3 nearest element ancestors, `tag.class1.class2` (classes sorted; drop
  classes containing digits, e.g. `post-123`), joined with " > ", ending in " > a". Must be usable as a CSS selector
  (escape/omit odd class names) because rule derivation may emit it.
- in_chrome_region: anchor is inside `nav`, `header`, `footer`, `aside`, or an element with role=navigation.

## Algorithm

1. **Fetcher.** Fetch the URL with "requests". If the page has < 10 anchors, or < 200 chars of body text, or the
   body is mostly an empty mount point (`<div id="root|app|__next">` with no anchors) — and a "browser" fetcher was
   given — fetch with "browser"; use "browser" if it yields at least twice the anchors (and ≥ 10). Finding records which.
   If requests itself fails (FetchError) and a browser is available, try the browser.

2. **Pagination** of a listing page (run on every page considered as a listing; exclude pagination links from
   item groups). In order, first verified wins:
   a. internal link == page URL (one trailing slash) + `page/2/` → `{"type":"path","template":"{url}page/{n}/"}`
   b. internal link == page URL with one query param set to 2 among `page`, `paged`, `pg`, `p` →
      query, start 1, step 1, first_bare true
   c. internal link == page URL with `offset` or `start` set to N > 0 → query param, start 0, step N, first_bare true
      (keep other params from that link, e.g. `limit`, in `extra`)
   d. anchor `a[rel~=next]` → `{"type":"next","rule":{"type":"css","selector":"a[rel~=next]"}}`
   e. anchor text (normalised like link_text) in {"next", "next page", "older posts", "older entries", "›", "»",
      "next ›", "next »"} → next with that link_text
   Verify a–c by fetching page 2 and checking it has item-group links (same URL template) not on page 1;
   if it doesn't → confidence low and still record; d/e verified the same way.

3. **Item groups** on a candidate listing page: internal links (excluding pagination links and the page itself)
   grouped by `(signature, url_template)`, where url_template = path with digit runs → `{n}` and the last non-empty
   segment → `*`. Keep groups with ≥ 3 distinct URLs. Rank: groups not in chrome regions first, then by size.
   Try at most the top 3; the first that classifies (step 4/5) wins.

4. **Outside links directly on the page** (author links on the listing itself, per_page "many"): external links,
   not blocked (`is_blocked_url`), not award site, grouped by signature; a group of ≥ 3 distinct sites outside chrome
   regions, larger than any other external group, means "author links are here". Check this BEFORE item groups —
   a listing of outside links is a one-layer site. Run pagination detection (step 2) on that page too; a verified
   result goes in `extract.pagination` (valid only with per_page "many"; verification = page 2 has new author links).

5. **Classify sampled pages.** For a group, sample up to `max_samples` members spread across the group (first, last,
   evenly between). Fetch them. Then:
   - **Detail pages** if for ≥ 80% of samples (and at least 3 samples, or all if fewer members): the external links,
     minus blocked, minus award site, minus links whose page_key appears on ≥ 2 samples (site chrome: sponsors,
     the award's own socials), cover exactly ONE distinct `utils.site()`. That link is the sample's "author link".
     Samples with zero candidates are allowed (books without a website) as long as ≥ 60% of all samples have one.
     Any sample with ≥ 2 distinct candidate sites → the DOM cannot know WHICH link is the author's (a css rule
     that picks exactly one link per page may pick the publisher every time). Accept only a `link_text` or `label`
     rule whose normalised text/label is in AUTHOR_LINK_WORDS (a module constant: "author's website",
     "author website", "author's site", "author site", "visit the author", "visit author's website",
     "official website", "website", "web site", "author", "author's homepage", "homepage") and that picks exactly
     one link on every sample that has candidates — confidence medium. Otherwise Unsettled("extract", ...) listing,
     per sample page, every candidate link (url, anchor text, label_field, signature). Never pick by position or
     by css alone in this case.
   - **Listing pages** if the samples each have their own item group (step 3) with the same url_template across
     samples → another layer; recurse (follow rule for this level, then classify the deeper group).
     Max 3 layers below the seeds.
   - Otherwise this group doesn't classify; try the next group. If none classify → Unsettled("structure", ...)
     with the top groups as candidates.

6. **Rule derivation for the extract (author link on detail pages).** Try in order; accept the first rule that, run
   through `rules.py` + the engine's extract filtering, selects exactly the author link on EVERY sample that has
   one, and nothing on samples that have none:
   1. `link_text` exact — all author links share one normalised anchor text that isn't the URL itself
      (e.g. "author's website", "visit website"). confidence high
   2. `label` — all author links share a preceding label (e.g. "Website", "Author"). The label rule matches only
      when the label equals the WHOLE last text field before the link (see design.md), so derive the label from that
      field as rules.py sees it — reuse its helper rather than re-reading the DOM. confidence high
   3. `css` with the shared signature. confidence medium
   4. `first_external` with `exclude_urls` = the chrome external links found in step 5. confidence low
   None passes → Unsettled("extract", ...).
   For the per_page "many" case (step 4) derive the same way, but "selects exactly" means: selects ≥ 90% of the
   group's links and at most 10% other links on the page; prefer `wraps_img`/`css`/`link_text` (in that order)
   over `url`; scope with the group's nearest common ancestor selector if needed.

7. **Rule derivation for follow (item group → next level).** Try in order, accept the first that on the listing page
   selects ≥ 90% of the group's URLs and at most 10% other URLs:
   `url` with `url_regex` from the template (`^https?://(www\.)?HOST` + escaped literal path prefix + `[^/]+/?$`,
   digits → `\d+`); `wraps_img`; `css` with the signature; `link_text` (shared text like "see more").

8. **Seeds.** Default `{"urls": [url]}`. Then, if the URL path has a year Y (a `19xx|20xx` run, 2000 ≤ Y ≤ this year + 1,
   as a whole segment or inside one, e.g. `books-spring-2024`, `2023-award-winners`):
   - template = URL with that year → `{year}`;
   - years from sibling links on the page that match the template exactly with another year; else probe Y-1, Y-2, ...
     (stop at the first failure or first page whose item-group template / author-link pattern differs; max 10
     probes) and Y+1 once;
   - range = [max, min] (descending). Finding lists the years and how they were found.
   Same for an ordinal (`\d+(st|nd|rd|th)` inside a segment, e.g. `19th-annual-finalists`) with `"format":"ordinal"`.
   Only one var is detected; multi-var templates (year × season) are left for the user to edit — report it if the
   sibling links show a second varying token.

9. **Verify.** Build the recipe dict, `load_recipe` it (must pass), run the engine with `sample=max_samples`
   through the caching fetcher. If the sample produced 0 rows → recipe stays in the Discovery but an extra
   Finding with confidence low says so, and the CLI treats it as failure.

10. **Name.** `--name` or derived from host: drop `www.`, take the first label, non-alnum → `_`.

## CLI
`python3 -m author_crawler discover URL [--name NAME] [--output PATH] [--report-only] [--force] [--samples N] [--browser|--no-browser]`
- Prints a short report: each Finding (step, choice, confidence, evidence) and each Unsettled question with its
  candidates; then the sample rows (first 10) and sample stats; then where the recipe was written and the command to
  run it (`python3 -m author_crawler scrape NAME`).
- Writes `RECIPES_DIR/<name>.json` (or --output) with a `discovery` section: seed url, date (ISO), fetcher, findings,
  sample stats (rows, pages fetched/failed, ambiguous), `"llm_used": false`.
  Refuses to overwrite an existing file without --force (exit 1, message).
- `--report-only`: never writes.
- Exit 0 when a recipe was written (or would be, with --report-only) and the sample has ≥ 1 row; else 1.
- Browser: default is to create a BrowserFetcher lazily only if step 1 needs it (`--no-browser` disables,
  `--browser` forces "browser" for everything). No DB, no API key.

## Tests (`tests/unit/test_discover.py`) — no network
Build fake sites (dict url → html) with realistic chrome: a `<header><nav>` menu (About, Enter, Contact, Winners),
a footer with sponsor links and the award's own Facebook/Instagram, a newsletter signup link. For each shape, assert
that `discover()` returns a recipe that, run through the engine on the same fake site (full run, not sample),
yields EXACTLY the expected author URLs, and the expected rule types:
- (a) listing with `/page/N/` pagination → detail pages with "Author's Website" link → link_text extract
- (b) listing with `?offset=` pagination that repeats the last page → detail with `<strong>Website:</strong> <a>` → label
- (c) year page (`/2024-award-winners`) linking to sibling years → category pages → winner pages (3 levels) with
      year template detected; winner pages whose only distinguishing feature is the outside link → first_external
      or css (whichever the algorithm picks; assert precision: exact author set)
- (d) one-layer: finalists page with author links as image cards (`<a href=outside><img></a>`) → per_page many
- (e) a book whose detail page has no outside link → no row, not a failure
- (f) detail pages each with TWO outside links (author site + publisher) and no distinguishing text/label/signature →
      Unsettled("extract"), recipe None; nothing guessed
- (g) a homepage with no item group → Unsettled("structure"), recipe None
- (h) JS shell from "requests" + full page from "browser" → fetcher "browser"
- (i) fetch budget exceeded → Unsettled("budget")
- caching: no URL fetched twice during discover + sample.
- CLI: writes the recipe file, refuses overwrite without --force, --report-only writes nothing, exit codes.
Plus focused unit tests for signature building, url_template, pagination detection a–e, year detection.

## As built (deviations and additions)

Implemented in `scrapers/discover.py`; fake sites in `tests/sites.py`. Where the spec was ambiguous the more conservative
reading was taken. Differences:

- **Unsettled steps**: "structure", "extract", "budget" as specified, plus "fetch" (start page unfetchable) and
  "recipe" (a proposed recipe failed `load_recipe`; a bug, reported instead of crashing). Candidate dict shapes
  (`kind` key): `page_links` (extract: `page`, `links[{url,text,label,signature}]`, one per sampled page), `group`
  (structure: `signature, template, size, in_chrome, examples, reason`), `budget` (`fetched, max_fetches`), `error` (`reason`).
- **Conflicting evidence stops discovery**: if sampled pages look like detail pages (one outside link each) AND hold a
  new list of internal item links, the result is Unsettled("structure") instead of choosing.
- **Many-case guard**: an outside-link group on a listing page is "author links" only after a chrome probe (up to two
  nav pages are fetched; outside links found there are chrome), and a strictly larger internal item group wins over it.
  For sampled pages (category pages of author links) the bar is 5 distinct sites, not 3, because a detail page may
  legitimately list three outside links.
- **Sample-level chrome**: besides outside links on >= 2 samples, internal links on the parent page or on >= 2 samples
  are not counted as "deeper items" (nav menus built from plain `div`s).
- **`header`/`footer` inside an `article`** are not chrome regions (article headers hold the title link).
- **url_template** keeps the last segment and appends the parameter names when the URL has a query
  (`/product?id`), otherwise `/product?id=5` and `/about` would share `/*`.
- **Offset pagination with extra params** (`limit=100`) sets `first_bare: false`, so page 0 is also asked with the
  extras (`offset=0&limit=100`); the bare URL may use a different default page size.
- **Arrow-only "next" links** (`›`, `»`) become a `css` rule on the link's signature, never `link_text` (their
  normalised text is empty and would match every image link). The `next` rule is also run on page 2 and must not lead back.
- **Years that are not consecutive** (sibling links 2024, 2022) are written as `{"values": [...]}`, not a range.
  The extreme sibling years are fetched and shape-checked; one that fails is dropped. Ordinal var name: `edition`.
- **Follow/many rules** also try the `scope` of the group's lowest classed common ancestor, and a variant with
  the chrome links in `exclude_urls`.
- **Findings**: steps used are "fetcher", "layer N", "layer N pagination", "extract", "extract pagination",
  "seeds", "verify".
- **0-row sample**: the CLI does not write a recipe that found nothing (it exits 1); the Discovery still holds it.
- **engine.ordinal** is now public (`_ordinal` kept as an alias); tested in test_engine.py.
- **CLI**: `--report-only` never writes, even over an existing file; the overwrite check happens before any fetch.

### As built, round 2 (precision and chrome)

- **One outside link per page does not say whose it is.** `derive_extract` (public) accepts, without asking:
  a `link_text` or `label` rule whose normalised value is in `AUTHOR_LINK_WORDS` (high; medium when pages also
  link to other sites), and, single-candidate pages only, a `css` rule whose signature contains one of
  `AUTHOR_CLASS_HINTS` ("author", "byline", "website", "homepage"; medium). A feature (text, label, signature)
  containing a `NON_AUTHOR_WORDS` word ("publisher", "press", "imprint", "buy", ...) is never used. Anything else is
  `Unsettled("extract")`, no recipe. `first_external` is no longer produced by discovery (the engine keeps the type).
- **`Unsettled("extract")` candidates** now carry `"single": true|false` on every `page_links` entry: true when each
  sampled page has exactly one outside candidate site, false when some page has two or more.
- **`derive_extract(..., labelled=True)`** is for stage 3: `cands` are exactly the links Claude labelled as the
  author's. Any link_text/label/css rule that selects exactly them is accepted (the NON_AUTHOR filter still applies),
  and the last resort is `{"type": "url", "exclude_urls": chrome}` (low), so the engine skips pages that grow a second site.
- **Chrome among samples** (`sample_chrome`): an outside link is chrome only if it is on >= 2 samples and in a chrome
  region on every one, or on ALL samples (>= 3 samples). An author with several sampled books, or a publisher on two
  of five pages in the main content, stays a candidate; a sponsor block in the main content of every page is still chrome.
  (The page-level chrome probe for author-link listings is unchanged.)

### As built, round 3 (live run on a shop-like site)

- **Site menus without `nav`/`header`/`aside`**: a group is menu-like when `LISTING_SHARE` of its sampled members (>= 3 fetched) link to `RULE_COVER` of the group again. Menu-like groups are tried only after the other groups and the "many" case fail; at most 3 other groups are tried out of the first 6.
- **The same outside URL twice on a page**: the occurrence whose label or text is in `AUTHOR_LINK_WORDS` is kept, else the first.
- **`derive_name`** skips a leading `store`, `shop`, `news`, `blog` or `awards` label when at least two labels follow.
