# AI Crawler

A four-stage Python pipeline that takes a CSV of website URLs, deep-crawls each site, uses an LLM to extract contact information, and outputs a single CSV of emails and contact form links.

All pipeline state is stored in a local SQLite database (`data/pipeline.db`), so runs are resumable — if the process is interrupted, re-running picks up exactly where it left off without re-crawling or re-analyzing completed rows.

---

## Prerequisites

- Python 3.11+
- An [OpenRouter](https://openrouter.ai) API key (free tier works, but is rate-limited to ~16 requests/minute — see Configuration)
- ~150 MB of disk for the headless Chromium that `crawl4ai` uses

---

## Setup

**1. Clone the repository and install the package:**

```bash
pip install -e ".[dev]"
```

**2. Install the headless browser (one-time):**

```bash
crawl4ai-setup
```

This downloads Chromium for Playwright. Without it `run` and `crawl` stop with a message telling you to run it. Verify with `crawl4ai-doctor`.

**3. Create a `.env` file in the project root with your API key:**

```
OPENROUTER_API_KEY=your_key_here
```

**4. Prepare your input CSV:**

Create `data/inputs/authors.csv` with one URL per row in the first column. A header row is optional — the pipeline detects and skips it automatically.

```
https://www.authorname.com/
https://www.anotherauthor.com/
https://www.writerswebsite.org/
```

---

## Running the Pipeline

**Run all four stages in sequence:**

```bash
python3 -m author_crawler run
```

**Check progress at any time:**

```bash
python3 -m author_crawler status
```

The output CSV is written to `data/outputs/export.csv` when the pipeline finishes. By default it contains only the sites from your **most recent ingestion** — the URLs in the input file you just ran. To include every site analyzed across all past runs, add `--all`:

```bash
python3 -m author_crawler run --all
```

---

## Collecting author URLs

Each scraper in `scrapers/` writes a CSV you can pass to `ingest --input`. Run one with `--help` for its flags:

```bash
python3 -m author_crawler.scrapers.pageturner_crawl --help
```

---

## Stages

The pipeline has four stages that can also be run individually:

| Command | What it does |
|---|---|
| `ingest` | Loads `authors.csv` into the database and tags every URL in the file with a new ingestion batch. Safe to re-run — crawl/analyze progress is never touched. |
| `crawl` | Deep-crawls each site and stores the combined page Markdown in the DB. |
| `analyze` | Sends each site's Markdown to the LLM and extracts emails and contact form links. |
| `export` | Writes the most recent ingestion's analyzed rows to `data/outputs/export.csv`. Add `--all` (`-a`) to export every analyzed row across all past ingestions. |
| `retry` | Sets failed crawls and failed or skipped analyses back to `pending`. Limit it with `--crawl` or `--analyze`. |
| `reset` | **Destructive.** Sets every row back to `pending` and wipes the crawled markdown and extracted results. Asks first. |
| `reset --hard` | **Destructive.** Backs the database up to `data/backups/`, then deletes it. Asks first. |

`reset` accepts `--yes` to skip the question, and refuses without it when there is no terminal.

`run`, `crawl` and `analyze` first check what they need (API key, model, browser) and stop with a
message if something is wrong. `--concurrency N` sets how many sites or requests run at once. A
stage exits with code 1 if everything it tried failed, and `analyze` stops early on a bad key, no
credits or an unknown model, leaving the remaining rows `pending`.

```bash
python3 -m author_crawler ingest
python3 -m author_crawler crawl
python3 -m author_crawler analyze
python3 -m author_crawler export        # latest ingestion only
python3 -m author_crawler export --all  # every analyzed row
```

---

## Output

`data/outputs/export.csv` has three columns:

| Column | Description |
|---|---|
| `url` | The original author URL from your input CSV |
| `emails` | Semicolon-separated email addresses found on the site |
| `contact_links` | Semicolon-separated URLs of contact form pages |

Example:

```
url,emails,contact_links
https://www.authorname.com/,author@example.com,https://www.authorname.com/contact
https://www.anotherauthor.com/,,https://www.anotherauthor.com/connect
```

---

## Troubleshooting

**Inspect what the crawler captured for a specific site:**

```bash
python3 -m author_crawler dump-md https://www.authorname.com/
```

This writes the stored Markdown to `data/outputs/md_dumps/` so you can see exactly what the LLM received.

**Dump all stored Markdown at once:**

```bash
python3 -m author_crawler dump-md
```

**Start a fresh run on the same URLs:**

```bash
python3 -m author_crawler reset
python3 -m author_crawler run
```

Use `reset --hard` instead to also wipe the URL list (you'll need to re-ingest `authors.csv`).

**See exactly what the LLM returns for one site:**

```bash
python3 -m author_crawler debug-analyze https://www.authorname.com/
```

**Try failed rows again:**

```bash
python3 -m author_crawler retry
python3 -m author_crawler crawl
python3 -m author_crawler analyze
```

Every crawl failure is currently recorded as `No successful pages returned` regardless of cause.

---

## Configuration

All tunable settings are in `src/author_crawler/config.py`:

```python
# Crawl settings
CRAWL_CONCURRENCY = 10      # simultaneous author sites being crawled
CRAWL_MAX_PAGES   = 8       # root page + up to 7 same-site "contact"/"email" links

# LLM settings
LLM_MODEL         = "openai/gpt-oss-20b"   # any OpenRouter model ID
LLM_MAX_TOKENS    = 1_000   # max response tokens (shared with reasoning tokens)
LLM_CONCURRENCY   = 10      # simultaneous API calls
LLM_TOKEN_LIMIT   = 16_000  # markdown longer than this is truncated (bottom cut) before sending
```

(`CRAWL_MAX_DEPTH` and `CRAWL_KEYWORD_WEIGHT` also appear in `config.py` but are no longer used — the crawler fetches the root page plus one hop of keyword-matched links.)

To switch LLM models, replace `LLM_MODEL` with any model available on [OpenRouter](https://openrouter.ai/models). The request sends `response_format={"type": "json_object"}` and a `reasoning.effort` hint; a model that rejects either is caught by the check before the stage starts. Free-tier models are limited to roughly 16 requests/minute, so pass `--concurrency 2` on a free key.

---

## Project Structure

```
data/
    inputs/
        authors.csv          # Your input URLs (one per row, first column)
    outputs/
        export.csv           # Final output
        md_dumps/            # Markdown debug dumps (generated on demand)
    pipeline.db              # SQLite database (all pipeline state)
logs/
    pipeline.log             # Full run log for debugging
src/author_crawler/
    pipeline.py              # CLI commands
    ingest.py                # Stage 1: CSV -> DB
    crawl.py                 # Stage 2: crawl sites, store Markdown
    analyze.py               # Stage 3: LLM extraction
    export.py                # Stage 4: DB -> CSV
    config.py                # Paths and tunable parameters
    db.py                    # SQLite connection and schema
    utils.py                 # is_blocked_url()
    scrapers/                # Standalone award-site scrapers that produce input CSVs
tests/
    unit/                    # Per-module unit tests
    integration/             # Full pipeline integration tests
docs/ROADMAP.md              # What's next
```

---

## Notes

- The pipeline is resumable. If a crawl is interrupted, re-running `crawl` only processes URLs still marked `pending`. Rows marked `failed` are **not** retried automatically.
- Sites that return almost no content (under ~20 tokens) are marked `skipped` in the analyze stage and are not included in the output. Bot-challenge pages slightly longer than that are currently sent to the LLM and come back empty.
- The crawler does **not** currently rate-limit per domain or read `robots.txt`; each site gets up to 8 page fetches in quick succession.
- Pipeline logging goes to `logs/pipeline.log`. The crawl stage also prints crawl4ai's own per-page output to the terminal.
- Known issues and planned work are tracked in `docs/ROADMAP.md`.

---

## Disclaimer

Use this tool responsibly. Always respect a website's `robots.txt`, terms of service, and applicable data privacy laws when collecting contact information.
