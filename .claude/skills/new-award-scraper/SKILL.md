---
name: new-award-scraper
description: This skill should be used when the user wants to "add a new award site", "scrape a new award", "implement a scraper for [award name]", "add [award site] to the pipeline", or "collect author URLs from [award site]". Use whenever the user brings a new award website they want to extract author website URLs from, even if they don't use those exact words. This skill produces a recipe (via `discover`/`scrape`) or, if the site needs it, a standalone Python scraper script, that outputs a CSV ready for pipeline ingestion.
---

# New Award Scraper

Get author website URLs out of a book award site into a CSV for `python3 -m author_crawler ingest`. Try the recipe tools first (`discover` / `scrape`: JSON recipe, one shared engine). Write a standalone script only if the recipe format cannot express the site.

## Inputs to collect from the user

1. **Award site URL** — a page that lists the winners/finalists or their books (e.g. `https://independentpressaward.com`)
2. **Year range** — which years to cover, if the site has one page per year
3. **Site structure description** — optional (e.g. "each year has a `/winners/YYYY` page, each winner page has the author website in the sidebar")

The URL alone is enough to start.

## Step 1: discover the recipe

```bash
python3 -m author_crawler discover URL --report-only
```

Nothing is written. Read the report: each finding (fetcher, pagination, layers, the extract rule) with its evidence and confidence, the `Unsettled` questions, and the sample rows. Summarize it for the user in 3–5 bullets, and check that the sample rows are real author sites (not publishers, shops or the award's own pages). A wrong URL is worse than a missed one.

- **Recipe proposed, rows look right**: write it with `python3 -m author_crawler discover URL --name NAME` (add `--force` to overwrite). It lands in `recipes/NAME.json`. Then add an entry for NAME to `recipes/library.json` (its display name, and for a recipe whose seeds are `urls`, its editions), so the desktop app's Award Library shows it properly; a test requires every recipe to have one. `library` is a reserved name.
- **Unsettled** (the page cannot tell which link is the author's, or where the winners list is): with `ANTHROPIC_API_KEY` set, discovery asks Claude to label a few sample links and checks the derived rule itself. Without a key, or if still unsettled, no recipe is written. Set the key, or write/edit the recipe by hand (see below). Never pick a link by position to get a recipe out.
- Low-confidence findings, a multi-variable seed template (e.g. year and season), or a wrong year range: edit the JSON.

## Step 2: check and adjust

Edit `recipes/NAME.json` where the report or sample is wrong (the format is in `docs/scraper-generator/design.md`; `recipes/*.json` are working examples). The recipe is validated on load, so a typo is reported by name. Then:

```bash
python3 -m author_crawler scrape NAME --sample 5     # dry run, prints rows
```

Show the user the first rows and the report's counts (pages with no match are normal; *ambiguous* pages are skipped on purpose). Once it looks right:

```bash
python3 -m author_crawler scrape NAME                # writes data/inputs/NAME_authors.csv
```

`--start-year/--end-year` override the year range; `--input FILE` supplies start URLs for recipes with `"seeds": {"input": true}`. Pagination stops on its own at a failed fetch, a page with no new links (sites that repeat the last page) or `max_pages`; do not hand-roll loops.

## Step 3 (only if the recipe format cannot express the site): standalone script

Examples: the author site is only in a form POST or an API response, or the listing needs clicks and scrolling. Say so to the user, then follow the rest of this skill. The six award scripts that once lived in `scrapers/` were retired in favour of recipes, so there is no in-repo example to copy; use `references/code-patterns.md`.

### Ask the user about structure decisions

Keep this short:

- Should Phase 2 (extracting the author website from each winner page) be in the same script as Phase 1 (collecting winner links)? Almost always yes.
- Any years to skip, or URL quirks not visible from the fetched pages?

### Discover the structure by hand

1. Fetch the base URL and a sample year listing page
2. Identify how winner entries are listed and what each links to
3. Fetch one winner page: where is the author's own site? (link text like "Author's Website", "Visit author")
4. Check pagination (page number, offset, "next" button)
5. Is the content client-side rendered? If so crawl4ai is needed instead of requests+BeautifulSoup

## Implement the scraper (standalone script)

Write the script to `src/author_crawler/scrapers/{site_name}_crawl.py` following these conventions exactly:

### Structure

Every award scraper is standalone — it runs independently, imports only `config` paths and `utils.is_blocked_url` from the package, and outputs a CSV for the user to feed into `python3 -m author_crawler ingest`.

**Two phases in one file:**
- **Phase 1** — iterate year listing pages, collect all winner detail page URLs (internal award site URLs, not author sites)
- **Phase 2** — fetch each winner detail page concurrently, extract the author's personal website URL

**A third phase in the same file, if necessary**
- **Phase 3** — an extra layer of link extraction if specified by the user, depending on site structure

### Code conventions

Read `references/code-patterns.md` for annotated boilerplate. The key invariants:

- Use `requests` + `BeautifulSoup` for plain HTML sites. Import `crawl4ai` only for JS-rendered SPAs.
- Filter blocked URLs using `is_blocked_url()`: `from author_crawler.utils import is_blocked_url` (needs `pip install -e .`; do not touch `sys.path`). Never hardcode a domain blocklist in the scraper itself.
- Phase 2 must be concurrent. Use `concurrent.futures.ThreadPoolExecutor` for requests-based scrapers, or `asyncio` + `aiohttp`/`crawl4ai` for async scrapers.
- Output CSV: always include `author_website_url` as the first column. Add a second context column (e.g. `{site}_book_url`) if it's useful for debugging, but the pipeline only reads column 1.
- CLI via `argparse`: always include `--output` (default: `data/inputs/{site}_authors.csv`). Add `--start-year` / `--end-year` for year-range scrapers. Add `--input` or `--links-csv` if Phase 1 reads from a file.
- Print progress to stdout (e.g. `print(f"Phase 1: found {len(links)} winner links")`). No logging framework needed.
- Skip/warn on fetch errors rather than crashing — note the URL and continue.

### Filtering

After extracting a URL from a winner page, call `is_blocked_url(url)` and skip if it returns True. Also skip URLs that point back to the award site itself (the winner's profile page is not the author's personal site).

### Output

Write the CSV with `csv.writer`, header row first. Use `newline=""` when opening the file. After writing, print a one-line summary: `"Wrote N URLs to {output_path}"`.

## Test it

After writing the script, run it on a small range (1–2 years) and show the user the first few rows of output:

```bash
python3 -m author_crawler.scrapers.{site_name}_crawl --start-year 2024 --end-year 2024 --output /tmp/test_out.csv
head -5 /tmp/test_out.csv
```

If it crashes or returns 0 rows, diagnose and fix before reporting done. Common issues:
- CSS selector or link-text match is wrong (inspect the actual page HTML)
- Site uses JS rendering — switch to crawl4ai
- Pagination differs from what was visible on the first page

## Update CLAUDE.md

For a recipe, nothing to add. For a standalone script, after it works, add a brief entry to the `## Commands` section in `CLAUDE.md` documenting how to run it, following the style of the existing entries. Include: what the script does, the key CLI flags, and the default output path.

## Additional Resources

- **`references/code-patterns.md`** — Annotated boilerplate skeleton with the two-phase pattern, argparse setup, concurrency, and CSV output
