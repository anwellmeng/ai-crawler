# Private web app: design and status

Three approved people open a URL, start a collection or a contact search and can close the browser while it runs. The CLI and the desktop app keep working; nothing here changes them. This repo is public: no project ids, account emails or service URLs in it.

## Status

| Stage | State |
|---|---|
| 0.1 Isolation: filtering proxy, sandboxed browser, crawl image | merged (#20) |
| 0.2 Minimal crawl job, checkpoint and recovery, pilot scripts | this PR |
| Cloud pilot (needs the owner's go-ahead), then a stop and a report | next |
| 1 Identity and storage · 2 Working slice · 3 Awards · 4 Results and protection · 5 Pilot and cutover | not started |

Each of these needs its own go-ahead from the owner: creating cloud resources, crawling live sites, spending money.

## Decisions

- **Hosting:** Cloud Run (us-central1). A request-billed web service (FastAPI, serving a React and TypeScript page) and Cloud Run Jobs. At most two jobs at once; a third waits.
- **Database:** Neon Postgres. The Free plan while building and testing with fake data. **Launch (pay as you go) before any real data goes in, tests included.** Neon runs on AWS, so stored data is with a second company.
- **Budget:** designed for $10 a month, with alerts. Alerts don't stop spending, so jobs have hard limits.
- **Clean start:** no old runs, contacts, exports or do-not-email entries are imported, so the web app can't warn about earlier outreach.
- **Keys:** each person's own Claude key, in Secret Manager.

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

Docker's default seccomp profile blocks the user namespaces the sandbox needs; `deploy/seccomp-chromium.json` is Playwright's published profile, for local use. Whether Cloud Run allows them is the first thing the pilot tests. If it doesn't, the work stops there: production never runs without the sandbox.

## The crawl job

`web/worker.py` claims an attempt from the web service, runs the existing `crawl()` on a scratch database with only those sites, and sends each site as it finishes. All calls are `POST /internal/attempts/{id}/…` with the attempt's own token:

| Call | Does |
|---|---|
| `claim` | Returns the sites that aren't final yet, and the limits. Every claim raises the attempt's *generation*, which locks out a worker that was killed or replaced (409). |
| `sites` | Results. `final: false` while the slow second pass may still improve a blocked site. A final site is never overwritten. |
| `heartbeat` | Progress numbers. This reply and that of `sites` can say `stop`. |
| `finish` | `done`, `stopped`, `out_of_time` or `failed`. All but `done` can be claimed again, which is how a job resumes. |

A stop (from the reply, or SIGTERM) sends what is finished within 8 seconds; Cloud Run allows 10. Logs carry counts, never site names. The data limit (`max_bytes`) ends the job as failed, and sites that failed because of it are tried again on resume.

`web/pilot.py` is the web service for the pilot only: attempts and sites in Postgres, an admin token instead of sign-in, and made-up author sites under `/fake/`. Stages 1 and 2 replace its storage and sign-in and keep the `/internal` contract.

To settle in Stage 2: the attempt token is readable in the job's settings by people with access to the Google Cloud project, and by other processes of the same user in the container; the service reads up to 32 MB before it checks the token.

```bash
# Tests that need Postgres are skipped without TEST_DATABASE_URL
docker run -d --rm --name crawler-test-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:18
pip install -e ".[dev,web]"
TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres python3 -m pytest tests -q -rs
```

## Running the pilot

Costs money and creates cloud resources: only with the owner's go-ahead. `PROJECT` goes in `deploy/pilot.env` (untracked). `--dry-run` prints every command without running it.

```bash
deploy/pilot.sh setup       # APIs, image store, two accounts (the crawl one has no permissions), two secrets
deploy/pilot.sh build       # amd64 images
deploy/pilot.sh deploy      # the web service and the two jobs; prints the service's address
deploy/pilot.sh check       # the isolation check, on Cloud Run
export PILOT_ADMIN_TOKEN=... PILOT_SERVICE_URL=...
python3 deploy/pilot_run.py --fake 40                  # made-up sites
python3 deploy/pilot_run.py --urls FILE [--local]      # a list; --local crawls from this computer
python3 deploy/pilot_run.py compare ID_A ID_B          # blocked and failed, side by side
deploy/pilot.sh teardown    # removes everything above
```

## Pilot: what to measure on Cloud Run

1. The isolation check above, two jobs at once: sandbox, metadata address, memory, time, cold start. Locally, 27 made-up sites took 12 seconds and 380 MB at 5 at a time.
2. A full quiet period after a job: no instances, and the database asleep.
3. With separate approval: about 100 live author sites from the Mac and from Cloud Run, without Claude, to compare how many are blocked. More than 5 percentage points worse goes back to the owner.
