# AI Crawler

A four-stage Python pipeline that takes a CSV of author website URLs, crawls each site, uses Claude to extract contact information, and outputs a CSV of emails and contact pages.

The output is meant for bulk outreach, so it favors precision: every email is checked against the page it came from, and doubtful ones are kept apart.

All pipeline state is stored in a local SQLite database (`data/pipeline.db`), so runs are resumable — if the process is interrupted, re-running picks up exactly where it left off without re-crawling or re-analyzing completed rows.

---

## Prerequisites

- Python 3.11+
- A [Claude API](https://platform.claude.com) key. Claude Haiku 5.5 costs roughly $0.80 per 1,000 sites (measured on 342 sites)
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
ANTHROPIC_API_KEY=your_key_here
```

**4. Prepare your input CSV:**

Create `data/inputs/authors.csv` with one URL per row in the first column. An Excel `.xlsx` file works too (first sheet only), passed with `--input`. If the first column has no links, the column headed `url` or `website` is used, or else the only column with links; when that isn't clear, nothing is ingested. A header row is optional — the pipeline detects and skips it automatically. An optional second column can hold the page you found the author on (an award's winner page); it is carried through to the export.

Before anything is crawled, the list is cleaned: different spellings of one address count once (also against earlier lists), bookstore and social media links are skipped, and cells that aren't exactly one web address are listed on screen. An export file is refused as input.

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

The output CSV is written to `data/outputs/export.csv` when the pipeline finishes. By default it contains only the sites from your **most recent ingestion** — the URLs in the input file you just ran. `export` also writes `data/outputs/hypermail.csv`, the mailing list: one row per safe-to-send address with its type (`author` or `rep`), website and award, each address once. A `rep` address from a link that isn't a homepage (often a book page on a publisher's site) has `publisher_possible` = `yes`; it stays in the list, so filter on that column to leave them out. An address that an earlier list already exported is marked with the date in `exported_before`.

**Do-not-email list:** put the addresses to leave out in `data/inputs/do_not_email.csv` (or `.txt`). Every address anywhere in the file counts, so an old `export.csv` works as it is, and `@example.com` blocks a whole domain (a bare `example.com` does nothing). Listed addresses appear nowhere in either output file, the `note` column included, which only says how many were removed. If the file can't be read, nothing is exported.

To include every site from all past runs, add `--all`:

```bash
python3 -m author_crawler run --all
```

---

## Web app

A private web app around the same pipeline, for three approved people: they sign in with Google, start searches with their own Claude key and can close the browser meanwhile. It is not open to others. How it is built, tested and deployed is in [docs/WEB.md](docs/WEB.md); looking after it is in [docs/WEB-GUIDE.md](docs/WEB-GUIDE.md).

---

## Desktop app

A Mac app around the same pipeline, for use without a terminal.

**Using it**

1. Open the app. The first time, it downloads the browser it needs (about 300 MB on disk); Start stays off until that is done.
2. Under **Settings**, paste your Anthropic API key. It is kept in the Mac's keychain, and only its last 4 characters are shown. You can replace or remove it there.
3. Under **Run**, choose a list (`.csv` or `.xlsx`, same format as above). Before anything starts, the app shows what it would do: how many websites are new, how many have a recent result it will reuse, how many have a result older than the reuse age (180 days unless you change it under **Settings → Reuse results**), how many failed or never finished before, and which lines of the file it couldn't use. For the older results you choose **Refresh all older**, **Choose websites** or **Reuse all**; nothing is fetched again unless you choose it. Then press **Start** (or **Cancel**). The screen shows what it is doing, how far it is, and what Claude has cost. The computer is kept awake while it runs. Below, the **Award Library** lists the award sites the app knows, with their years or editions and when each was last collected. **Collect…** on an award lets you tick editions (or, for IBPA and NAIWE, type the start pages) and collects the author websites in the background, with **Stop**; it costs nothing (no Claude) and **Try a sample** checks a few pages first. Then **Review websites** opens the same review as a spreadsheet, with where the list came from and an estimate of the Claude cost; **Review again** reopens an earlier collection without collecting again. To work with several awards at once, tick them: **Collect selected…** lets you choose, per award, **All editions**, **New editions only** (those never fully collected) or **Choose editions**, and collects them one after the other; **Review selected…** puts their websites in one review, a website found by two awards keeping both. An edition whose last try was partial or failed says so and offers **Retry**; what an earlier try found is kept. **Export website URLs…** saves any reviewed list as a CSV you can open later with Choose list. **Add a new award…** takes a name and the address of a winners, finalists or books page, works out how to read the site in the background, and shows a sample of what it would collect: a listing or book page and the author website taken from it. If a row is wrong, **Correct** it: choose the right link on that page, or **None of these** (on a page that lists many authors, tick **Not an author website**); pages where nothing was taken can be answered the same way. **Check my corrections** works out the rule again from all your answers, the rows you left alone included, and shows the revised sample with what changed; if no rule fits every answer, it says which page doesn't fit. Ticking a link off a page of many authors drops that exact address only, so tick it on each page where it appears. Corrections cost nothing (Claude isn't asked), and **Approve and save** waits until they are checked. Where the page doesn't make it clear which link is the author's, it asks you; if you tick **Let Claude help** (needs your API key), Claude suggests an answer first and you confirm or change it, and the cost of that (a few cents) is shown on its own, apart from the cost of runs. **Approve and save** adds the award to the library as yours, ready to collect; **Discard** saves nothing. **Share…** on an award saves it as a small `.award.json` file (its name, site, editions and how to read the site; nothing about your runs, addresses or costs) that you can send to someone else; **Import award file…** adds one to the library after showing what it holds. If you already have that award and it differs, you choose **Replace mine** (your start pages are kept), **Keep both** or **Cancel**.
4. **Stop** keeps what is finished; **Resume** beside a stopped or failed run carries on. Each run keeps its own list of websites: a website that another list also contains stays in this run, and a result already found for it is reused instead of being fetched again. Under **Previous runs**, **Retry failed websites** tries again the ones that failed, and **Refresh all…** fetches every website of a run again for a newer result (Claude cost is added to that run); in **Results**, **Refresh** does the same for one website and **Checked** says when its result was fetched. A refresh that fails keeps the earlier result and says so. Finishing a run doesn't count as exporting its addresses; only **Export mailing list** does. Quitting during a run asks first.
5. Under **Results**, pick a run (**Rename** gives it a name that is easier to find). **Websites** shows every website with what was found there; **Mailing List** shows every address that can be emailed, with a tick box. Search, filter and sort either view; **View emails** and **View website** jump between them, and **Back** returns to where you were. In **Mailing List**, untick anyone you don't want; **Exclude** leaves the ticked addresses out of this run only, **Add to do-not-email list** keeps them out of every run, and **Block entire domain…** (it asks first; not for shared services like gmail.com) keeps out every address at that domain. Then press **Export mailing list…**: it shows how many addresses will be written and why others are not included (addresses exported before start unticked, also ones recorded by an older version of the app). Just before saving, the do-not-email list and the mail domains are checked again; if anything changed you see the new numbers and confirm again. Only the ticked addresses are written, into one file. **Export website report…** under **Websites** saves the report of every website, as a separate file. The status shown is the one the report gets, with today's do-not-email list applied. Addresses on your do-not-email list are coloured and labelled **Do not email** in the table, and are never written to a saved file.

**When something goes wrong**, the app says what happened and offers the fix where there is one: **Open Settings** for a missing or rejected API key, **Retry download** when the browser could not be downloaded, **Try again** when its saved data could not be opened. **Show details** shows the technical text, with keys, email addresses and your user name taken out, so you can copy it into a report. If the window loses contact with the part of the app that does the work, it says so and offers **Try again**. If that keeps happening, quit and reopen the app; finished websites are saved.

The app keeps its own data, apart from the terminal commands, in `~/Library/Application Support/Author Crawler/`. The first start after an update that changes how the data is stored first copies the database to `data/backups/` there. Runs made before the update that added run lists get their list rebuilt; where that can't be exact, the run says so under **Previous runs**. Saving applies the do-not-email list as it is at that moment.

**Do-not-email list in the app:** under **Settings**, **Import list** takes every address and `@domain.com` entry from a `.csv`, `.txt` or `.xlsx` file, and the text box takes ones you type (separated by spaces, commas or new lines; if any is invalid, none is added). Both add to `data/inputs/do_not_email.txt` in the app's folder. To take entries off, select them in the list on the same screen (Shift-click selects a range, ⌘-click one more) and press **Remove selected**. The old list is first copied to `data/backups/` in the app's folder.

**Building it**, on a Mac and in a clean virtual environment:

```bash
pip install -e ".[app,build]" -c packaging/constraints.txt
pyinstaller packaging/author_crawler.spec --noconfirm
```

The app lands in `dist/`. It is not signed or notarized, so a second Mac will warn before opening it.

---

## Collecting author URLs

If your authors come from a book award's website, you can collect their URLs with a **recipe**: a small JSON file in `recipes/` that describes how one site is laid out (which pages list the winners, which link on each page is the author's own site). `discover` reads a site and writes the recipe; `scrape` runs it and writes a CSV for `ingest`. Neither touches the database.

**1. Read the site.** Give `discover` a page that lists the authors or their books, and look at what it found before it writes anything:

```bash
python3 -m author_crawler discover https://www.example-awards.com/winners/ --report-only
```

The report lists each decision (how the pages are fetched, how the pages link to each other, which link is the author's) with the evidence for it, then a few sample rows. Check that the sample rows are real author websites and not publishers or bookstores. When you are happy, run it again without `--report-only` (add `--name` to choose the recipe's name). The recipe is written to `recipes/NAME.json`; an existing one is only replaced with `--force`.

**2. Try the recipe on a slice of the site:**

```bash
python3 -m author_crawler scrape NAME --sample 5
```

This prints rows instead of writing a file. Look for pages the report calls *ambiguous* (a page that offers several different sites and no way to tell which is the author's: it is skipped, not guessed) and for pages with no match.

**3. Run it and ingest the result:**

```bash
python3 -m author_crawler scrape NAME                 # writes data/inputs/NAME_authors.csv
python3 -m author_crawler ingest --input data/inputs/NAME_authors.csv
```

`--output` chooses another file. If the recipe has a year range, `--start-year` and `--end-year` override it. A recipe made for a CSV of start pages takes it with `--input FILE`.

**When discovery says "unsettled".** Some pages cannot tell which outside link is the author's: a book page may link to the author and the publisher with nothing to tell them apart. Discovery then asks Claude, but only at that point and only to *label* a few sample links; it still works out the rule itself and checks it on every sampled page. This needs `ANTHROPIC_API_KEY` in `.env` (`--no-llm` turns it off). If it is still unsettled, or there is no key, no recipe is written. Set the key and try again, or write the recipe by hand: copy one of the files in `recipes/` that looks like your site and edit it, then check it with `scrape NAME --sample 5`. A wrong URL is worse than a missed one, so discovery would rather write nothing than guess.

`recipes/` holds a recipe for each of the five award sites we scrape. They were written by hand and still need a first live check (`scrape NAME --sample 5`) before you rely on them.

---

## Stages

The pipeline has four stages that can also be run individually:

| Command | What it does |
|---|---|
| `ingest` | Loads `authors.csv` into the database and tags every URL in the file with a new ingestion batch. Safe to re-run — crawl/analyze progress is never touched. Cleans the list first (see above). |
| `crawl` | Fetches each homepage and its contact pages, and stores their Markdown in the DB. Bot checks, error pages, parked domains and blank pages are detected; a bot check or blank page gets one more try after 8 seconds. Sites still showing a bot check are tried once more at the end, slowly and one at a time. |
| `analyze` | Sends each site's Markdown to Claude, then checks every email and link it returns against the page. |
| `export` | Writes one row per site of the most recent ingestion to `data/outputs/export.csv`, including sites that failed. Looks up each email's domain first, so it needs a connection. Add `--all` (`-a`) for all past ingestions. |
| `retry` | Sets failed crawls, sites without an email whose contact page failed, and failed or skipped analyses back to `pending`. Limit it with `--crawl` or `--analyze`. |
| `reset` | **Destructive.** Sets every row back to `pending` and wipes the crawled markdown and extracted results. Asks first. |
| `reset --hard` | **Destructive.** Backs the database up to `data/backups/`, then deletes it. Asks first. |

`reset` accepts `--yes` to skip the question, and refuses without it when there is no terminal.

`run`, `crawl` and `analyze` first check what they need (API key, model, browser) and stop with a
message if something is wrong. `--concurrency N` sets how many sites or requests run at once.
`analyze` stops early on a bad key, a spend limit or an unknown model, leaving the remaining rows
`pending`.

Between analyze and export, `run` also does one **rescan**: when Claude finds no email but sees a link
to a contact page the crawler didn't read, that page is fetched and the site is analyzed again.

```bash
python3 -m author_crawler ingest
python3 -m author_crawler crawl
python3 -m author_crawler analyze
python3 -m author_crawler export        # latest ingestion only
python3 -m author_crawler export --all  # every ingestion
```

---

## Output

`data/outputs/export.csv` has one row per site:

| Column | Description |
|---|---|
| `url` | The author URL from your input CSV |
| `status` | `ok` (has an email to send to), `form only`, `check by hand`, `nothing found`, `repeat` (its only email is already listed on an earlier row, which `note` names) or `do not email` (nothing left to send, and an email found here is on your do-not-email list) |
| `author_emails` | Reach the author directly. Safe to bulk-send |
| `rep_emails` | Agent, publicist or booking contacts. Safe to bulk-send, but not with a "Dear author" template |
| `check_emails` | **Don't bulk-send.** Not found word for word on the page, someone else's (a shop, publisher or web designer), or on a domain that can't take mail (see `note`) |
| `contact_links` | Contact pages and forms |
| `note` | Which page the email was on, and what went wrong if something did |
| `source_award` | Website of the award the author came from, or your input file's name if the file had no second column |
| `source_url` | The page in your input file's second column |

An email found on several sites stays only on the first row that lists it, so nobody is mailed twice.

Multiple values in a cell are separated by `; `. "Safe" means the address is really on the site and
belongs to the right kind of person. It doesn't mean the mailbox still works.

---

## Troubleshooting

**Inspect what the crawler captured for a specific site:**

```bash
python3 -m author_crawler dump-md https://www.authorname.com/
```

This writes the stored Markdown to `data/outputs/md_dumps/` so you can see exactly what Claude received. Each page starts with a `<!-- page: URL -->` line.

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

The `note` column in the export says why a site failed: `blocked`, `blank`, `parked`, `error_page` or `unreachable`. `out of time` means a contact page was skipped because the site was too slow.

---

## Configuration

All tunable settings are in `src/author_crawler/config.py`:

```python
# Crawl settings
CRAWL_CONCURRENCY = 10      # simultaneous author sites being crawled
CRAWL_MAX_PAGES   = 8       # root page + up to 7 same-site "contact"/"email" links
CRAWL_PAGE_TIMEOUT = 30.0   # seconds a page may take to load
CRAWL_SITE_BUDGET = 120.0   # seconds per site; after that, its remaining contact pages are skipped
CRAWL_RETRY_DELAY = 8.0     # seconds to wait when a bot check or blank page is loaded again
CRAWL_SECOND_PASS_PAUSE = 5.0  # seconds before each site in the second pass over blocked sites

# LLM settings
LLM_MODEL         = "claude-haiku-5-5"
LLM_EFFORT        = "medium"  # how much Claude thinks: low, medium or high
LLM_MAX_TOKENS    = 4_000     # max response tokens (thinking counts toward it)
LLM_CONCURRENCY   = 10        # simultaneous API calls
LLM_TOKEN_LIMIT   = 60_000    # longer Markdown is cut at the bottom before sending

# Scraper discovery (`discover`)
RECIPES_DIR         = PROJECT_ROOT / "recipes"  # where recipes are read and written
DISCOVER_LLM_MODEL  = "claude-sonnet-5-5"       # asked only where the page can't tell which link is the author's
DISCOVER_LLM_EFFORT = "high"
```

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
    suppress.py              # Do-not-email list and export history
    runner.py                # Runs the stages in order; the app's start, stop and resume
    config.py                # Paths and tunable parameters
    db.py                    # SQLite connection and schema
    emails.py                # Checks emails and links against the page text
    mail.py                  # Checks that an email's domain can take mail
    utils.py                 # URL cleaning and blocklists
    app.py                   # Desktop app: the window and --self-check
    window_api.py            #   what the app's page can call
    diagnostics.py           #   takes keys, addresses and user names out of error details
    ui/                      #   the page (HTML, CSS, JavaScript)
    scrapers/                # Award-site scrapers that produce input CSVs
        recipe.py            #   recipe format: load, validate, save
        rules.py             #   picks links out of a page
        fetch.py             #   page fetchers (requests, browser)
        engine.py            #   runs a recipe (`scrape`)
        discover.py          #   works out a recipe from a site (`discover`)
        discover_llm.py      #   asks Claude where the page can't decide
recipes/                     # Scraper recipes, one JSON file per award site
tests/
    unit/                    # Per-module unit tests
    integration/             # Full pipeline integration tests
    ui/                      # The app's page in headless Chromium, against the real window_api
docs/ROADMAP.md              # What's next
docs/scraper-generator/      # Design notes for `discover` and `scrape`
```

---

## Notes

- The pipeline is resumable. If a crawl is interrupted, re-running `crawl` only processes URLs still marked `pending`. Rows marked `failed` are **not** retried automatically.
- Addresses written to dodge spam bots are decoded: `name [at] site [dot] com`, `(at)`, `{dot}`, `name AT site DOT com`, `name at gmail.com` and similar.
- The crawler waits for bot checks to finish on their own. It does not solve CAPTCHAs. The second pass over blocked sites uses the browser's real identity; the main pass uses crawl4ai's default one, which claims to be an older Chrome on Linux.
- The crawler does **not** currently rate-limit per domain or read `robots.txt`; each site gets up to 8 page fetches in quick succession.
- Pipeline logging goes to `logs/pipeline.log`. It has one line per crawled site.
- Known issues and planned work are tracked in `docs/ROADMAP.md`.

---

## Disclaimer

Use this tool responsibly. Always respect a website's `robots.txt`, terms of service, and applicable data privacy laws when collecting contact information.
