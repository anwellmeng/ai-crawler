# PR 1.2 spec: schema v2 and stable run membership

Source: `docs/app-next/plan.md` §2 (data model, pinning rules) and §4 PR 1.2. This file settles the
details the plan leaves open. Where the two disagree, this file wins. Ask the reviewer if a point
here turns out to be wrong for the code as it is.

## Goal
An app run's list of websites never changes because another run imported the same site. Today
`ingest` restamps `authors.batch_id`, and the app's stages and export select by batch. So: run A
(Alpha, Beta) stopped, run B (Beta, Gamma) finished, resume A → A shows Alpha only. After this PR, A
shows Alpha and Beta, and Beta reuses B's result without a second crawl.

The CLI keeps its batch semantics **exactly** (`ingest`, `run`, `export`, `retry`, `status`). The
existing CLI tests must pass unchanged. Their printed output is compared byte for byte.

## Out of scope (later PRs)
Retry/Refresh actions and their counts (1.3); pre-run review, reuse age and the Settings card (1.4);
everything in phases 2 and 3. Create the `settings` table, but nothing reads it yet. Don't touch
`docs/`, `CLAUDE.md` or `README.md` except your own checkpoint: the reviewer writes the docs.

## 1. Schema (`db.py`)
Versioned with `PRAGMA user_version`. A database made by the code before this PR reads 0; this PR
makes it 2.

New columns (through `_ADDED_COLUMNS` or the same mechanism for `runs`):
- `authors.crawled_at TEXT`: set **only** by `crawl._mark_crawled` (a successful crawl, including
  the second pass's full crawl). Not by ingest, rescan appends, failed crawls or retry.
- `runs.history_note TEXT`: set by the rebuild of pre-v2 runs (§6).

New tables (adjust names of constraints to taste; keep the columns):
```sql
CREATE TABLE IF NOT EXISTS site_results (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    url             TEXT NOT NULL,             -- authors.url, exactly
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    crawled_at      TEXT,                      -- authors.crawled_at at analysis time; NULL if legacy
    analyzed_at     TEXT,                      -- when this analysis finished; NULL if legacy
    legacy          INTEGER NOT NULL DEFAULT 0,
    author_emails   TEXT, rep_emails TEXT, check_emails TEXT, contact_links TEXT,
    page_status     TEXT, contact_page_url TEXT, email_pages TEXT,
    email_sources   TEXT,                      -- JSON {address: page url}; NULL if legacy
    crawl_note      TEXT,                      -- authors.crawl_error at analysis time
    input_tokens    INTEGER, output_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS site_results_by_url ON site_results(url, id);
CREATE TABLE IF NOT EXISTS run_sites (
    run_id               INTEGER NOT NULL,
    url                  TEXT NOT NULL,        -- authors.url, exactly
    position             INTEGER NOT NULL,     -- order in the list, from 0
    result_id            INTEGER,              -- pinned site_results.id; NULL = none yet
    refresh_requested_at TEXT,
    refresh_error        TEXT,
    PRIMARY KEY (run_id, url)
);
CREATE TABLE IF NOT EXISTS run_sources (
    run_id       INTEGER NOT NULL,
    url          TEXT NOT NULL,
    source_url   TEXT NOT NULL DEFAULT '',
    source_award TEXT NOT NULL DEFAULT '',
    award_id     TEXT NOT NULL DEFAULT '',     -- empty until phase 3
    edition      TEXT NOT NULL DEFAULT '',     -- empty until phase 3
    position     INTEGER NOT NULL,             -- order within the site, from 0
    PRIMARY KEY (run_id, url, source_url, source_award, award_id, edition)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
```
Use the same time format as the rest of `db.py` (`datetime('now')`, UTC). Lists inside the
snapshot are stored the way `authors` stores them (`"; "`-joined).

### Migration
- `init_db()` reads `user_version`. A fresh database gets the whole v2 schema and version 2, with
  no backup.
- An existing database below 2 is migrated as follows:
  1. If it holds any row in `authors` or `runs`, back it up first to
     `DB_PATH.parent / "backups" / "pipeline-<time>-before-v2.db"`, with SQLite's backup API. Move
     `pipeline._backup_db` into `db.py` (keep a name in `pipeline` that calls it, so
     `reset --hard` and its tests are unchanged), and give it an optional name suffix.
     **Every path derives from `db.DB_PATH`**, so tests never write under the real `data/`.
  2. Migrate on a dedicated connection in autocommit mode, inside `BEGIN IMMEDIATE`. Check
     `user_version` again inside the transaction: the CLI and the app may start together. Don't use
     `executescript` inside the transaction, because it commits.
  3. Add the columns and tables, rebuild the old app runs (§6), then set `user_version = 2`, then
     commit. If anything fails, roll back and raise. The backup stays.
- The snapshot reconcile (§2) runs at **every** `init_db()`, after any migration.
- Older code must keep working on a v2 database. Its `init_db` and queries must not fail: no
  renamed or dropped column, no new NOT NULL column without a default on old tables.

## 2. Snapshots (`site_results`)
- **New analyses:** in `analyze._mark_done`, in the same connection as the `authors` update, insert
  one snapshot with:
  - the same verified lists it writes to `authors`;
  - `crawled_at` and `crawl_note`, read from the `authors` row;
  - `analyzed_at` = now;
  - `email_sources`, computed in the worker (pure, no DB);
  - the tokens of this site's replies.

  `email_sources` maps each address in author + rep + check to the URL of the first page it
  appears on (`emails.source_pages([address], markdown)`). An address found on no marked page is
  left out. Use `{}` when the markdown has no markers.

  `Outcome` gains `email_sources` and `input_tokens`/`output_tokens`, the sum over every reply this
  site got. The shared `Usage` keeps counting as today. DB writes stay in the main coroutine.
- **Reconcile at every init:** one statement inserts a `legacy = 1` snapshot (with `crawled_at`,
  `analyzed_at` and `email_sources` all NULL) for every `authors` row that meets both conditions:
  - `analyze_status = 'done' AND author_emails IS NOT NULL`;
  - it has no snapshot yet, or its latest snapshot (by `MAX(id)`) differs in any of `author_emails,
    rep_emails, check_emails, contact_links, page_status, contact_page_url, email_pages` (NULL-safe:
    `IS NOT`).

  `crawl_note` = `authors.crawl_error`. This covers the first migration and any return from older
  code. A row that new code just analyzed matches its snapshot, so the reconcile adds nothing.
- `reset` (plain) destroys results for every row today. It must also delete all `site_results` rows
  and set `run_sites.result_id`, `refresh_requested_at` and `refresh_error` to NULL. It keeps
  `runs`, `run_sites`, `run_sources` and `exported`. Its printed text is unchanged.

## 3. Ingest split (`ingest.py`)
- `read_list(path) -> ListPlan` is pure: it reads the file and writes nothing. `ListPlan` holds:
  - `file_name`;
  - `sites`: ordered and unique by `utils.page_key`, each with the URL as ingest would store it,
    its `page_key`, and **all** its `(source_url, source_award)` pairs, in file order and
    de-duplicated. This includes the pairs from rows that today are dropped as repeats.
  - `unusable`: line number and cell text;
  - `blocked` and `repeated` counts.

  Fatal problems (ambiguous columns, export CSV, `.xls`, no usable URL, unreadable file) raise
  `ListError(message)` with today's wording.
- `store_list(plan, run_id=None) -> batch_id` does exactly what ingest does to `authors` today:
  - insert new rows;
  - restamp the batch on every URL in the file;
  - provenance: the file's first source per site, latest file wins, never erasing a known
    `source_url`;
  - match against stored rows by `page_key`, so the stored `authors.url` is reused.

  With `run_id`, it also writes `run_sites` (url = the stored `authors.url`, position = list order)
  and `run_sources` (every pair, position = order within the site), in the same transaction.
- CLI `ingest()` = `read_list` + `store_list` + today's printed and logged text, in today's order.
  Unusable cells may be printed after reading instead of while reading, as long as the output is
  identical. The existing ingest tests are the judge, and they must pass unchanged.

## 4. Scoping and binding
- `db.scope(run_id=None, batch_id=None) -> (sql, params)` returns a fragment to append to a `WHERE`:
  - `""` when neither is given;
  - the batch condition as today;
  - with `run_id`: `url IN (SELECT url FROM run_sites WHERE run_id = ?)`.

  `crawl()`, `rescan()` and `analyze()` gain `run_id=None` next to `batch_id=None`. The CLI passes
  neither.
- New module `runstate.py`:
  - `bind_results(run_id) -> int`, the number of sites newly pinned. In one transaction:
    - a site with `result_id IS NULL` takes its latest snapshot, if any;
    - a site with `refresh_requested_at` set takes a newer snapshot whose `analyzed_at >=
      refresh_requested_at`, if one exists, and then clears `refresh_requested_at` and
      `refresh_error`. Otherwise it keeps its pin. Nothing sets the request in this PR; implement
      the rule and test it by setting the column in the test.
    - a pinned site never changes otherwise.
  - `run_rows(run_id) -> list[dict]`, in `position` order. Each dict has the keys export's row query
    gives today:
    - for a pinned site, the snapshot's lists, `page_status`, `contact_page_url` and
      `email_pages`, with the crawl and analyze status of a successful analysis and `crawl_error`
      = the snapshot's `crawl_note`;
    - for an unpinned site, the live `authors` row;
    - the source columns from the site's first `run_sources` row, falling back to `authors`.
  - `has_list(run_id) -> bool`: true if the run has any `run_sites` row.

## 5. Runner, export, window
- `export.export()` gains `run_id=None`. With it, the rows come from `runstate.run_rows(run_id)`
  instead of the batch query. Everything after reading the rows is unchanged: MX checks,
  do-not-email, repeats, status, scrub, both files, `record`. `record` gets the run's
  `runs.batch_id` as today. The CLI paths stay byte for byte the same.
- `Api.start(path)` calls `read_list` in the API thread. A `ListError` is refused with its own
  message, and **no run row is created**. Then it calls `Run.start(plan)` with the plan and the
  file name.
- `Run._execute` for a new run:
  1. stage "ingest": `store_list(plan, run_id)` in the worker thread, then `db.update_run(batch_id=…)`;
  2. preflight, **only if** the run has work: a site whose `authors` row is crawl-pending, or
     crawled and analyze-pending;
  3. the stages, with `run_id`;
  4. `bind_results`;
  5. `export(run_id=…, out_path=run CSV)`.

  A preflight failure (bad key) therefore leaves a run with its list, which Resume can finish. The
  stop, failure, `record` and `exported` rules of `_execute` are unchanged. The CLI `run` keeps
  `_preflight` → `run_pipeline` unscoped. If `run_pipeline`'s `scoped`/`batch_id` path is used only
  by the app, it may switch to `run_id`. Keep the CLI path identical.
- `Run.resume(run_id)` needs `runstate.has_list`, not `batch_id`. It binds, then works the run's
  pending sites as above, then bind and export.
- `list_runs`: `can_resume` = state in (stopped, failed) and `has_list`. Also return `history_note`.
- `Api.results` / `_mark_listed`: the listed addresses that export left out come back from the
  run's **pinned** row (`run_rows`), not from the live `authors` row.

## 6. Rebuilding pre-v2 app runs (inside the migration)
For each `runs` row:
- **Members**, in this order:
  1. the URLs in the run CSV (`runs.csv_path`) if it is readable, matched to `authors` by
     `page_key`, in CSV order;
  2. then any `authors` row still stamped with `runs.batch_id` that isn't already in, in `rowid`
     order.
- **Sources:**
  1. the CSV's own `source_url`/`source_award` columns, where present;
  2. otherwise the `authors` values, but only if that row's `batch_id` is still this run's;
  3. otherwise none.
- **Pin:** each member to its latest snapshot. Run the reconcile before the rebuild, so done rows
  have one.
- **`history_note`:** one plain sentence for the person reading the run's history, set when any of
  these holds:
  - the CSV is missing or unreadable;
  - a CSV URL matches no row;
  - the member count differs from `runs.sites`;
  - a later run started before this one ended;
  - a member's `updated_at` is later than this run's `ended_at`;
  - `batch_id` is NULL (the run stopped before its list was read; it gets no members).

  The sentence must never contain an email address.
- Copy each readable run CSV (and its `-hypermail.csv`) to `DB_PATH.parent / "backups" /
  "runs-before-v2" /`, keeping its name, before anything else in the rebuild.

## 7. Tests (offline; temp databases only; made-up addresses at example.com/.org)
- **Acceptance:** A stopped (Alpha, Beta) → B finishes (Beta, Gamma) → resume A. A's CSV has Alpha
  and Beta, and Beta has B's result without a second crawl: the fake crawl was not asked for Beta
  again.
- One file in which a site appears twice with different source pages keeps both in `run_sources`;
  `authors` provenance is unchanged from today.
- Pinning: after A is pinned, B re-analyses Beta (new snapshot); A still shows its old result.
  `refresh_requested_at` takes the newer one only when it is new enough.
- Snapshot on `_mark_done`: lists equal to `authors`, `email_sources` per address, tokens, `crawl_note`.
- Reconcile:
  - legacy snapshots are created once;
  - a second `init_db` adds none;
  - a changed `authors` row (as older code would write it) gets a new legacy snapshot.
- Migration from a **v1 fixture database**. Build it in the test from the pre-PR schema: copy the
  `CREATE TABLE` statements from the old `db.py` into a test helper, with `user_version` 0, rows,
  two runs and run CSVs in a temp dir. Then check:
  - the backup is written next to the temp DB;
  - `user_version` is 2;
  - snapshots are created;
  - one run rebuilt without a note and one with each note condition you can produce;
  - CSV copies are made;
  - `init_db` twice is a no-op;
  - every v1 table and column still exists.
- An empty v1 database migrates without a backup.
- A bad key at preflight leaves a run whose `run_sites` exist and which Resume finishes.
- `Api.start` with an unreadable or ambiguous list returns the parser's message and creates no run.
- `reset` clears snapshots and pins.
- All existing tests pass unchanged, except fakes that must accept the new `run_id` keyword.
