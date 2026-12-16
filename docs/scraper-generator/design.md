# Award-site scraper generator — design (Approach A, DOM-first)

Goal: give the app an award-site URL; it works out the site's structure from the DOM,
writes a JSON *recipe*, and one shared *engine* runs any recipe to produce the input CSV
(`author_website_url,source_url`) that `python3 -m author_crawler ingest` reads.
Claude is called only when DOM signals don't settle a decision (stage 3).

Project rule that drives every trade-off: **a wrong URL is worse than a missed one**
(outreach goes out in bulk). Prefer precision: skip ambiguous pages, never guess.

## Files (new)

- `src/author_crawler/scrapers/recipe.py`  — dataclasses + strict load/validate/save
- `src/author_crawler/scrapers/rules.py`   — pure link-selection rules over HTML
- `src/author_crawler/scrapers/fetch.py`   — async fetchers (requests, browser) + per-host politeness
- `src/author_crawler/scrapers/engine.py`  — runs a recipe → rows → CSV; sample/dry-run mode
- `src/author_crawler/scrapers/discover.py` — (stage 2) DOM structure inference → recipe
- `src/author_crawler/scrapers/discover_llm.py` — (stage 3) Claude fallback
- `recipes/*.json` at the repo root (committed; `config.RECIPES_DIR = PROJECT_ROOT / "recipes"`)
- CLI subcommands in `pipeline.py`: `scrape` (stage 1), `discover` (stage 2)
- Tests in `tests/unit/test_recipe.py`, `test_rules.py`, `test_engine.py`, `test_discover.py`

The six old `*_crawl.py` scrapers were retired after this was built; restore from git with `git show be5a71d:src/author_crawler/scrapers/<name>_crawl.py`.

## Recipe format (JSON)

```json
{
  "name": "bookfest",
  "site": "https://www.thebookfest.com",
  "fetcher": "requests",            // "requests" | "browser"
  "concurrency": 5,                 // optional, default 5
  "delay": 0.0,                     // optional, seconds between requests to the same host
  "seeds": { ... },
  "layers": [ { "pagination": {...}, "follow": RULE | [RULE, ...] }, ... ],
  "extract": { "per_page": "one" | "many", "rule": RULE | [RULE, ...] },
  "discovery": { ... }              // optional free-form notes written by `discover`; engine ignores it
}
```

### seeds (exactly one form)
- `{"urls": ["https://...", ...]}`
- `{"template": "https://x.com/books-{season}-{year}/", "vars": {"year": {"range": [2026, 2020]}, "season": {"values": ["spring", "fall"]}}}`
  - `range` is inclusive and may count down or up; optional `"format": "ordinal"` renders 19 → "19th" (11/12/13 → th).
  - Every `{name}` in the template must have a var and vice versa. Cartesian product, var order as in template.
  - CLI `--start-year/--end-year` override a var named `year` (both required together).
- `{"input": true}` — URLs come from column 0 of the CSV given by `scrape --input FILE` (header row skipped
  if its first cell isn't an http(s) URL). Missing `--input` → clear error.

### layers
Ordered list, may be empty. Layer i's pages are fetched; `follow` selects the URLs that become layer i+1's pages
(or the extract pages after the last layer). Seeds are layer 0's pages; with no layers, `extract` runs on seed pages.
`follow` links are always restricted to the award site (same site as `site`, subdomains allowed, see "award site").

### pagination (per layer; default `{"type": "none"}`), applied to every page of that layer
- `{"type": "none"}`
- `{"type": "path", "template": "{url}page/{n}/"}` — `{url}` is the page URL with exactly one trailing slash; n = 2, 3, ...
- `{"type": "query", "param": "offset", "start": 0, "step": 100, "extra": {"limit": "100"}, "first_bare": false}` —
  page k (k = 0, 1, 2, ...) is the URL with `param=start+k*step` and the `extra` params set (existing query params kept,
  same-named ones replaced). With `"first_bare": true`, page 0 is the URL unchanged. `?page=N` sites: start 1, step 1,
  first_bare true. `param` is required; defaults: start 1, step 1, extra {}, first_bare false.
- `{"type": "next", "rule": RULE}` — follow the single link selected by RULE (e.g. link_text "next", or css "a[rel=next]").
Stop conditions (all types): fetch fails / HTTP >= 400; the page yields **no new** follow/extract links
(protects against sites that repeat the last page — a known bug in the retired scripts); `max_pages` (layer key, default 200).

### RULE — selects anchors on a page. Common keys on every rule:
- `"type"` (required) — one of below
- `"scope"`: CSS selector; only anchors inside matching elements count (optional)
- `"url_regex"`: keep only absolute URLs matching (re.search) (optional)
- `"exclude_regex"`: drop absolute URLs matching (optional)
- `"exclude_urls"`: list of URLs to drop, compared by `utils.page_key` (optional; discover puts site chrome here)

Types:
- `link_text`: `{"text": "author's website", "match": "exact"|"contains"}` — compare normalised anchor text
  (casefold, whitespace collapsed, curly quotes → straight, strip trailing ":" and surrounding punctuation/arrows).
- `label`: `{"label": "Website"}` — the label must be the **whole last field** before the anchor. The text before the
  anchor (siblings, nearest first, stopping at a sibling that is or contains another anchor) is split into fields at
  line breaks (`<br>`, block-level elements: p div li dt dd tr td th h1-h6 section article ul ol dl table; inline tags
  count as nothing) and at `|` `•` `·` `;`. The last non-empty field, normalised like `link_text` (casefold, curly
  quotes, edge colon/punctuation stripped), must EQUAL the normalised label. So "Publisher: Foo<br>Website: " matches
  "Website", "Publisher website:" does not (use label "Publisher website" for that), nor does "Co-Author:" match
  "Author". If only whitespace precedes the anchor in its parent, the search climbs to the parent and reads what
  precedes that element, up to 3 levels, but never past another anchor. Covers `<p>Author: <a>`,
  `<strong>Website:</strong> <a>`, `<dt>Website</dt><dd><a>`, `<th>Website</th><td><a>`, `<strong>Website:</strong>
  <span><a>` and `<p>Website:</p><p><a>`.
- `css`: `{"selector": "div.pro-details-sku a"}` — matched elements that are `a[href]`, plus `a[href]` inside matches.
- `wraps_img`: anchors that contain an `<img>`.
- `url`: all anchors; use with `url_regex` to select by URL shape.
- `first_external`: (extract only) the first anchor, in document order, pointing off the award site that survives
  the filters below. Weakest rule; discover only uses it as a last resort.
A list of rules means union, preserving document order, deduped.

### Link normalisation & filtering (engine, all rules)
- href → urljoin(page final URL, href); drop empty, `#...`, mailto:, tel:, javascript:, non-http(s), host without a dot.
- Fragments are dropped except route fragments (`utils.clean_url` already does this); apply `clean_url`.
- Dedupe by `utils.page_key`.
- **Extract** results additionally drop: `utils.is_blocked_url(url)`; anything on the award site; and links whose
  URL `page_key` equals the page itself.

### award site
`site` host via `utils.site()`; a URL is "on the award site" if `utils.site(url)` equals it or ends with "." + it,
or the award host ends with "." + url's site (store.momschoiceawards.com vs momschoiceawards.com both count).

### extract.per_page
- `many`: every surviving link is a row (listing pages with author links directly).
- `one`: if surviving links span more than one distinct `utils.site()`, the page is **ambiguous**: no row, counted
  and listed in the report. Exactly one → one row. (Several links on the same site → first one.)

### extract.skip_publishers (optional; only with `per_page: "one"`)
`"skip_publishers": {"authors": "<CSS selector>"}` for sites whose "Website" field is often the publisher's page.
The selector picks the elements of an extract page whose text is an author name (several may match). No extra fetches
and no Claude calls; a recipe without the key behaves as before. After all extract pages are fetched and before
de-duplication, each (link, page) is judged in this order (`scrapers/publishers.py`):
1. **Keep** if an author name is in the link's hostname (minus `www.` and the last label). Names are NFKD/ASCII,
   lowercase, degrees and titles removed; a match is a word of 4+ characters that is not generic (book, press,
   publishing, story, ...), or first+last name joined (initials left out; not if both are generic).
2. **Drop** if that hostname is linked from pages with two or more different sets of author names in this run
   (pages with no name don't count as a set).
3. **Drop** if a whole path segment is `product`, `products`, `shop`, `store`, `bookstore`, `listing`,
   `bookdetails` or `p`.
4. Otherwise keep.

Drops are listed in `RunResult.publishers` (url, page, reason), in the summary and in the log.

**This is a heuristic.** It cannot prove that an author is self-published. It misses a publisher that is seen for
only one author and has a plain URL, and it drops authors' own shop pages on a domain without their name. It also
drops a shared host such as a link-in-bio service, and an author's own domain without their name if it appears both
on solo and co-authored books. A `--sample` run sees few pages, so rule 2 drops less than in a full run.

## Engine
`async def run_recipe(recipe, fetcher, *, input_urls=None, sample=None, year_range=None, progress=print) -> RunResult`
- `RunResult`: rows `[(author_url, source_page_url)]` deduped by page_key of author_url (first wins), and stats:
  pages fetched / failed (with url + reason), extract pages with no match, ambiguous pages, per-layer counts.
- Layers are processed breadth-first, one layer at a time; within a layer pages are fetched concurrently,
  bounded by recipe concurrency. Pagination of one listing is sequential.
- `sample=N`: only the first seed URL; at most 2 pagination pages per listing; at most N follow links carried into
  each next layer; at most N extract pages. Used for dry runs.
- Progress: one short `print` line per layer ("Layer 1: 12 pages → 340 links") and a summary. No logging framework
  noise on stdout; use `logging.getLogger(__name__)` for detail (goes to logs/pipeline.log via the CLI's config).
- CSV: `write_rows(rows, path)` — header `author_website_url,source_url`, `newline=""`, utf-8, mkdir parents.

## Fetchers (`fetch.py`)
`Page` dataclass: `url` (requested), `final_url`, `status: int|None`, `html: str`.
`class Fetcher(Protocol): async def fetch(self, url) -> Page` (raises `FetchError(reason)` on failure, including HTTP >= 400)
and `async def close()`; usable as `async with`.
- `RequestsFetcher(concurrency, delay)`: `requests.Session`, UA `"Mozilla/5.0 (compatible; author-crawler/1.0)"`,
  timeout 20 s, run in `asyncio.to_thread`, one retry after 2 s on connection error/timeout/5xx/429.
- `BrowserFetcher(concurrency, delay)`: one crawl4ai `AsyncWebCrawler(config=BrowserConfig(verbose=False))`,
  `CrawlerRunConfig(verbose=False, page_timeout=int(CRAWL_PAGE_TIMEOUT*1000))`, returns `result.html`,
  `result.redirected_url or url`. `result.status_code` is the *first hop's* status (any redirect reads 301): treat
  only >= 400 as failure.
- Politeness: per-host minimum interval `delay` (asyncio lock per host) + global semaphore `concurrency`.
- `make_fetcher(kind, concurrency, delay)`.

## CLI (pipeline.py)
`python3 -m author_crawler scrape RECIPE [--output CSV] [--input FILE] [--sample N] [--start-year Y --end-year Y]`
- RECIPE is a path, or a bare name resolved to `RECIPES_DIR/<name>.json`.
- Default output `INPUTS_DIR / f"{recipe.name}_authors.csv"`. With `--sample`, prints the rows instead of writing
  unless `--output` is given.
- Returns 0 on rows, 1 if zero rows or recipe invalid (print the validation error, no traceback).
- Must not need `init_db()` or an API key. Follow the existing argparse/_COMMANDS pattern.

## Validation (`recipe.py`)
`load_recipe(path_or_dict) -> Recipe`; `RecipeError(ValueError)` with a message naming the bad field.
Reject unknown keys at every level (except inside `discovery`), unknown rule/pagination types, bad regex (compile it),
bad CSS selector (try `soupsieve.compile`), template/var mismatch, `first_external` used in `follow`, non-http `site`.
`recipe_to_dict` / `save_recipe(recipe, path)` round-trips (pretty JSON, indent 2, trailing newline).

### extract.pagination (optional; only with `per_page: "many"`)
`"extract": {"per_page": "many", "rule": ..., "pagination": {...}, "max_pages": 200}`. Same types, validation and
defaults as layer pagination (`max_pages` default 200). Each extract page is walked like a listing: pages are fetched
one after another and every page's links are rows, with `source_url` the page they were found on. The walk stops on a
failed fetch (404/410 after the first page is not reported), on a page with no NEW extract link within this walk
(sites that repeat their last page), or at `max_pages`; sample mode reads at most 2 pages. Rejected with `"one"`.
