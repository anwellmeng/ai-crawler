# Author Crawler desktop app — planning handoff

**For Claude Code in Plan Mode · 16 December 2026 · baseline `main` at `576191e` (PR #15)**

Start in Plan Mode. Read the current repository and propose an implementation plan. Stop for review before editing code, running paid or live trials, publishing or merging. The owner will also provide the earlier review. Use this document for decisions made since that review.

## Outcome

Two non-technical users on separate computers should be able to collect author websites, recover from interruptions, review contacts and prepare a HyperMail CSV entirely in the desktop app. Sending happens in another tool. A wrong recipient is more costly than a missed one.

Keep **Run**, **Results** and **Settings**. Plan the three phases below in order. The product decisions are agreed except for the explicitly proposed sharing feature. Technical approaches, milestone boundaries and edge-case defaults labeled as proposals are open to improvement.

## What to inspect first

Read `CLAUDE.md`, the desktop section of `README.md`, `docs/ROADMAP.md` and the app and scraper handoffs. Check actual code against those notes. The window has merged. Older notes describe work in progress and the original, smaller app scope.

| Area | Start in `src/author_crawler/` | Why it matters |
|---|---|---|
| Window | `app.py`, `ui/app.js`, `ui/index.html`, `window_api.py` | The local page calls Python through pywebview. Setup and run status both include an error field. |
| Runs | `runner.py`, `db.py`, `ingest.py`, `crawl.py`, `analyze.py`, `pipeline.py` | The app scopes work by batch. The CLI shares the pipeline but has different scope and retry behavior. |
| Contacts | `emails.py`, `mail.py`, `export.py`, `suppress.py` | Verification, domain checks, deduplication, suppression and export history happen at different points. |
| Awards | In `scrapers/`, inspect `recipe.py`, `engine.py`, `discover.py`, `discover_llm.py` and `publishers.py` | Existing discovery and collection logic can support a GUI. Review the six files in `recipes/` and the PyInstaller spec too. |

The review ran 702 passing offline tests on the code merged in PR #15. Extra checks used synthetic data, a temporary database, fake services and simulated window calls. They exposed the cases below. A real end-to-end trial of the packaged GUI on a second Mac remains outstanding.

## Phase 1 — Recovery and repeat visits

### 1. Make failures actionable

In the review, a rejected key left the screen showing **Running**. A failed first browser download left the installation progress visible and hid **Try again**. In `poll()` and `watchSetup()`, a valid state carrying an error is discarded. Distinguish a failed operation from a failure to communicate with Python. Render the returned state, stop polling when appropriate, refresh history and enable the right controls. A lost connection to the bridge also needs a bounded, visible recovery path.

| Situation | Expected action |
|---|---|
| Bad or missing key | Explain and offer **Open Settings**. Allow starting again after correction. |
| Credit or spending limit | Explain the billing issue and preserve completed work. |
| Disconnection or failed browser download | Show **Try again** or **Retry download**. Preserve any work already saved. |
| Unreadable or ambiguous spreadsheet | Identify the problem and show how to fix it. Surface useful parser details currently printed only in the terminal. |
| Unexpected failure | Offer a short explanation and optional diagnostic details with secrets and private addresses removed. |

### 2. Give every run a stable list

To reproduce the observed data loss, stop run A with sites Alpha and Beta. Complete run B with Beta and Gamma. Resume A. A finishes with Alpha alone. Ingest changes Beta's single `authors.batch_id`, and subsequent work and export use that field to decide membership.

Preserve every run's original sites, source awards, editions and source pages. The same website can belong to several runs and have several sources within one run. Reuse successful work across runs. A later crawl or change to attribution must not rewrite what an earlier run found. Today's do-not-email list still applies when viewing or saving old results.

**Proposed approach.** Separate the reusable website record from run membership and per-run results. Consider stable membership keyed by run and canonical page, source associations and references to result versions. Retain the existing URL cleaning and `page_key` semantics. Explain how to migrate older databases without guessing missing associations. Preserve saved run files and names. Warn if a historical run cannot be fully reconstructed.

### 3. Distinguish three user actions

| Action | Required behavior |
|---|---|
| **Resume** | Continue unfinished work in the original run without rereading its input. Offer this when work remains. |
| **Retry failed websites** | Retry only eligible failures in this run. Reuse captured pages for analysis-only failures. Include failed contact-page visits when no usable email was found. |
| **Refresh** | Deliberately revisit and reanalyze one website from Results or all selected websites in a run. Allow a run-wide refresh. |

In testing, an all-failed crawl changed to **Finished** on Resume with zero additional visits. The stages only select pending rows. Make failed and pending counts explicit. Avoid offering a no-op recovery action. The existing CLI retry affects multiple lists, so give the app a run-scoped path.

Retry and refresh update the existing run, preserve unaffected results and add actual costs to the run total. If refresh fails, retain the previous good result with a visible warning and its original date. Preserve stop, quit confirmation, crash recovery and one active run at a time.

### 4. Give users control over reuse

**Settings** stores a per-user age threshold, default **180 days**. Measure from the last successful crawl associated with usable analysis. Importing, viewing, exporting or a failed refresh must never make an old result appear new.

| At the shared preview | Default |
|---|---|
| New website | Queue for crawling. |
| Valid result at or below the threshold | Reuse silently. No age prompt, including exactly day 180 at the default. |
| Result older than the threshold | Ask once for the outdated sites only. Allow **Refresh all outdated**, **Choose websites** or **Reuse all**. |
| Failed or incomplete work | Show separately and make eligible for recovery. |

The threshold triggers a choice. It never automatically spends money refreshing a site. Manual refresh remains available regardless of age. For legacy timestamps of unknown age, propose an explicit unknown-age treatment. The existing `updated_at` changes on reimport.

## Phase 2 — Review and export

### 1. Two linked views in Results

**Websites** has one row per website, including forms, review-only findings, source information, failure reasons and individual refresh. **Mailing List** has one row per unique eligible address, with recipient type, selection, warnings and export history. Provide search, sorting, filters, individual checkboxes and select or clear all visible rows. Show the total selected across filters.

- **View website** on a recipient switches views and highlights every associated site. Scroll to the first match.
- **View emails** on a website switches back and highlights its associated recipients. If none are eligible, explain why and keep review-only addresses out of the export.
- If a filter hides matches, temporarily reveal them. **Back** restores the original filters, selection and scroll position. Navigation never changes the export selection.

Retain the many-to-many relationships before export drops repeated addresses. Preserve enough evidence to explain the source. The current website-level list of email pages may cover several addresses. Do not imply a specific page proves a specific address without that association.

### 2. Select recipients

| Control | Agreed default |
|---|---|
| Authors and representatives | Both included in one combined file. Allow filtering by type. |
| Previously exported | Excluded. Allow deliberate inclusion and show date and originating run when known. |
| Possible publisher | **Included**, visibly flagged, individually or collectively excludable. This applies to otherwise eligible representatives. |
| Manual exclusion | Persist for this run across restarts, retries and refreshes. Allow undo. |
| Do-not-email, duplicates, unverified addresses and failed mail-domain checks | Always enforced. Selection cannot override these protections. |

Support **Exclude from this run**, **Add to do-not-email list**, **Block entire domain**, source navigation and refresh. Explain the local scope of a run exclusion and the app-wide scope of suppression. Confirm domain-wide changes. Keep existing list management and backups.

In testing, adding a site's only address to the do-not-email list left its on-screen status as **Ready to email** while the saved mailing list was empty. Derive effective statuses, filters, counts and export from the same eligibility rules. Keep listed addresses visibly marked in the app only. Recheck suppression at save time. If eligibility changes, refresh the preview before saving. An unreadable list must prevent export.

### 3. Make export history reflect user action

**Export mailing list** is the primary action. Preview the exact unique recipient total and author/representative breakdown. Explain exclusions without double-counting. Keep the current HyperMail columns and a single combined CSV pending confirmation of the recipients' campaign workflow. Preserve the existing author-over-representative preference when an address appears as both.

Only a successful, explicit mailing-list export records the addresses actually written, the time and the run. Internal files from finished, failed or stopped runs, viewing, cancelling, failed saves, downloading website URLs and saving reports add no history. An export does not establish that an email was sent. Refresh history immediately after saving.

Keep **Export website report** as a secondary action under Websites, covering all website outcomes with suppression applied. Remove **Export both**. Saving one file must not create, overwrite or delete an unrelated companion file.

**Proposed approach.** Separate internal run output from user exports. Retain export events and address membership to support repeated exports. Existing `exported` rows only show first inclusion and may represent automatic files. Preserve them as clearly labeled legacy history, with conservative exclusion by default. Propose recovery if a file saves but history recording fails. Preserve CLI behavior separately.

## Phase 3 — Collect websites from awards

### 1. Give Run three starting choices

**Upload a list**, **Choose an award** and **Add a new award** all lead to the same pre-crawl review. Users never have to edit JSON, run commands or move an intermediate CSV between screens.

Add an **Award Library** within Run. Show award name, site, available years or editions where supported, last successful collection date, prior yield in unique sites and verification status. Bundle the built-in definitions with the packaged app. Keep additions and edits in the per-user app folder. Distinguish bundled definitions from local copies and protect user changes across app upgrades.

| Current recipe | Controls the UI should support | Baseline evidence |
|---|---|---|
| `bookfest` | Year and spring/fall season | Live sample only |
| `mca_store` | Paginated category, with publisher filtering | Live sample only |
| `indie_excellence` | Numbered annual editions | Live validation pending |
| `pageturner` | Explicit winners/results pages | Live validation pending |
| `ibpa`, `naiwe` | User-supplied starting pages | Live validation pending |

Plan a sample, manual precision check and full live comparison for each of the six before labeling it verified. Check author ownership, shop and publisher mistakes, pagination, missing pages and unexpected changes in yield. Keep scraper-level publisher-link heuristics distinct from the Phase 2 warning for eligible representatives.

### 2. Guide discovery and corrections

1. Ask for a display name and the URL of a winners, finalists or books page. Show progress in plain language.
2. Reuse the existing page-structure analysis and bounded sample checks. Use Claude only for unresolved choices, explain possible costs and keep discovery costs separate from author analysis. A saved recipe can collect URLs without a Claude call.
3. Show sample listing or book, source page and proposed author website. Explain failed, unmatched, ambiguous and skipped pages. Let users approve, choose another candidate link or indicate **None of these**.
4. Treat corrections as labels. Derive a reusable rule and verify it against positive and negative examples, including earlier correct matches. Show the revised sample for approval. If the rule remains uncertain, explain why and offer correction or cancellation. Never silently fall back to a guessed link.
5. Save the approved award locally for repeat use. Keep its reusable definition separate from the years or editions selected for any one collection.

### 3. Combine awards and track editions

Select multiple awards and configure each independently. Offer **All available editions**, a custom subset and **New editions only** where the available set is known. Keep local collection history by award and edition, including season where applicable. Show completed, partial and failed attempts separately. Samples and interrupted collections must not mark an edition complete. Allow intentional recollection.

Deduplicate author sites across awards before analysis and recipients across sites before export. Retain all award, edition and source-page associations. The current engine and ingestion paths can discard secondary sources before they reach the database. Plan to capture associations before that happens. Show per-award progress and allow recovery of incomplete work without discarding successful collections.

### 4. Preview once and support collection on its own

Use one review step for CSV, Excel, newly collected and previously saved lists. Show input count, invalid rows, unsupported domains, duplicates, unique eligible websites, new work, reuse, failed work and outdated results. Keep the counts reconcilable. Let users remove websites, inspect issues and make the Phase 1 refresh choice. Recalculate planned visits and estimated analysis cost as selections change. Label estimates clearly and distinguish later actual usage.

- **Start crawl and analysis** uses the reviewed list and preserves its sources.
- **Save website list for later** keeps a local list that can be reopened without collecting again. Recompute age and eligibility when reopened.
- **Export website URLs** writes a standalone, ingest-compatible CSV with source information. Apply existing suppression safeguards. This does not count as a mailing-list export.

Do not require a paid analysis preflight merely to collect from a known award, inspect a list or save URLs. A cancelled preview should leave prior runs, freshness and export history intact.

### 5. Proposed addition — share one award by file

**Recommendation for Phase 3, pending owner approval.** Plan the library storage around portability from the beginning. Add **Export award** to each award's menu and **Import awards** to the library. Start with one award per file. Defer multi-award bundles and synchronization.

**Target workflow.** One user discovers an award, runs a single year and confirms the results. They export the award and send the file themselves. The other user imports it on a fresh laptop, sees the supported editions and can collect all of them without repeating discovery. Each user keeps independent runs, credentials and outreach history.

**Proposed file contract**

- A small versioned `.award.json` file carries the display name, validated extraction and pagination rules, public starting pages and supported edition definitions. Reuse `recipe_to_dict()` and `load_recipe()` for the inner recipe. Keep any file version metadata outside the strict recipe schema.
- Export a curated set of fields. Omit free-form `discovery` evidence, sample answers, local paths, credentials, contact data, page contents, results, suppression data and collection or export history. Validate public URLs and exclude any private or credential-bearing values. Show what will be shared.
- Export the reusable definition even when the trial selected just one year. For input-driven awards, offer to include reviewed public starting URLs. Otherwise flag the missing starting pages and let the recipient supply them in the GUI. A single fixed URL does not establish a multi-year pattern. Show only supported years and offer to add or check more.
- Validate compatibility, rules, target sites and workload bounds locally before any fetch or write. Show the name, domain, available editions and missing inputs. Offer **Cancel**, **Keep both** or an explicit update for a local conflict. Never silently replace a definition, run discovery or start a crawl on import.
- An imported award is ready for selection. Clearly distinguish a sender's sample from local verification. Offer a quick sample check, especially across older editions. An import never marks an edition as collected on this machine.

**Important limitation.** Sharing an award does not transfer opt-outs or prevent two users from exporting the same address on separate computers. Explain this during import. Users can separately import a common do-not-email list through Settings.

## What the implementation plan should deliver

Recommend small, reviewable milestones with dependencies, affected modules, migration and rollback strategy, tests and acceptance checks. Explain how the first phase preserves evidence needed by the later ones. Separate the optional sharing estimate from the agreed work.

| Suggested order | Proof required before moving on |
|---|---|
| 1. Window recovery | Simulate browser download failure and rejected key through the JavaScript and Python boundary. Both recover in the window. |
| 2. Run membership, retry and age | Both overlapping lists retain both sites. Retry actually revisits eligible failures. Cover the 180-day boundary, custom settings, failed refresh and reopening after a stop. |
| 3. Results and export | One email on two sites and two emails on one site navigate both ways. Filters and Back preserve selections. Preview matches saved recipients after a list change. Only explicit successful exports change history. |
| 4. Shared preview and Award Library | A spreadsheet and a known award reach the same review. Collect and save URLs without analysis. Reopen a saved list. Confirm built-in recipes load from the packaged app. |
| 5. Discovery, corrections and combined awards | A corrected rule passes other examples or stops clearly. Duplicate sites retain all sources. Retry a partial edition. New-edition selection skips only completed editions. |
| 6. Sharing if approved | In two isolated app homes, export after a one-year trial and import with the full supported range. Test fixed URLs, missing inputs, conflicts, malformed files and incompatible versions. Verify no private data travels. |

Before general use, plan a short packaged-app trial on a second Mac with a real key, browser setup, Keychain persistence, stop and resume, and a reviewed mailing CSV. Identify any trials requiring owner approval or hardware. Do not claim live verification from mock tests.

Preserve CLI compatibility, text-only rendering of scraped content, keychain storage and the existing precision safeguards. Use synthetic contacts, fake network and model calls and isolated databases for automated tests. Never experiment on the user's live database or commit private data. Keep public downloads, Windows distribution, automatic email sending, cloud sync and separate campaign formats outside this plan.
