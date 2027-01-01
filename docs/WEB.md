# Private web app: design and status

Looking after the running app (people, alerts, going back, costs): [WEB-GUIDE.md](WEB-GUIDE.md).

Three approved people open a URL, start a collection or a contact search and can close the browser while it runs. The CLI and the desktop app keep working; nothing here changes them. This repo is public: no project ids, account emails or service URLs in it.

## Status

| Stage | State |
|---|---|
| 0.1 Isolation: filtering proxy, sandboxed browser, crawl image | merged (#20) |
| 0.2 Minimal crawl job, checkpoint and recovery, pilot scripts | merged (#21) |
| Cloud pilot with made-up sites | passed 24 December 2026 (results below) |
| Live comparison of 100 author sites | done 24 December 2026: Google's addresses are refused more often (below) |
| 0.3 Unrecognised bot walls, failures under load | merged (#23) |
| 1.1 Schema, migrations, row security | merged (#24) |
| 1.2 Sign-in and keys | merged (#25), live on the test service |
| 1.3 Workspace and parity | merged (#26) |
| 2.1 Jobs, slots, claims, leases, watchdog | merged (#27) |
| 2.2 Worker phases, paid-call records | merged (#28), live on the test service; one search of 10 made-up sites ran there on 25 December 2026 |
| 2.3 React shell, upload, review, progress, results | merged (#29), live on the test service |
| 3.1 Shared award library and collecting, the service's half | merged (#30), live on the test service |
| 3.2 Award library tab | merged (#31), live on the test service |
| 3.3 Adding an award | merged (#33), live on the test service |
| 3.4 Import, share, history, restore, remove | merged (#34), live on the test service |
| 4.0 The first pilot's leftovers removed | merged (#35), live on the test service |
| 4.1 Shared do-not-email list | merged (#36), live on the test service |
| 4.2 Results views, retry, refresh | merged (#37), live on the test service |
| 4.3 Exports | merged (#38), live on the test service |
| 5.1 Test and production apart | merged (#40); the test side runs since 27 December 2026 |
| 5.2 Daily clean-up | merged (#41), live in production |
| 5.3 Backups, schedule and alerts | merged (#42), live in production |
| 5.4 Looks and use, the owner's guide | merged (#43), live in production |
| Rehearsals | the recorded ones are done (27 December 2026); their fixes are merged (#44), live in production |
| Bringing the do-not-email list forward after a restore | merged (#45); a command run from a Mac, no deploy needed |
| The other two people, first real use, launch | not recorded as done; the owner confirms the launch |

"The test service" in this table is the one service there was until Stage 5. It becomes production; the test side is new.

Each of these needs its own go-ahead from the owner: creating cloud resources, crawling live sites, spending money. Stage 4 went live on 27 December 2026; see "Stage 4 live" under Deploying.

## Decisions

- **Hosting:** Cloud Run (us-central1). A request-billed web service (FastAPI, serving a React and TypeScript page) and Cloud Run Jobs. At most two jobs at once; a third waits.
- **Database:** Neon Postgres. The Free plan while building and testing with fake data. **Launch (pay as you go) before any real data goes in, tests included.** Neon runs on AWS, so stored data is with a second company.
- **Budget:** designed for $10 a month, with alerts. Alerts don't stop spending, so jobs have hard limits.
- **Clean start:** no old runs, contacts, exports or do-not-email entries are imported, so the web app can't warn about earlier outreach.
- **Keys:** each person's own Claude key, in Secret Manager.
- **Sites that refuse Google's servers** (24 December 2026, simplified on 26 December): Results can show only those and save them as a list, to open by hand or to run in the desktop app. Nothing comes back into the web app. No residential proxies and no disguise: a site that says no is left alone from there.

## Design

```
browser ──> web service ──> Postgres, private storage
              │ starts                (only the web service can reach them)
              ├─> crawl job       opens untrusted pages; no keys, no database, no permissions
              └─> analyze job     one per person, can read that person's Claude key; opens no pages
```

- The jobs report to the web service with a short-lived token for that one attempt. Postgres is the truth; each attempt gets a scratch SQLite file with only its own sites and runs the existing `crawl()`, `analyze()` and `rescan()` on it.
- Two searches of one person claim sites by (owner, `page_key`), so a shared site is charged once. Nothing is shared or revealed between people.
- A question during discovery ends the job. The answer starts a new one that replays the saved pages and answers.
- A paid call is noted before it is sent. If the job dies in between, the site is shown as possibly charged and is only retried when its owner agrees.

## Storage

Postgres, schema `app` (`web/migrations/0001_people_and_private.sql`). Privacy is enforced by the database, in three layers:

1. **Row security.** Every table shows a person only the rows whose `owner_id` is theirs; with nobody set, nothing. It is forced, so it holds for the tables' owner too. Only `users` isn't forced, because sign-in has to find a person first.
2. **Foreign keys that carry the owner**, so a row can't point at another person's row, nor a run at the result of another site.
3. **A limited role**, `crawler_app`: it can't change people, tables or stored results. The web service logs in as a member of it, never as the owner.

`web/store.py` is the only way in: `Store(url).as_user(user_id)` is one connection and one transaction as that person. `web/migrate.py` applies the numbered files once each, under a lock, and refuses a changed file or a database newer than the code. Never edit an applied file; add the next one. A new table without protection fails `test_every_table_is_protected`.

Ids are counted across people, so never show a raw one.

Three tables are shared: any signed-in person reads all of them, and nobody can write them but through one checked function. `app.award_versions` (through `app.save_award`; a version is never changed or deleted) is the award library; `app.blocks` and `app.block_changes` (through `app.change_blocks`) are the do-not-email list and its history. Everything else, what a person collected and exported included, is in private tables. One more table is shared but readable by nobody: `app.export_digests` (see Exports).

```bash
MIGRATE_DATABASE_URL=... python3 -m author_crawler.web.migrate     # the owner's connection, never given to the app
# once per database, for the service's own login:
#   CREATE ROLE <login> LOGIN PASSWORD '<generated>' IN ROLE crawler_app;
```

## Running the pipeline on a person's rows

The web app doesn't have its own copy of the rules. `web/workspace.py` fills a throwaway SQLite file from the person's rows, the existing modules (`planning`, `ingest`, `crawl`, `analyze`, `runstate`, `eligibility`) work on it, and `save()` writes back only what changed. Results are only ever added.

- `db.using(path)` and `runstate.in_time_zone(name)` choose the database and the calendar for the current context, so requests at the same moment never mix. Without them everything is as on the desktop. Threads don't inherit them unless given the context.
- `web/phases.py` is `runner.run_pipeline`'s order one phase at a time (crawl, analyze, rescan, analyze, finish). What comes next is read from the tables, so each phase can be its own job. Change the order in both places.
- `tests/unit/test_web_workspace.py` runs random lists both ways and compares every site, status, address, count and token. If a rule changes for the desktop, this says whether the web still agrees.
- A mail domain nobody has looked up counts as a problem, so an address on it can't be sent until it is checked (`domains_to_check`, `store_domain_checks`).

For Stage 2: two jobs must not work on the same site at once (the claims see to that), and a stopped job calls `bind_results(final=False)` before it saves.

## Jobs

A job is one search over one run, one collection of award editions or one step of adding an award (both below); an attempt is one container's work on one phase of it. `web/jobs.py` has the rules and the state diagram, `migrations/0003_jobs.sql` the tables, `web/launch.py` Cloud Run and Cloud Tasks.

- **Every job transaction takes one lock first** (advisory lock 781203), so the rules hold with several web instances. Anything that changes a `users` row takes it before that row (`web/people.py`), or the two can deadlock.
- **Two places** for everyone together, oldest ready job first. `app.job_queue` holds what must be compared between people. Like `sessions` it isn't forced and has no grants: the service reaches it only through narrow functions, and a person learns only their position.
- **Claims:** one person's two jobs never work on the same site. A job left with only the other's sites gives its place back and waits, then adopts the results without a second charge. A refresh only accepts a crawl that began after it was asked for (`crawl_started_at`).
- **Leases:** a worker's write is checked (token, generation, lease) in the transaction that makes it, so one that was replaced can change nothing.
- **Giving up:** three attempts of a phase in a row that finish no site, or three failures to prepare a job, end it. So does 2 hours of work. It can be resumed.
- **The watchdog** is one delayed Cloud Tasks call, set again only while a job is being worked on. It calls `POST /internal/watchdog` with a Google identity token. `GET /api/jobs` does its work if it was missed. With no jobs, nothing wakes the database.

A queued job that can't be prepared can still be stopped; it then ends without adopting results of the person's other searches.

## The containers of a job

All calls are `POST /internal/work/{attempt}/…` (`web/internal.py`), with the attempt's token. The token is signed, so a made-up one is refused before its body is read or the database asked.

| Call | Does |
|---|---|
| `claim` | Takes the attempt over; returns the phase, the limits and, for an analysis, which version of the key to read. |
| `sites` | The attempt's sites, a page at a time, with their text where the phase needs it. |
| `sending` | Analysis only: records requests that are about to leave, and says which may. |
| `results` | What became of each site, by its number in the attempt's list. |
| `heartbeat`, `finish` | As under Jobs. |

- **What a container may say** is decided in `web/work.py`. The crawl container opens strangers' pages and isn't trusted: it can report a page, once, for the sites it was given, and nothing else (no addresses, no other sites, nothing about the key). The analyze container (`web/analyze_worker.py`, `deploy/analyze.Dockerfile`) has one person's key and opens no page.
- **One bad site** never ends a search: text is cut at `HOSTED_MARKDOWN_LIMIT`, and a report the service refuses is sent again site by site, the refused one as failed.
- `web/work.py` writes what `crawl._mark_*` and `analyze._mark_*` write, in SQL of its own: change both together. `tests/unit/test_web_work.py` compares the two.

**Paid requests** (`migrations/0004_paid_calls.sql`). Each is recorded before it leaves; if it can't be, it isn't sent. If the container dies before the answer is stored, the request is `unknown` and its site `failed` with a fixed reason, so nothing asks Claude again by itself. The person agrees with `POST /api/runs/{id}/retry-charged`, which queues just those sites; the job view counts them (`charge_unknown`). A run's tokens and cost are the sum of its requests, lost attempts included; what an `unknown` one cost isn't known and isn't in it. Refused keys, spend limits and a missing model end a job at once with a message.

A new search that includes such a site asks first (`ask_again`, below).

First live search, 10 made-up sites: 199 seconds, of which 103 and 65 were spent waiting for the two containers to start and 26 working; $0.004 of Claude. The attempt's token is readable in the project's activity log, and is refused once the attempt has ended.

## The award library and collecting

`web/library.py` (what is shared), `web/collecting.py` (a person's collections and the rules of a collect job), `web/collect_worker.py` (the container), `web/award_routes.py`, `migrations/0006_awards.sql`.

- **The rules are the desktop's.** The shared definitions go into a throwaway folder (`awards.using`, like `db.using`), the person's collections into a throwaway database (`workspace.open_collections`), and `awards`, `collect`, `sharing` and `ingest.plan_from_collections` run on them. `tests/unit/test_web_collect.py` collects random awards both ways and compares.
- **Sharing:** the built-in awards are in the image; the table holds what people add or change. Saving names the version it was made from, so nobody overwrites a change they haven't seen (409 with the award as it is now). A definition with private text in it isn't saved.
- **A collect job** keeps the definitions it started with. One row of `app.collections` per edition holds the progress, so a container that dies costs only the edition it was reading. After three containers on one edition, that edition fails and the rest goes on. No Claude key is needed. It shares the two places with searches.
- **The container** is the crawl image, and as little trusted. For an edition it was given and has begun, it may report pairs of (author's website, page it was on). The service keeps those whose page is on the award's site and whose website isn't, and decides the state itself.

| Call | Does |
|---|---|
| `editions` | The editions still waiting, each with its recipe and start pages. |
| `begin` | Says which one is being read; counts the try. |
| `collected` | What was found, once per edition. |

- **Limits:** 20 awards and 500 editions a job, 20 starts an hour, 4 pages at a time, 3,000 pages, an hour and 20,000 links an edition, 2 GB a container. Past a limit every further page fails, so the edition ends as `partial` with what it found.
- **Refusals:** a bot wall or a 401, 403, 429 or 503 counts as a page that refused us, and the edition says so.
- **A review** made from collections is a review like any other, plus `source`: its awards and editions. Changing the reuse age keeps it.
- Raw ids of `app.collections` never leave the service.

One visit to about three pages of each built-in award from Google Cloud, 25 December 2026: five opened (The BookFest, IBPA, Mom's Choice, NAIWE, Page Turner), National Indie Excellence showed a robot check. For that one: collect in the desktop app, save the website list, upload it. Page Turner was taken out of the library the same day, at the owner's wish: its recipe read other years' pages, judges and share buttons, and its websites had been exported already.

`/fake/award/` is a made-up award on the test service. Its author links lead to the made-up author sites only if `FAKE_AUTHORS_URL` in `deploy/test.env` is another address of the same service.

## Adding an award

`web/adding.py` (the rules), `web/discover_worker.py` (the container), `web/asking.py` (what the two must agree on), `migrations/0007_discovery.sql`; routes under `/api/discoveries`.

- **The rules are the desktop's:** `discover`, `relabel` and `discovering`'s checks, unchanged. Claude isn't used here. `tests/unit/test_web_adding.py` adds twelve made-up sites both ways and compares questions, recipes, samples and corrections.
- **A question ends the job**, so one that waits holds neither place and costs nothing. An answer or a correction starts a new job, and with it another one to two minutes until its container is up.
- **Every page is saved before it is used** (`app.discovery_pages`), failed ones too, and is read from there ever after. So a new job comes to the same point without visiting the site again, and so does the one after a container that died. **Try again** forgets only the pages that failed.
- **A question's id is a hash of what it asks.** If a replay came to another question, that one is asked; an old answer never reaches it. Asked the same again, or after 8 answers, it ends as failed.
- **Private until approved.** Saving puts the definition, without findings or answers, in the shared library under an id nobody has used, and deletes the rest. So does discarding, and 14 days without a touch. Each result has a `revision`: a correction or a save made from an older one is refused (409, with what is there now).
- **The container isn't trusted.** The service checks a recipe as it would an award file, and also that it is for the site the person gave, doesn't guess (`first_external`) and, after a correction, changes only the author's rule. It decides itself whether a result is ready.
- **A start page that refuses our server** is said plainly, with the way out: the desktop app.
- **Limits:** 5 unfinished ones a person, 20 steps an hour, 250 pages and 150 million characters each, 20 minutes a container.

| Call | Does |
|---|---|
| `discovery` | What to do: the page to start from and the answers, or a correction to check. |
| `saved` | The pages saved so far, some at a time. |
| `page` | Saves one. Only the first version counts. |
| `asked`, `found` | A question, or what was worked out. Once per attempt. |

A page written by a script counts only if the browser sees at least 10 links on it (a rule of discovery's). A wrong answer about a page that isn't in the sample can't be corrected; discard and start over. Both as on the desktop.

`/fake/newaward/` on the test service is a made-up award to try this with. It always asks.

## The do-not-email list

`web/blocks.py`, `web/block_routes.py`, `migrations/0009_blocks.sql`; routes under `/api/blocks`; the section in Settings is `webui/src/views/Blocks.tsx` and `blocks.ts`. One list for all three people, separate from the desktop's file. An entry is an address or `@domain`, which covers its subdomains, as on the desktop (`suppress.is_listed`, `scrub`).

- **It applies at once to everybody's results and files**: `results.results` and `reviews.websites_csv` evaluate with `blocks.entries(conn)`, the one way to read it. Results read it again after the mail lookups, so a block added meanwhile counts. A blocked person's website is still read; only sending is blocked. `workspace` and `eligibility.evaluate` refuse a missing list (`None`) instead of treating it as empty.
- **A list that can't be read is an error**, never an empty list: with nobody signed in, row security would show no rows, so `entries()` raises `NobodySignedIn`, and a route fails rather than answer without it.
- **Changes** go through `app.change_blocks(add, remove)`: it takes the protection lock `blocks.LOCK` (781204), which an export's confirm takes too, writes one history row for each of added and removed that changed something, with exactly those entries, and refuses more than 50,000 entries. Adding or removing again changes nothing and writes no history, so a double press is harmless.
- **What can't be blocked whole:** `FREE_MAIL_DOMAINS` and a short list of shared two-part endings such as `co.uk` (`blocks._SHARED_ENDINGS`; not the full public suffix list). Typed, they are a 422 with a sentence; in a file they are left out and named in the preview.
- **Import** has two steps and keeps nothing between them, like an award file: the preview's `stamp` is a hash of the new entries; sent again with it, the file is read again and added only if it would add exactly that (else 409 with the new preview). Files go through `upload.py`'s size checks and its one-file-at-a-time lock.
- **Hidden until opened:** without `?show=1` every address is masked by the service (`j•••@site.example`), the history too. The page asks for the full list only on **Show entries**, and forgets it on **Hide entries** and when Settings is left.
- **Names:** `app.block_names()` gives the names, and nothing else, of the people in either table.
- Entries and file names are never logged.

## Results

`web/results.py`, `web/notes.py`, `jobs.queue_pass` and `Jobs.retry`/`refresh`; routes in `web/screens.py`; the page is `webui/src/views/Results.tsx`, `Websites.tsx`, `Mailing.tsx`, `ResultsAsk.tsx` and `results.ts`. A search's results come from one evaluation (`eligibility`, as on the desktop): its websites and its recipients, the addresses that passed every protection.

- **Two views:** Websites (one row per site: status, every address with its state and page, contact pages, sources, the note, Checked) and Mailing list (one row per recipient, with a tick). **View emails** and **View website** jump to the other view and point at the related rows, also those the filters hide; **Back** puts the view, filters and highlights back. No jump changes a tick.
- **Ticks** are the page's memory per search (`session.results`): they last across tabs and reloads while the page is open, an address that comes back keeps its tick and a new one takes `selected_by_default`. They are sent only to preview an export (all of them, also those the filters hide).
- **Exclude / Include** (`POST /api/runs/{run}/exclusions`, at most 5,000 addresses) write `run_exclusions`: only the search's own recipients, lower case, one search only. Excluding unticks. Blocking from the Mailing list uses `/api/blocks` (an address, or `@domain` after asking; a free-mail domain is refused on the page and by the service).
- **Notes in plain words:** `notes.plain` turns export's note into sentences for the page only (`blocked: <url>` is "<url> refused our server.", a dead domain says why, "could not be checked" is not called dead). The CSVs keep export's wording.
- **Refused:** a website whose homepage turned our server away (`refused`, from its `blocked:` note) can be filtered, and `GET /api/runs/{run}/refused.csv` saves them as a list the desktop reads (`refused-<name>.csv`, the same columns and checks as a review's website list). A homepage refused during a refresh of a site that already has a result doesn't count.
- **Retry and Refresh** of a finished search (`POST /api/runs/{run}/retry` and `/refresh`, `{urls: [...] | null}`, an `Idempotency-Key`) run `runstate.prepare` on the search inside the jobs' lock (`queue_pass`, with `_bound`, so an older stored result can't satisfy a refresh) and start a new job of the run. As on the desktop, Refresh also queues failed sites. A site whose last paid call is `unknown` is left out: only "ask again" queues it. Refused while the search is going; a press counts against the start limits with new searches (`reviews.check_starts`), also one that costs nothing. `actions` in the results gives the counts for the buttons, 0 while a job runs.
- **Before either starts** the page asks with `POST /api/runs/{run}/pass-preview`, which writes nothing: `websites` to visit or send to Claude, with the cost estimate for those only, and `updated`, sites that only take a newer result already stored (free; such a press still starts a job, which ends at once).

## Exports

`web/exports.py`, `web/export_routes.py`, `web/sheets.py`, `migrations/0010_exports.sql`; the page is `webui/src/views/Export.tsx` and `exports.ts`. The rules are the desktop's (`eligibility.chosen`, `mailing_rows`, `report_rows`); the steps are made safe for three people and a database.

- **Preview** (`POST /api/runs/{run}/export-preview`, the ticked addresses, at most 20,000): the totals, what is left out and why, and `again`, how many were exported before. It is stored (`app.export_previews`: the exact addresses, sorted, and the numbers) and used once. Mail domains come from the stored checks; nothing is looked up. Previews older than a day go at the next one.
- **Confirm** (`POST /api/exports`, `{preview}`). First, outside any lock and transaction, the chosen addresses' mail domains whose answer is older than the preview are looked up again, 15 seconds at most; if some are left the reply is 202 `{checking: n}` and the page asks again. Then one transaction: the protection lock (781204, as `app.change_blocks`), the search's `app.runs` row `FOR UPDATE` (so no retry or refresh starts meanwhile; never the jobs' lock 781203 after it), and the list, exclusions, domains and earlier exports read again. If the sorted addresses or any number differ, nothing is written: the old preview points at a new one, and the reply is 409 with it. Otherwise the file's text, `app.exports`, `app.export_recipients` and the fingerprints are written together, so there is no half-finished state. The same confirm again answers with the export it made (200). A domain that doesn't answer counts as a problem, so its address drops out and the numbers change.
- **Download** (`GET /api/exports/{id}/file`) reads the list again and compares `scrub(text)` with the text. If the list now covers anything in the file, the file is withdrawn for good (410), and a new preview is needed. Downloading records nothing. Texts are deleted 7 days after the export, when their owner next looks or at the daily clean-up. `GET /api/runs/{run}/exports` lists a search's exports.
- **Previously exported:** a person's own earlier export shows "Exported on" and its date (in their time zone); someone else's shows only "Previously exported", from `app.export_digests`, which holds an HMAC-SHA256 of each exported address (lower case) under `EXPORT_DIGEST_KEY` and nothing else. The app's role can't read that table; `app.known_digests` answers which of the given fingerprints exist, and the service asks only about its own search's addresses. Both start unticked and can be ticked again. **Without the key, exporting is refused** (409); the report and results still work. The key must never change, or the old warnings are lost.
- **Refused while the search is going**, as on the desktop.
- **The website report** (`GET /api/runs/{run}/report.csv`, `websites-<name>.csv`, export's columns) records nothing.
- **Every web CSV goes through `sheets.csv_text`**: every cell scrubbed with the list, and a cell starting with `=`, `+`, `-`, `@`, a tab or a line break gets a leading `'` (a spreadsheet would run it), except the mailing list's email column, which HyperMail reads as it is. An address starting with `+`, `-` or `'` is moved to check by hand before evaluating (`workspace._rows`), so it is in no file.
- Addresses, file texts and the key are never logged.

## The daily clean-up

`web/cleanup.py`, `migrations/0011_cleanup.sql`; `POST /internal/cleanup`, with a Google identity token of the watchdog's account made for that address. What the app does anyway when somebody looks, for everybody and once a day (each call wakes the database). Cloud Scheduler calls it at 4:00 New York time (`deploy/pilot.sh schedule`).

| What | Goes after |
|---|---|
| Text of the pages read (`app.sites.markdown`) | 90 days, not while an unfinished search has the site |
| Texts of exports | 7 days; the record stays |
| Export previews | 1 day |
| Lists never started | 30 days |
| Awards being added, untouched | 14 days |
| Sessions | when they no longer work |

- **Results stay**, and reusing them needs no text. A site whose text is gone isn't visited a second time for its contact page.
- **A site still waiting for its analysis is read again.** Retry, Resume, "ask again" and new searches all come to `Jobs._search_step`, which puts such a site back to be crawled.
- Each person has a transaction of their own, under row security and the jobs' lock. If one fails, the others are still done, and the answer is 500 so that it is called again. Deactivated people's rows age like anyone's. Only numbers are logged.

## Backups

`web/backup.py`, `deploy/backup.Dockerfile`; the job `backup`, started every day at 4:10, ten minutes after the clean-up, so that the database wakes once. Neon's own history (7 days) is the first way back; these copies are for when Neon itself, or the account there, is the trouble.

- **What:** one `pg_dump` of everything, as `crawler-<UTC time>.dump` in the bucket `<project>-backups`. It is uploaded only if it opens and lists the tables that matter, and counts only if Google's size and checksum are the same.
- **Private:** the bucket allows no public access. The job's account can add a copy, and not read, replace or delete one. **Copies hold real contacts**, also what the app has deleted since, for up to 28 days; then the bucket deletes them for good.
- **Its login**, `crawler_backup`, reads everything and can write nothing. Without `BYPASSRLS` the dump fails rather than leave rows out. It uses the direct address, not the pooled one.
- **Not in it:** the secrets. **The export key (`web-export-digest-key`) must be kept somewhere else too**: without it the fingerprints in a copy are worthless.
- Raise the image's PostgreSQL together with Neon's: `pg_dump` refuses a newer server.

```sql
-- once per database, as its owner; then store the login's address as the secret backup-database-url
CREATE ROLE crawler_backup LOGIN BYPASSRLS PASSWORD '<generated>';
GRANT pg_read_all_data TO crawler_backup;
ALTER ROLE crawler_backup SET default_transaction_read_only = on;
```

**Restoring** into an empty PostgreSQL 18. The two roles must be there first, because the copy names them: `neondb_owner` (a new Neon project has it) and `crawler_app`.

```bash
gcloud storage cp gs://<project>-backups/<newest>.dump .
psql "$NEW_DATABASE" -c "CREATE ROLE crawler_app NOLOGIN NOBYPASSRLS"
pg_restore --list <newest>.dump | grep -v "DEFAULT ACL" > list     # leaves out rules about Neon's internal roles
pg_restore --no-owner --exit-on-error --single-transaction --use-list list --dbname "$NEW_DATABASE" <newest>.dump
python3 -m author_crawler.web.migrate     # with MIGRATE_DATABASE_URL: says that nothing is left to do
```

Tried on 27 December 2026 with a copy of the test side, into a plain PostgreSQL 18 and a new database on Neon: every row, policy, grant, function and constraint was there. `pg_dump` and `pg_restore` are in the image `postgres:18`.

Then the logins (here and under Storage), their secrets, and a deploy.

**Going back to a moment before**, within Neon's 7 days, is quicker: one second on the test side, the address stays the same, and the state from before the restore is kept as a branch. That branch has no server of its own until it is given one.

```bash
neon branches restore production '^self@2026-12-27T21:30:00Z' --preserve-under-name before-restore --project-id "$NEON_PROJECT"
neon branches add-compute before-restore --type read_only --project-id "$NEON_PROJECT"
```

**The do-not-email list must never go backwards.** After either way, and before anybody exports, add what is newer than the restored state (`web/catch_up.py`; entries and export fingerprints; it removes nothing and prints numbers only). `--dry-run` says how much it would be:

```bash
OLD_DATABASE_URL="$(neon connection-string before-restore --project-id "$NEON_PROJECT")" \
MIGRATE_DATABASE_URL="$(neon connection-string production --project-id "$NEON_PROJECT")" \
  python3 -m author_crawler.web.catch_up
neon branches delete before-restore --project-id "$NEON_PROJECT"     # once everything is right
```

If Neon itself is lost there is no newer state: what came after the copy has to be put on the list again by hand.

## Alerts

`deploy/pilot.sh alerts` makes an email channel (to `ALERT_EMAIL` in the settings file, else the gcloud account) and the three policies in `deploy/alerts/`: a job failed; the service gave more than two server errors in ten minutes; a daily task couldn't be started. They name no person, address or website. Running it again updates them. A search that somebody stops counts as cancelled, not failed, and sends nothing; nor does a container that finds its attempt is no longer its own (exit status 0, outcome `superseded` in its log).

There is no uptime check: it would call from three regions day and night and keep starting the service. Alerts don't stop spending.

## Sharing awards

`web/shelf.py`, `migrations/0008_award_history.sql`; routes under `/api/awards`. The rules for files are `sharing.py`'s, as on the desktop.

- **Everyone may change the library, and every change can be undone.** Each one is a new row in `app.award_versions`, made from the version the person had on screen (409 with the award as it is now, or `null` if it has gone). Restoring adds a version too.
- **An award file** holds the setup only: no websites, contacts, costs or names.
- **Import** has two steps and keeps nothing between them: the page sends the file again with the choice and the preview's `stamp`. If the file or the library is no longer what the preview showed, nothing is saved and a new preview comes back.
- **The same file twice** adds nothing: an award that equals the file under another id counts as there, and so does one whose winners pages already include the file's. **Keep both** never takes an id that was ever used.
- **A file is a stranger's.** Whatever is odd about it is a 422 that names the file; nothing about it is logged. Beyond the desktop's checks it refuses characters Postgres can't hold, very long texts (the private-data check is slow on them), definitions over 1.9 MB, and a recipe given as text, which `load_recipe` would read as a path.
- **Removing** hides an award that isn't built in. What people collected from it stays theirs, and can be looked at, reviewed and saved. A built-in award that was changed goes back with **Restore the built-in version**.
- **Names:** a person can read only their own row in `users`, so `app.award_changer` gives the name of who made a version, and nothing else.

## The page

`webui/`: React and TypeScript, built by Vite into `src/author_crawler/web/static/app/` (not in git; `deploy/web.Dockerfile` builds it). Without it the service shows the plain page in `web/static/`. Its routes are in `web/screens.py`. The words for each state are in `webui/src/words.ts`, the choices before a search in `review.ts` and before a collection in `awards.ts`, starting one in `start.ts`, polling in `jobs.ts`.

- **Lists:** an upload is read by `ingest.read_list`, kept as a review (`migrations/0005_reviews.sql`) and thrown away. `web/upload.py` bounds what a file can cost: 5 MB, 5,000 websites, and limits on what a workbook unpacks to. 20 unstarted lists, 10 starts an hour and 30 a day; lists go after 30 days.
- **Starting:** the page sends back the review's `stamp`. If anything the person decides on has changed, nothing starts and they see the new numbers. A review gives one search, however often it is started. Choices that cost money are dropped, not stretched, when more websites fall under them.
- **`starting`** in a job: its container hasn't reported yet. The page says "Starting…" and how long that takes, at every step.
- **Polling:** every 5 seconds while a search is going and the page is visible, otherwise never, so an open page doesn't keep the database awake.
- **Results** look mail domains up as they are read (15 seconds at most per request, the page asks again). Until a domain is answered its addresses are `unverified`. An address on the do-not-email list is `listed`. Views, ticks, retry and refresh: see Results above; saving files: see Exports.
- **Do-not-email list:** in Settings. Its ticks are its own memory (`session.blocks`), never the award library's. Every change drops the remembered results, so Results shows the new state.
- **Award library:** `#/awards`, `#/choose` and `#/collection/{job}`. The page always sends the ticked editions themselves, with the version of each award that was on screen. If somebody changed one since, nothing starts and the person is told, also when the change arrives by itself. A count always says what it counts: a collection's websites are unique, so its editions don't add up to it.
- **Adding an award:** `#/add` and `#/add/{discovery}`; the rules are in `adding.ts`. Answers and corrections not sent yet are kept in memory per question and per result, never applied to another. **Approve and save** waits until every correction is checked. Addresses from a site are text, never links.
- **Sharing:** `#/import`, and in an award's Details the file, the history and removing; words in `sharing.ts`, changes in `start.ts`. An award that somebody removed while it was ticked, planned or open is dropped with a sentence (`settle` and `drop` in `awards.ts`).

- **Looks and use:** every screen passes `axe` (contrast, names of controls, headings, sizes of targets) in light and dark, at 1000×700, 720×520 and 390×800, and the main ways through work with the keyboard alone (`tests/web`: `looks_right`, `test_keyboard_page.py`). `axe-core` is for tests only.
- **The keyboard's place** (`focus.ts`): a button that is switched off while its request runs, or that vanishes with what it did, would drop the focus to the top of the page. One watcher puts it back, or on what was around it. Explicit focus calls win. A new button needs nothing for this; one that opens something in its own place uses `useReturnFocus` (`ui.tsx`).
- **Names of controls** contain the words one sees, first (`Exclude me@…`), for people who speak to their computer.

```bash
cd webui && npm ci --ignore-scripts
npm run typecheck && npm test && npm run build
python3 dev/mock_server.py            # the page with made-up answers, for looking at it
# in real browsers against the real service (needs the built page; skips a browser that doesn't open):
TEST_DATABASE_URL=... python3 -m pytest tests/web -q -rs
```

Playwright 1.55's Firefox doesn't open on macOS 27, and 1.56's hangs; 1.66.1's works, in a separate environment. Don't upgrade the project's: it decides the crawler's browser.

## Sign-in and keys

`web/main.py` is the service; `web/api.py` its routes; `web/static/` a plain page until React arrives.

- **Who:** at most three active people, enforced by a trigger. They are managed with `web/people.py` and the owner's connection; the service can't change the list. The first Google account to sign in with an approved address keeps it.
- **Google:** authorization code flow with PKCE, state and nonce. The address must be verified and one Google speaks for (Gmail, or the account's own Workspace domain).
- **Sessions:** a random token in a signed `__Host-` cookie; the database has only its hash. 14 days, or 7 unused. Deactivating someone ends theirs at once. A made-up cookie is refused without waking the database.
- **Changes** need our own header and origin. A strict content policy is on every reply, and no reply or log repeats what was sent.
- **Claude keys:** one Secret Manager secret per person (`claude-key-1..3`). The service's account may add and destroy versions, not read them, and there is no code to read one. A new key is checked with Anthropic's free model list before it is stored. Someone who takes over a slot starts without a key.

To set up, once (the owner's connection is never given to the service):

```bash
MIGRATE_DATABASE_URL=... python3 -m author_crawler.web.migrate
MIGRATE_DATABASE_URL=... python3 -m author_crawler.web.people add      # asks for the address and the name
# then the service's login (see Storage), PROJECT, BASE_URL and GOOGLE_CLIENT_ID in the environment's
# settings file, and setup, build, deploy (see Deploying)
```

## Isolation

`browser.isolate(proxy)` switches a process to isolated mode, for the worker only. No flag or environment variable switches it off.

- **Sandbox.** crawl4ai always passes `--no-sandbox`. `browser.open_crawler` removes it and turns on Playwright's `chromium_sandbox`. The rest of the launch is the desktop's, so pages see the same browser.
- **Network.** `web/netguard.py` is a proxy on the loopback address that every page load goes through, in the browser and in `requests`. It resolves the name itself, refuses it if any address isn't public, and connects to the address it checked, so a redirect, a subresource or a name that changes its answer can't reach the machine, a private network or the metadata address. Only ports 80 and 443.
- **UDP.** QUIC and WebRTC would go around the proxy. Full Chromium obeys only `--webrtc-ip-handling-policy` and the headless shell only `--force-webrtc-ip-handling-policy`, so both are passed (found by the check below). Loopback addresses are sent to the proxy explicitly, because an environment variable can switch off Playwright's own rule for that.

Known limits: Chromium opens at most 32 connections through one proxy, so ten sites at a time may be slower than on the desktop (to be measured in the pilot). Certificate errors are ignored, as on the desktop.

```bash
docker build -f deploy/crawl.Dockerfile -t author-crawler-crawl:dev .
# A hostile page in the real browser: tries every way out, and looks at the sandbox from the outside
docker run --rm --security-opt seccomp=deploy/seccomp-chromium.json \
  -v "$PWD/tests/container:/checks:ro" author-crawler-crawl:dev python3 /checks/check_isolation.py
```

Docker's default seccomp profile blocks the user namespaces the sandbox needs; `deploy/seccomp-chromium.json` is Playwright's published profile, for local use. Cloud Run's jobs allow them as they are (tested in the pilot). Production never runs without the sandbox.

## The crawl job

`web/worker.py` claims an attempt, runs the existing `crawl()` (or `rescan()`, a collection or a discovery) on a scratch database with only that attempt's sites, and sends each site as it finishes; the calls are in "The containers of a job". Every claim raises the attempt's *generation*, which locks out a worker that was killed or replaced. A blocked site is sent only after the slow second pass has had its try, and one that was still blocked when the job was stopped is left for the next attempt.

A stop (from a reply, or SIGTERM) sends what is finished within 8 seconds; Cloud Run allows 10. Logs carry counts, never site names: `main()` lets only the job's own JSON lines and scrubbed records out, because libraries put addresses in their error messages. The data limit (`max_bytes`) ends the job as failed, and sites that failed because of it are tried again on resume.

Known: the attempt's token is readable in the job's settings by people with access to the Google Cloud project, and by other processes of the same user in the container. It is refused once the attempt has ended.

```bash
# Tests that need Postgres are skipped without TEST_DATABASE_URL
docker run -d --rm --name crawler-test-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:18
pip install -e ".[dev,web]"
# Thousands of short connections: with several of these at once macOS runs out of ports and
# "server closed the connection unexpectedly" appears. Run fewer, or wait half a minute.
TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres python3 -m pytest tests -q -rs
```

## Deploying

Costs money and creates cloud resources: only with the owner's go-ahead. `--dry-run` prints every command without running it.

There are two environments, each with a Google project and a Neon project of its own, so nothing done to the test side can reach real contacts. The names inside them are the same.

| | Settings (untracked) | Made-up sites (`FAKE_AUTHORS_URL`) | Images |
|---|---|---|---|
| `--env test` | `deploy/test.env` | yes | built here |
| `--env production` | `deploy/pilot.env` | `deploy` refuses | copied from test, unchanged |

```bash
deploy/pilot.sh --env test setup         # APIs, image store, accounts (the crawl one has no permissions), secrets, the watchdog's queue
deploy/pilot.sh --env test build         # amd64 images; test only
deploy/pilot.sh --env test deploy        # the web service and its jobs; prints the service's address
deploy/pilot.sh --env test check         # the isolation check, on Cloud Run
deploy/pilot.sh --env test schedule      # the daily clean-up and backup (after a deploy)
deploy/pilot.sh --env test alerts        # emails when something fails
# once it has been tried there:
deploy/pilot.sh --env production promote # the same images, compared by digest
deploy/pilot.sh --env production deploy
deploy/pilot.sh --env production check
deploy/pilot.sh --env production rollback pilot-web-000NN-xyz   # that revision again, and its jobs
deploy/pilot.sh --env test teardown      # removes everything above but the backups and alerts
```

- **Settings come only from the file**, never from the shell, so a value left over from one environment can't steer the other. The script stops if both files name the same project. In a git worktree it uses the main checkout's files.
- **Images** are tagged with the commit; `IMAGE_TAG=...` picks another. Production refuses uncommitted code (`-dirty`). It keeps the five newest versions, test the two newest.
- **Rolling back** works because migrations only add. No job should be unfinished. Production can go back to `pilot-web-00010` at the earliest: older ones need secrets that are gone. Revisions keep their own settings, so 00010 to 00012 also bring `/fake/` back. Cloud Run keeps a revision's image by its fingerprint only; the script looks up which commit that was. Tried on the test side on 27 December 2026 with somebody signed in: under half a minute. The next `deploy` sends traffic to its new revision again.
- **Never make the test database from a branch of production** once real contacts are in it.

### Stage 4 live

Done on 27 December 2026 from the owner's Mac, in two steps, each action with the owner's go-ahead: 4.0 and 4.1 (migration 0009), built from a worktree at that commit because `main` already held the rest; then 4.2 and 4.3 (the secret `web-export-digest-key`, migration 0010). Each migration was rehearsed on a temporary Neon branch first, as the app's role too, and the branch deleted. The isolation check passed after both. The owner tried the do-not-email list, and a made-up search from upload to download.

- **Trying an export with made-up sites:** their addresses are `@author<n>.example`, which the mail check rightly calls dead, so the mailing list is empty. For the trial those domains' rows in `app.domain_checks` were set to `''` with `checked_at` a day ahead (confirming looks up any answer older than the preview), and deleted afterwards.
- **Not tested:** importing the file into HyperMail (nobody at hand has access).
- **Deleted the same day**, with the owner's go-ahead: the old pilot's job, two secrets and two tables, and all made-up data.
- **Before real contacts go in:** the owner's say-so. Neon's history window is 7 days (checked).

With `FAKE_AUTHORS_URL` set, the service also serves made-up author sites and awards under `/fake/` (`web/madeup.py`), for trying things without visiting anyone. A production service must not set it (`deploy/pilot.sh` refuses). The names still say "pilot", from how it began.

### Stage 5 live

As of 1 January 2027. The last verified production deployment is `4351bb2`.

- Test and production are apart. The production isolation check passed 13 of 13.
- The daily clean-up is scheduled for 4:00 and the backup for 4:10, New York time. A first production backup was made.
- **Not verified since:** that the nightly backups and clean-ups keep succeeding, the service's present health, and the running costs.

## Pilot results

Cloud Run in us-central1, Neon Free in Ohio, made-up sites, 24 December 2026.

| Question | Result |
|---|---|
| Does Chromium's sandbox work? | Yes: non-root, two jobs at once, every isolation check true. |
| Is the metadata address out of a page's reach? | Yes. The container itself can reach it, the hostile page can't. |
| Two crawls at once, 60 sites each, 10 at a time | Both complete (58 crawled, 2 missing on purpose). 42 seconds of work for the undisturbed one. |
| A cancelled job | 29 of 60 were final; the next job claimed the other 31. 60 reports for 60 sites. |
| Start-up | About 20 to 50 seconds from the request until the job claims its sites. |
| Idle | No billed time after the jobs ended. Neon suspended itself 5 minutes after its last use. The web service kept two unbilled idle instances for a while. |
| Image storage | About 0.7 GB for the crawl image; versions share most of it. |

Found and fixed: a cancelled job's log named the page it was loading.

## Live comparison

100 random author sites from collected award lists, visited at the same moment from the owner's Mac (home connection, local container) and from Cloud Run, without Claude. The page text was deleted afterwards.

| | Mac | Cloud Run |
|---|---|---|
| Read properly | 89 | about 78 (after a slower retry of the failures) |
| Refused: a bot wall, or no connection at all | 0 | about 11 |
| Dead or broken on both sides | 11 | 11 |

That is over the 5-point line, hence the decision above. It is one sample, so the true gap may be 6 to 19 points, and the two sides also differ in processor type.

- **Walls that `check_page()` doesn't know** ("Performing security verification", "Checking the site connection security", "your request is being verified") were stored as the author's page. The `blocked` count alone said 2, not 11.
- **Failures under load:** at 10 sites at a time, about 10 sites failed on Cloud Run (mostly `ERR_SOCKET_NOT_CONNECTED`) and loaded at 3 at a time. 153 seconds and 2.0 GB there, against 64 seconds on the Mac.

Both are dealt with in 0.3. `check_page()` knows the three walls, for the CLI and desktop too. A hosted job crawls 4 sites at a time (`HOSTED_CRAWL_CONCURRENCY`) and tries a homepage that lost its connection once more at the end. Measured with heavy made-up HTTPS sites and the real worker:

| Processors, sites | At a time | Failed | Seconds | Peak memory |
|---|---|---|---|---|
| 2, 30 | 10 | 0 | 104 to 118 | 2.9 to 3.2 GB |
| 2, 30 | 4 | 0 | 74 to 76 | 1.4 GB |
| 1, 20 | 10 | 8 to 20 | 75 to 122 | 2.7 to 2.9 GB |
| 1, 20 | 4 | 0 | 99 | 1.4 GB |

Moving the proxy to its own thread or process shortened its waits and saved no site, so it stayed where it is. The exact Cloud Run errors were not reproduced locally, but a second visit to the same 100 sites from Cloud Run with these changes had none of them: about 80 read in one go, about 9 refused, 361 seconds (the refused ones are retried slowly, one at a time), 1.8 GB. The slower second try got past none of the walls that had refused Google before.
