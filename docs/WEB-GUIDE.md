# The web app: a guide for its owner

For the person who looks after the app. How it is built is in [WEB.md](WEB.md); this is what to do and when.

The commands are for the Mac that has this repository and `deploy/pilot.env`. Run them in Terminal, in the repository's folder. **If you'd rather not, open Claude Code here and say what you want**, for example "Take Ben off the web app, following docs/WEB-GUIDE.md".

## The two copies

| | For | Holds real contacts |
|---|---|---|
| **The real app** | The three of you | Yes |
| **The test side** | Trying changes, with made-up websites | Never |

They look the same, so bookmark them under different names. To open one:

```bash
(. deploy/pilot.env; open "$BASE_URL")     # the real app
(. deploy/test.env; open "$BASE_URL")      # the test side
```

## What happens by itself

- **Every night** (4:00, New York time) old data goes: the text of websites after 90 days, exported files after 7, lists never started after 30, unfinished awards after 14. Results, the do-not-email list and the history of exports stay.
- **Ten minutes later** a copy of the whole database goes to private storage. Copies are kept 28 days.
- **If something fails**, Google sends you an email.

**Once a month**, look whether last night's copy is there. An alert comes when a copy fails, but not if somebody switched the schedule off:

```bash
(. deploy/pilot.env; gcloud storage ls -l "gs://$PROJECT-backups" | tail -3)
```

## An email from Google

| It says | It means | Do |
|---|---|---|
| **A job failed** | One run in the background stopped. `job_name` says which: `crawl` and `analyze` are searches, `backup` is the nightly copy | A search: open it and press **Resume**. `backup`: if it happens two nights in a row, have it looked at |
| **The service answers with errors** | The app itself had trouble | Open the app. If it works again, nothing. If not, see the next part |
| **A daily task could not be started** | The clean-up or the copy didn't begin | Nothing the first time: it is tried again the next night. Twice in a row: have it looked at |

A second email says that it is over. Stopping a search sends nothing.

## The app doesn't work

1. **Wait a minute and reload.** After a quiet time the first page takes some seconds.
2. **See whether it's us:** [Google Cloud](https://status.cloud.google.com), [Neon](https://neonstatus.com) (the database) and [Claude](https://status.claude.com) say when they have trouble. Then only waiting helps, and nothing is lost: what a search had finished is saved.
3. **Did it start right after a new version?** Go back to the one before, below.
4. **Otherwise** open Claude Code here and describe what you see.

Meanwhile the desktop app works on its own. It has its **own do-not-email list**, and it doesn't know what the web app exported.

## Going back to the version before

Make sure nobody has a search running. Then:

```bash
(. deploy/pilot.env; gcloud run revisions list --service pilot-web --project "$PROJECT" --region us-central1 --limit 5)
deploy/pilot.sh --env production rollback pilot-web-000NN-xyz      # the name of the one before
```

Data stays as it is. Anyone who has the app open should reload it. The next new version takes over by itself.

## People

At most three can sign in, each with their own Google account and Claude key. Nobody sees another's searches, results or key; the award library and the do-not-email list are shared.

**Add someone.** It asks for their Google address and name:

```bash
(. deploy/pilot.env; MIGRATE_DATABASE_URL="$(neon connection-string --project-id "$NEON_PROJECT")" \
  PYTHONPATH=src python3 -m author_crawler.web.people add)
```

Send them the address of the app. They sign in with Google, open **Settings** and save their own Claude key (from [platform.claude.com](https://platform.claude.com)). If Google says that the app is being tested or refuses them, add their address under "Test users" at <https://console.cloud.google.com/auth/audience>.

**Take someone off:**

1. The same command with `deactivate` instead of `add`. They are signed out at once and their searches end. It says which key was theirs (`claude-key-N`).
2. Destroy that key, with N as it said, and answer the question with Y:

   ```bash
   (. deploy/pilot.env; for v in $(gcloud secrets versions list claude-key-N --project "$PROJECT" --filter='NOT state:DESTROYED' --format='value(name)'); do
      gcloud secrets versions destroy "$v" --secret claude-key-N --project "$PROJECT"; done)
   ```
3. Ask them to delete the key at Anthropic too. Only that makes it useless everywhere.

Their searches stay in the database, where nobody can see them. `activate` lets them back in; they save a key again. `list` shows everybody.

## Getting data back

**Don't export anything until this is finished**, and do it together with Claude Code.

- **Something was deleted or went wrong in the last 7 days:** Neon can put the database back to a moment before (its console, **Restore**). It keeps the state from before that as a branch.
- **Neon itself is lost:** the nightly copy goes into a new database. The steps are in [WEB.md, "Backups"](WEB.md#backups).

Either way **the do-not-email list must not go backwards**. The first way has a command that adds what is newer, and the record of what was exported with it ([WEB.md, "Backups"](WEB.md#backups)). With the second way nothing newer is left: whoever asked not to be emailed since the last copy has to be added again by hand, before the next export.

For the second way you need the **export key** from your password manager. Without it the app can't tell any more what the others exported.

## What it costs

Prices of December 2026. Claude is extra: each of you pays Anthropic for your own searches.

| A month | About |
|---|---|
| Nobody uses it | $0.70 |
| 10 hours of searching | $1.35 |
| 50 hours of searching | $5.40 |

An hour of searching is one search running for an hour; two at once count twice. A hundred websites took six minutes to visit.

You get an email when Google's bill for a month reaches $5, $8 and $10. **That doesn't stop anything, and it doesn't include Neon**, which sends its own bill: look at it now and then under <https://console.neon.tech>. It is the smaller part, and the database's size is capped. If Google's bill surprises you, <https://console.cloud.google.com/billing> shows which service it is. From September 2027 Google may charge about $1 a month for the alerts.

## New versions

They are built and tried on the test side first, then the very same version is copied to the real app: [WEB.md, "Deploying"](WEB.md#deploying). Nothing goes live without your yes.

## Keep safe

- **The export key**, in your password manager. It must never be changed.
- **Your Google account**: whoever has it has everything. Two-step sign-in should be on.
- `deploy/pilot.env`, `deploy/test.env` and `.neon` on this Mac. They hold no passwords, but without them the commands don't know where the app is.
