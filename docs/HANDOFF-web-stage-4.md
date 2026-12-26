# Web app, Stage 4: handoff from PR 4.1 on

Written 25 December 2026. **This file is all a new session needs to finish Stage 4**, together with `CLAUDE.md` and `docs/WEB.md`: the approved plan (part A), the contract for the next PR (part B), the design for the PRs after it (part C) and the ways of working (part D). The owner approved the plan on 25 December 2026, so building starts at once, without planning it again.

This repo is public: no secrets, project ids, service addresses or personal details here or in any PR. Take this file out in the last PR of Stage 4.

## Start here

1. Check that **PR #35 (Web 4.0)** is merged: `git fetch && git log origin/main -3`. This file came with it, so if you read it on `main`, it is.
2. Read `CLAUDE.md` (all "Hosted" paragraphs) and `docs/WEB.md`. They describe how everything works today.
3. Set up (below), run the whole test suite once and compare with the counts below.
4. PRs 4.1 and 4.2 are merged. Do **PR 4.3**, each from a new branch off an up-to-date `main` (or the branch name the cloud session is told to use). Write each one's contract first, like part B, from part C.

## Where things stand

- Stages 0 to 3 are merged and live on the test service. The live image is `768a2b2`, with migrations 0001 to 0008. **Nothing from Stage 4 is live**, 4.0 included.
- The Stage 4 plan is approved (part A). Approval covers building 4.0 to 4.3, no more.
- 4.0 is done: `web/pilot.py` and the old container contract are gone, `web/madeup.py` serves the made-up sites only where `FAKE_AUTHORS_URL` is set, `worker.JobCoordinator` is now `worker.Coordinator`.
- 4.1 is done: the shared do-not-email list (`web/blocks.py`, migration 0009, Settings section), applied to results and the websites file. Not live: the first live step (4.0 and 4.1 together: rehearse 0009 on a Neon copy, apply it, build, deploy) needs a session on the owner's Mac.
- 4.2 is done: Websites and Mailing list views, ticks, exclusions, blocking from Results, retry and refresh with their cost, the refused websites' file ("Results" in `docs/WEB.md`). It needs no migration and must not go live without 4.3.
- 4.3: nothing is written yet; design in part C. 4.2 left these to it: `previously_exported` is always `null` in results, the export area says "Exporting comes with the next version.", and an excluded address can be ticked again on the page (as on the desktop, where `eligibility.chosen` takes any eligible recipient the selection names).
- No real contacts are in the web app, and none may go in before 4.3 is live and the owner says so.

## What a cloud session can and can't do

| Can | Can't: leave it for a session on the owner's Mac |
|---|---|
| Write code, tests and docs, run every test, push a branch, open a PR | Anything live: `deploy/pilot.sh`, `gcloud`, `neon`, live migrations. The settings (`deploy/pilot.env`, `.neon`, `.env`) exist only on the Mac |
| Use made-up sites and a local Postgres | The owner's design kit: what matters from it is in parts B and C |

**Don't ask the owner for keys, connection strings or cloud settings to get around this.** When 4.1 is merged, say that the first live step is due and that it needs a session on their Mac. It covers 4.0 and 4.1 together: rehearse migration 0009 on a Neon copy, apply it, build, deploy. The work on 4.2 can go on meanwhile.

## Set up

```bash
pip install -e ".[dev,web]"            # Python 3.11 or later; 3.13 on the Mac
python3 -m playwright install --with-deps chromium webkit firefox    # keep the project's Playwright at 1.55
cd webui && npm ci && npm run typecheck && npm test && npm run build && cd ..   # Node 22; build before tests/web
docker run -d --rm --name crawler-test-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:18
export TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres
```

- Live is Postgres 18. Without Docker, install Postgres another way and prefer 18; if only an older one is available, say so in the PR.
- **Without `TEST_DATABASE_URL` the most important tests are skipped, not failed.** Always read the "skipped" count.
- `tests/ui` and `tests/web` skip a browser that doesn't open. If downloads are blocked, say which browsers weren't tested. Firefox didn't open on the Mac's macOS with 1.55; on Linux it should.

**Counts after 4.2:** 1,464 unit and integration (1,172 without Postgres, 292 with it), 76 desktop UI, 95 page tests (`npm test`), 44 browser tests in Chromium. WebKit and Firefox (16 each) were not run for 4.1 or 4.2: a cloud session can't download Playwright's browsers, so `tests/web` falls back to the Chromium in `/opt/pw-browsers` and skips the other two. Run them on the Mac.

Suites, each under 2 minutes on the Mac, and at most two that use the database at once:
```bash
env -u TEST_DATABASE_URL python3 -m pytest tests/unit tests/integration -q --ignore-glob='tests/unit/test_web_*'
python3 -m pytest tests/unit/test_web_madeup.py tests/unit/test_web_worker.py tests/unit/test_web_workspace.py tests/unit/test_web_jobs.py -q
python3 -m pytest tests/unit/test_web_shelf.py tests/unit/test_web_collect.py tests/unit/test_web_store.py -q
python3 -m pytest tests/unit/test_web_adding.py tests/unit/test_web_screens.py tests/unit/test_web_api.py tests/unit/test_web_work.py -q
python3 -m pytest tests/unit/test_web_blocks.py tests/unit/test_web_results.py tests/unit/test_web_notes.py -q
env -u TEST_DATABASE_URL python3 -m pytest tests/ui -q
python3 -m pytest tests/web/test_page.py -q          # and test_awards_page, test_adding_page, test_sharing_page, test_blocks_page, test_results_page
```

---

# Part A. The approved plan

## Stage 4: results, do-not-email protection and exports

### Context

Stages 0 to 3 are merged and live. People can run searches in the web app, but can't choose or save addresses, and nothing stops a blocked person from being emailed: `web/results.py` and `web/reviews.py` pass an **empty** do-not-email list on purpose, waiting for this stage. Until Stage 4 is live, no real contacts may go into Find contacts.

**Done when:** two exports and a new block race each other, the later export has to be confirmed again, no blocked address gets out, and nobody learns whose search an address came from.

`main` is at `768a2b2`, level with GitHub, no open PRs (checked 25 December).

**Your decisions**
- Sites that refuse Google: a filter and a list to download. No link to the desktop app.
- Do-not-email list: hidden until opened. The history shows names.
- Lists on the web and the desktop stay separate. The spreadsheet formula guard is for web files only.
- Old pilot parts: I recommended taking them out first; that is PR 4.0.

### The PRs, in order

I put protection **before** the mailing list, so no version ever shows a list that ignores blocks. The duplicate warning moves to 4.3, because until something is exported there is nothing to warn about.

| PR | What you get |
|---|---|
| **4.0** Old pilot parts out | No admin entrance and no second database login in the code. The made-up sites stay for testing |
| **4.1** Do-not-email list | A shared list in Settings, applied to every result and file |
| **4.2** Results | Websites and Mailing list views, ticks, exclusions, retry, refresh, refused sites |
| **4.3** Exports | Preview, confirm, download, "Previously exported", formula guard |

#### 4.0 Old pilot parts out

- Move the made-up sites from `web/pilot.py` to a small module of their own. `web/main.py` serves `/fake/` only when `FAKE_AUTHORS_URL` is set, which production won't do.
- Remove the rest of `web/pilot.py`, the routes `/pilot/` and `/internal/attempts/`, `PILOT_ADMIN_TOKEN`, `PILOT_DATABASE_URL`, `deploy/pilot_run.py`, the job `pilot-crawl`, and the old contract in `web/worker.py` (`run`, the parts of `Coordinator` that only it uses).
- **Keep** the isolation check (`pilot-check`) and the service account `pilot-crawl`: the app's own crawl job runs as that account.
- `docs/WEB.md`: 3.4 is "merged (#34), live"; shorten "Running the pilot".

#### 4.1 Do-not-email list

**Storage, migration `0009_blocks.sql`:** `app.blocks` (entry, who, when) and `app.block_changes` (the history). Both shared: every signed-in person can read them. Nobody can write except through one checked function, `app.change_blocks(add, remove)`, as `app.save_award` does for awards. It takes a new "protection" lock that 4.3's exports also take. Names come through a narrow function like `app.award_changer`.

**Service, new `web/blocks.py`:**
- `entries(conn)` is the one way to read the list. `results.py`, `reviews.websites_csv` and `workspace.evaluate_open`'s callers use it. If it can't be read, results and files fail instead of going on without it. A test fails if any result or file path is given anything else.
- Reuse the pure rules in `suppress.py` (`typed_entries`, `is_listed`, `listed_in`, `scrub`). Subdomains are covered, as on the desktop.
- Shared mail services such as gmail.com can't be blocked whole (`FREE_MAIL_DOMAINS`), however they arrive: typed, imported or from Results.
- Import takes .csv, .txt or .xlsx through `upload.py`'s size checks first, then `suppress.imported_entries`. It shows what would be added before adding it.

**Page, Settings:** count, add box, import, partly hidden entries, **Show entries**, search, select, remove with a question that says what it does, and the history. The service sends full entries only when they are asked for. Selecting here never touches award ticks, nor the other way round: the regression test owed from the desktop's bug.

#### 4.2 Results

- **Two views from one evaluation**, as on the desktop: **Websites** and **Mailing list** (one row per address: tick box, type, warnings, **View website**), with **View emails** and **Back**. Extend `results.results` with `recipients`.
- **Counts beside the export area:** "3 selected, 2 hidden by filters". View, filters, ticks, sorting and scroll survive changing tabs (`ResultsMemory` in `context.ts`).
- **What each action reaches, in words, and how to undo it:** unticking (this export), excluding (this search), blocking an address and blocking a domain (every search of all three). Excluding uses the existing table `app.run_exclusions`; blocking uses 4.1's function.
- **Retry failed** and **Refresh** for a finished search: new `Jobs` methods beside `retry_unknown`, using `_start(before=…)`, `runstate.prepare` in a workspace and the existing start limits. The page shows how many websites and the likely Claude cost before anything starts. A site that may already have been charged is never retried this way; it keeps its own "ask again".
- **Refused our server:** a filter for sites whose homepage was `blocked:`, and **Save these websites** as a list that the desktop app can read.
- Notes in plain words instead of "check_emails: not for bulk sending", in the web layer only.
- The page says exporting comes with the next version. 4.2 isn't put live without 4.3.

#### 4.3 Exports

**Storage, migration `0010_exports.sql`:**
- Private: `export_previews`, `exports` (with the file's text for 7 days) and `export_recipients`.
- Shared: `export_digests`, only a keyed fingerprint of each address. No person, date or search. The app's role can't read the table: one function answers yes or no for fingerprints, and the service only asks about addresses in the person's own search. No route takes an arbitrary address.
- The fingerprint key is a new secret, made like the cookie secret in `deploy/pilot.sh setup`. It must never change, or old warnings are lost.

**How an export goes, new `web/exports.py`:**
1. **Preview** the ticked addresses: totals, what is left out and why, hidden ones included. Refused while the search is running, as on the desktop. Stores the exact addresses, not only the numbers.
2. **Confirm.** First, outside any lock, the mail domains of those addresses are looked up again, in rounds if there are many. Then, in **one transaction** holding the protection lock and the search's row: blocks, exclusions, domains and earlier exports are read again. If the addresses or numbers differ, nothing is written and the new preview is shown. Otherwise the file, the record and the fingerprints are saved together.
3. **Download.** The list is checked again every time. If it now covers anything in the file, that file is withdrawn for good and a new preview is needed. Downloading again records nothing.

Because the file lives in the same database as the record, there is no half-finished state to repair. Confirming twice, or after a lost connection, gives the same export.

- **Previously exported:** starts unticked, can be ticked again. Your own shows the date; the others' shows only the words.
- **Website report** is a second, quieter button. It and the website lists record nothing.
- **Formula guard**, in every web CSV: a cell starting with `=`, `+`, `-`, `@`, a tab or a line break gets a leading `'`. The email column is never altered, for HyperMail; the rare address starting with `+` or `-` is shown as "check by hand" and left out.
- Every cell goes through `suppress.scrub`. The page says "Saves a CSV. No email is sent."

### How I will work

- One PR at a time, from a new branch off an up-to-date `main`. You merge.
- For each PR I write one contract; `implementer` agents write the service and the page side by side. I read every line, write the tests and docs, and send corrections back.
- The desktop app and the terminal commands don't change.

### Checks

**Every PR:** all tests again with exact counts (last: 1,411 unit and integration, 76 desktop, 64 page, 62 browser), bugs planted in throwaway copies to prove the tests catch them, each migration tried on a used database with a non-superuser owner, screenshots at 1000×700, 720×520 and phone width in light and dark, and a search of the diff for private details.

**The ones that matter most, on real Postgres with three people:**
- Two exports of one address at the same moment: one succeeds, the other must confirm again.
- A block landing between preview and confirm, during confirm, and between confirm and download: the address never gets out.
- One address swapped for another with the same total: the preview is refused.
- A blocked address inside a web address, as `%40`, or on a subdomain: in no file, message or log.
- One person can't read, confirm or download another's export, and no reply reveals who, when or which search.
- Unblocking doesn't re-tick an address that was excluded or exported before.
- The same confirm sent twice makes one export. A failed write records nothing.

**Live, twice, each after asking you:**
1. After 4.1 merges (with 4.0): rehearse on a Neon copy, apply 0009, deploy. You try the list in Settings.
2. After 4.3 merges (with 4.2): create the fingerprint secret, rehearse, apply 0010, deploy. You try a made-up list from search to download.

Once you're happy with the first one, I will ask before deleting the old pilot's job, two secrets, database login and two tables, after looking at what they hold.

### You do

- Merge each PR, and try the two live versions.
- Set Neon's history window to 7 days if you haven't yet (**Settings**, then **Postgres**). I will check the number before real contacts go in.
- When 4.3 is live: import one small made-up CSV into HyperMail to confirm it reads the columns.

### What approving covers

Building the four PRs. **Not** covered, and asked for separately: each live database change and deploy, the new secret, deleting the pilot's cloud parts, removing made-up data, visits to real sites and anything that costs Claude money. Real contacts wait until 4.3 is live and you say so.

---

# Part B. The contract for PR 4.1

Point both implementers at this part.

## PR 4.1: the shared do-not-email list

This repo, branch feature/web-4.1-do-not-email. Two implementers at once in one checkout: SERVICE (src/author_crawler only) and PAGE (webui/ only). This text is the contract. Nobody writes tests or docs, commits, pushes, deploys, touches the other's folder, anything cloud or any real site.
Read first: CLAUDE.md ("Eligibility and export history", the do-not-email parts of "Desktop app", all "Hosted"), docs/WEB.md ("Storage", "Sharing awards", "The page"), suppress.py, eligibility.py, web/{results,reviews,workspace,upload,api,screens,award_routes,shelf,library}.py, migrations/0006 and 0008, webui/src. Same ways, same style, small code. CLI and desktop don't change behaviour; every existing test passes unchanged. The repo is public: made-up `.example` addresses only.

### Idea
One list for all three people. An entry is an address, or `@domain` (which covers its subdomains). It applies at once to everybody's results and files. All three may add and remove; every change is kept with a name. A wrong email is worse than a missed one: whenever the list can't be read, fail, never go on without it.
Exports come in 4.3 and will take the same lock as changes to this list. Adding from the Results screen comes in 4.2 and uses the same service functions.

### SERVICE
**Migration 0009_blocks.sql** (0001-0008 are applied: never edit).
- `app.blocks`: entry text PRIMARY KEY (lower case, 3 to 320 characters, holds one "@", no spaces or control characters: CHECKs), added_by uuid REFERENCES app.users ON DELETE SET NULL, added_at timestamptz.
- `app.block_changes`: id bigint identity PRIMARY KEY, change text ('added' | 'removed'), entries text[] (not empty), changed_by uuid (ON DELETE SET NULL), changed_at. One row for each press that changed something.
- Row security forced on both as on award_versions: any signed-in person reads all rows, nobody writes. crawler_app gets SELECT only.
- `app.change_blocks(p_add text[], p_remove text[]) RETURNS TABLE (added text[], removed text[])`, SECURITY DEFINER as save_award: refuses when nobody is signed in; takes `pg_advisory_xact_lock(781204)` first (comment: exports take it too); adds what is new, removes what is there; writes one history row for each of the two that changed something, with exactly the entries that changed; returns them. An entry in both arguments is an error. Refuses to let the list pass 50,000 entries (own error condition the service turns into a sentence).
- `app.block_names() RETURNS TABLE (id uuid, name text)`: names, and nothing else, of the people who appear in either table; nobody when nobody is signed in. Never an address.

**web/blocks.py** (new; imports nothing from the crawler):
- `entries(conn) -> frozenset[str]`: THE way to read the list. Raises (a clear exception, not an empty set) when nobody is set on the connection, since row security would then show an empty list.
- `check(texts) -> set[str]`: the rules for anything to be added. Uses suppress.typed_entries' pattern rules. An entry `@domain` where domain is in config.FREE_MAIL_DOMAINS is refused: "gmail.com is shared by many people. Block single addresses instead." Also refused: an `@domain` with nothing but a public ending can't occur (the pattern needs a dot) but `@co.uk`-like shared endings must be refused too if that is possible without a new dependency: a short list of the common two-part endings is enough; say in your report what you did.
- `listing(store, user_id, show: bool) -> dict`, `add`, `remove`, `preview_file`, `add_file`.

Shape LIST = {"addresses": n, "domains": n, "shown": bool, "entries": [{"entry": str, "domain": bool, "by": name|null, "you": bool, "at": iso}], "history": [{"change": "added"|"removed", "count": n, "entries": [str, at most 20], "by", "you", "at"}]}.
entries newest first then A to Z, all of them; history newest first, at most 50. When `shown` is false every `entry` and history entry is masked by the service: `jane@site.example` -> `j•••@site.example`; `@site.example` stays as it is. The full address of a masked entry must be nowhere in that reply.

Routes (new web/block_routes.py, registered as the others are; every one needs a session):
- GET /api/blocks -> LIST masked. GET /api/blocks?show=1 -> LIST in full.
- POST /api/blocks {"text": str, at most 20,000 characters} -> 200 {"added": [str], "already": n, "list": LIST in full}. All of it must be valid or nothing is added (422 with the sentence, at most 5 bad pieces quoted, each cut to 100 characters). `added` is what was really new.
- POST /api/blocks/remove {"entries": [str], 1 to 5,000} -> {"removed": [str], "covered": [str], "list": LIST in full}. covered: removed addresses (and subdomain entries) that another entry still blocks. An entry that is no longer there is not an error.
- POST /api/blocks/import, body = the file's bytes, X-File-Name, optional query `stamp`. .csv, .txt or .xlsx, at most upload.MAX_UPLOAD (add the path to the guard in api.py). Use upload.py's checks and its one-at-a-time reading (factor that part of `read` out so both use it; behaviour of `read` unchanged), then suppress.imported_entries. Nothing is stored between the two steps: the page sends the file again.
  - Without stamp: PREVIEW = {"file_name", "addresses": n new, "domains": n new, "already": n, "shared": [free-mail or shared domains left out, at most 10], "examples": [the first 5 new entries, in full], "stamp"}. Domains that check() refuses are left out, not an error. Nothing usable: 422 naming the file, never a folder or a temp path. More than 20,000 new: 422.
  - With stamp: recompute; a different stamp -> 409 {"detail": "The list has changed since you looked. Nothing was added. Check the file again.", "preview"}; else add -> {"added": n, "list": LIST in full}. stamp: a hash over the new entries, opaque to the page.
- Double presses are harmless by nature: adding or removing again changes nothing and writes no history.

**The list applied everywhere (the reason for this PR):**
- results.results: evaluate with `blocks.entries(conn)`. The list used for the evaluation must be read AFTER the mail lookups (which can take 15 s), so a block added meanwhile counts. Domains that only blocked addresses are on need no lookup.
- reviews.websites_csv: website_url_rows(plan, entries). Remove its "no list here yet" comment.
- workspace: `evaluate_open`, `evaluate`, `unknown_domains`, `domains_to_check` take `entries` as a required argument already; leave no default and no caller in src/ that passes a literal empty set. If anything else in web/ writes or returns addresses found on sites, apply it there too and say so.
- The review of a list and starting a search don't change: a blocked person's website is still read; only sending is blocked.
- An error reading the list: the request fails (500/503 as other database trouble), never a result without it.
Logs never hold entries or file names.

### PAGE
Settings gets a section "Do-not-email list" (own file, webui/src/views/Blocks.tsx, logic without React in webui/src/blocks.ts), after "Searches", before "Account".
- Text: "Shared by all of you. Nobody on it is included in anyone's mailing list." Count: "214 addresses and 3 whole domains." Empty: "Nobody is on the list yet."
- Add: a text area "Email addresses or @domains, separated by spaces, commas or new lines", button "Add to list". Hint: "@example.com blocks everyone at example.com, for all of you." After: "Added 2. 1 was already on the list." Errors as the service says them, the text stays. When the text holds an `@domain`, ask first with Confirm: "Block everyone at example.com, for all three of you?" ("these 3 domains: …" for several).
- Import: a file button "Import a list…" (.csv, .txt, .xlsx). "Every email address and @domain in the file is added, whatever column it is in." Preview: "<file>: 120 new addresses, 2 new domains, 4 already on the list." + examples + "Left out, because many people share them: gmail.com." + [Add 122 entries] [Cancel]. Nothing new: says so, only [Close]. 409: the new preview with the sentence as an alert. A lost reply: say that it isn't known whether they were added, and preview the same file again by itself.
- Entries: closed by default. "Show entries" (aria-expanded) asks the service for the full list; until then the page never has a full address (the masked ones aren't drawn unless asked: show the first 5 masked as a hint of what is there). Shown: a search box, "Select all (n)" for what the search shows, rows with a tick box, entry, "Added by Ann, 3 Jan 2027" ("by you", "by somebody"), 200 rows then "Show more". "Hide entries" closes it and forgets the full list and the ticks. Leaving Settings also hides them (hidden again on return) but keeps typed text and a file being imported.
- "Remove selected (3)…", counting also ticked rows the search hides: "3 selected, 1 hidden by the search". Confirm: "Take 3 entries off the list, for all three of you? They can be emailed again from anyone's search. An address left out of a search stays left out." After: "Removed 3." and with `covered`: "jane@site.example is still blocked by @site.example."
- History, closed: "Changes": "Ann added 3 entries, 3 Jan 2027": entries (masked unless shown), "and n more".
- Every reply with a LIST replaces what the page holds; a change by somebody else shows at the next load. After any change drop the remembered results (`session.data` keys `results:*`), so Results shows the new state.
- **The ticks here live in a memory of their own and never touch the award library's, nor the other way round** (this is the desktop's bug; I write the regression test: same names, separate state).
- Result words: an address in state `listed` says "On the do-not-email list" already; check that a site whose only address is listed reads well. Nothing about who blocked it.
- Text only, never HTML; keyboard and focus as elsewhere (Confirm returns focus to what asked); 390 px wide works; light and dark; double presses do nothing.
- Update dev/mock_server.py with these routes, enough to click through every case.

### Report back
What you built, anything in the contract you had to decide or found wrong, and what you ran. Existing suites: `TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres python3 -m pytest <files> -q -p no:cacheprovider` (at most ONE database suite at a time: the other implementer and the main session share the Mac), `cd webui && npm run typecheck && npm test && npm run build`. Prove your half with throwaway scripts in a folder of your own from `mktemp -d`, not in the repo, and delete it at the end. Stop only processes you started, by their id.

---

# Part C. Design worked out for 4.2 and 4.3

Not in the plan's text. Settle details in a contract per PR, like part B.

**4.2 Results**
- `results.results` already sends the whole search at once and the page filters in the browser: keep that, and add `recipients` from the same evaluation (`type`, `publisher_possible`, `sites`, `excluded`, `selected_by_default`, `free_mail`, later `previously_exported`). Never send raw database ids: they are counted across people.
- The desktop's Results screen is the model: `ui/app.js` and "Desktop app" in `CLAUDE.md`. A jump between the views highlights the related rows, shows matches that filters hide, pushes view, filters, sorting and scroll on a stack for **Back**, and never changes a tick. Ticks still there survive a reload; new addresses take their default.
- From the owner's design brief:
  - S2: "Select three addresses and filter to show one. The export area still reports three selected, including two hidden. The preview accounts for all three."
  - S3: explain unticking for this export, excluding from this search, and blocking an address or domain across searches, with how to undo each.
  - S4: return to the same view, scroll position, open groups, selections, filters and typed text after switching tabs twice; never restore an action that no longer fits the data.
  - Count in the right unit: one website may give several addresses. "Saves a CSV. No email is sent." The website report is the secondary action.
- Blocking from here uses 4.1's service functions. Nothing says who blocked an address already on the list, or why it came up.
- **Retry and refresh:** `runstate.prepare(run_id, "retry" | "refresh", urls)` knows the rules and works on a `workspace.open_run` that is then saved. Run it in `Jobs._start(before=…)`, inside the jobs' own lock, as `reviews.start` does for a new search. Leave out sites whose last paid call is `unknown` (`jobs._UNKNOWN`): they keep "ask again" (`retry_unknown`). Need an Idempotency-Key. Apply the limits on starts per hour and day (`reviews.STARTS_PER_HOUR`, `_DAY`). Refused while the search is running.
- **Refused our server:** sites whose `crawl_error` starts with `blocked: ` for the homepage (`crawl._blocked_links`). A blocked contact page alone doesn't count. The file has the columns of `WEBSITE_URL_HEADER` (as `reviews.websites_csv` writes them), so that the desktop app can read it, and goes through `scrub`.
- Notes: build plain sentences in the web layer from what the evaluation gives. `export._note` stays as it is: the CSV and the desktop use it.
- Also left over: stopping a queued search that can't be prepared answers with an error for about 7 minutes.

**4.3 Exports**
- `window_api.export_preview`, `_summary` and `export_mailing_list` show the desktop's rules; `eligibility.chosen`, `mailing_rows` and `report_rows` give the rows.
- **Locks in the confirming transaction:** the protection lock `781204` (the one `app.change_blocks` takes) and `SELECT … FOR UPDATE` on the search's `app.runs` row, because `Jobs._start` updates that row, so no retry or refresh can begin in the middle. Never take the jobs' lock `781203` after `781204`. No DNS lookup inside.
- **Mail domains** count as checked again when their answer is newer than the preview. One request looks up for at most 15 seconds (`results.LOOKUP_SECONDS`); if some are left, reply "still checking, n left" and let the page ask again. A domain that doesn't answer counts as a problem, so the address drops out and the preview has changed.
- The preview is kept in the database (owner, search, exact addresses, summary, time) and used once. The confirm compares the sorted addresses, not only the totals. The same confirm again returns the export it made.
- The file, the event, the recipients and the fingerprints are written in one transaction, so there is no pending state to recover. That is a deliberate simplification of the brief's rule 5.
- **Download:** read the list again and compare `scrub(text, entries)` with the text. If it differs, withdraw the file for good and say that a new preview is needed. Fetch it with a script, not a plain link, so that this message can be shown. File text is deleted after 7 days when its owner next looks; Stage 5 adds a schedule.
- **Fingerprints:** HMAC-SHA256 of the lower-case address with a key of its own (`EXPORT_DIGEST_KEY` from a new secret; not the cookie secret). A definer function takes fingerprints and returns those that exist; the app's role can't read the table. A person's own earlier export shows its date from the private tables; one known only by fingerprint shows "Previously exported" and nothing else. Without the key set, exporting is refused; it never goes on without the warning.
- **Formula guard** in one function that every web CSV uses, also `reviews.websites_csv`: `'` in front of a cell that starts with `=`, `+`, `-`, `@`, tab, or a line break. The email column is never changed. An extracted address can start with `+`, `-` or `'` (`emails._WELL_FORMED`), never `=` or `@`; those starting with `+` or `-` are shown as "check by hand" and are never in a file.
- Exporting is refused while the search is running, as on the desktop (`_idle_run`).
- New shared tables join `SHARED` (or `UNREADABLE`, for the fingerprints) in `tests/unit/test_web_store.py`.

---

# Part D. Ways of working

**The owner's standing instructions:**
- Use AskUserQuestion for a real decision or missing context. Present a plan and wait for approval before building anything that isn't approved yet. Before planning, check that the branch and `main` are level with the remote, and say so if not.
- **Production code is written by `implementer` subagents**, never by the main session. If that agent type isn't there, start a general subagent (model Sonnet) with these instructions: *implement the assigned task within its scope; follow the repo's conventions; no unrelated changes; run relevant checks; leave all test writing to the orchestrator; report changed files, results, blockers and what is left.* Tell it not to commit, push or touch docs.
- The main session writes the contract, reads every line of the diff, writes the tests and docs, runs everything, and sends corrections back to an implementer.
- `python3`, not `python`. Never commit `data/` or `.env`. Only made-up `.example` addresses.
- One PR at a time from a new branch. **The owner merges. Never merge or push to `main`.**
- Each needs its own go-ahead: live database changes, deploys, new cloud resources, visits to real sites, anything that costs money.

**Talking to the owner:** plain words, no jargon. Keep "I will" apart from "**You do:**", and avoid "I'd" and "I would". An approval request ends with one plain question in its own paragraph.  Report test counts exactly, and say what wasn't run.

**What has caught real mistakes**
- Never rely on an implementer's report alone: run everything again.
- Plant bugs in a throwaway copy of the repo and see that a test fails; add a test for each that gets through.
- Try a new migration on a database that already has rows, owned by a role that isn't a superuser: apply up to the previous number, add rows, then apply the new one.
- Look at screenshots at 1000×700, 720×520 and 390 wide, light and dark.
- Before a PR, search the diff for project ids, service addresses, `npg_`, email addresses and home folders.

**Traps**
- Never edit migrations 0001 to 0008. `test_every_table_is_protected` fails for a table without row security.
- Row security makes a read with nobody signed in return **nothing**, without an error. For the do-not-email list that would mean "nobody is blocked", so reading it must fail instead.
- The web image has no browser and none of the crawler's libraries: modules the service imports must not import crawl4ai, anthropic or tiktoken at the top.
- Test base classes build on each other (`ScreensBase`, `JobsBase`, `CollectBase`, `AddingBase`, `ShelfBase`): a helper with the same name as one below breaks things silently.
- In `tests/web`, links appear both in the activity strip and in `main`: scope with `main`.
- "server closed the connection unexpectedly" means too many short connections: run fewer suites at once.
- A test that fails only late in the evening or on another clock is a date bug: ages count local calendar days, stored times are UTC. One was fixed in 4.0.

**When you stop or run out of room:** commit work in progress to its branch and push it, bring the status table in `docs/WEB.md` and "Where things stand" above up to date in the same branch, and tell the owner in the last message what is merged, what is open and what is next.

**After 4.3:** Stage 5 (launch) needs access to Google Cloud and Neon, so it is planned and done from a session on the owner's Mac.
