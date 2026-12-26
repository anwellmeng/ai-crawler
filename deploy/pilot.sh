#!/usr/bin/env bash
# The cloud pilot (docs/WEB.md): creates, deploys, checks and removes its resources.
# Every gcloud and docker command is printed before it runs; --dry-run only prints.
#
#   PROJECT=... [REGION=us-central1] deploy/pilot.sh [--dry-run] setup|build|deploy|check|teardown
#
# PROJECT and REGION come from the environment, else from deploy/pilot.env (untracked).
# deploy also needs GOOGLE_CLIENT_ID (the sign-in's OAuth client) and BASE_URL
# (the service's own https address, known after the first deploy) from there.
# FAKE_AUTHORS_URL, if set, is another address of the same service: the made-up
# award (/fake/award/) then links to the made-up author sites there.
# The app's own searches use the jobs crawl and analyze-1..3, one Cloud Tasks
# queue (the watchdog) and an account per analyze job. Apply the migrations
# (web/migrate.py) before deploying a version that has new ones.
# Images are tagged with the git commit ("-dirty" with uncommitted changes), and
# deploy uses that tag; IMAGE_TAG=... picks another, e.g. to roll back.
# Creating cloud resources costs money and needs the owner's go-ahead.
set -euo pipefail

cd "$(dirname "$0")/.."

env_project="${PROJECT:-}"
env_region="${REGION:-}"
env_client="${GOOGLE_CLIENT_ID:-}"
env_base="${BASE_URL:-}"
env_fake="${FAKE_AUTHORS_URL:-}"
if [ -f deploy/pilot.env ]; then
  # shellcheck disable=SC1091
  . deploy/pilot.env
fi
PROJECT="${env_project:-${PROJECT:-}}"
REGION="${env_region:-${REGION:-us-central1}}"
GOOGLE_CLIENT_ID="${env_client:-${GOOGLE_CLIENT_ID:-}}"
BASE_URL="${env_base:-${BASE_URL:-}}"
FAKE_AUTHORS_URL="${env_fake:-${FAKE_AUTHORS_URL:-}}"

DRY_RUN=0
COMMAND=""
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    setup|build|deploy|check|teardown) COMMAND="$arg" ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done
if [ -z "$COMMAND" ]; then
  echo "Usage: deploy/pilot.sh [--dry-run] setup|build|deploy|check|teardown" >&2
  exit 2
fi
if [ -z "$PROJECT" ]; then
  echo "Set PROJECT (in the environment or deploy/pilot.env)." >&2
  exit 2
fi

REPO=pilot
SERVICE=pilot-web
CRAWL_JOB=pilot-crawl
CHECK_JOB=pilot-check
WEB_ACCOUNT=pilot-web
CRAWL_ACCOUNT=pilot-crawl   # deliberately has no roles: it runs pages written by strangers
DB_SECRET=pilot-database-url
ADMIN_SECRET=pilot-admin-token
WEB_DB_SECRET=web-database-url          # the app's own login, a member of crawler_app
CLIENT_SECRET=web-oauth-client-secret
COOKIE_SECRET=web-cookie-secret
CONFIG_SECRETS=("$DB_SECRET" "$ADMIN_SECRET" "$WEB_DB_SECRET" "$CLIENT_SECRET" "$COOKIE_SECRET")
KEY_SECRETS=(claude-key-1 claude-key-2 claude-key-3)   # one per person; the web service fills them
APP_CRAWL_JOB=crawl         # the job system's, run by the web service (web/launch.py)
ANALYZE_JOBS=(analyze-1 analyze-2 analyze-3)   # each with its own account, reading only its own key
QUEUE=watchdog
WATCHDOG_ACCOUNT=watchdog   # no roles: its identity token is how the service knows the watchdog
# Running a job with another environment (the attempt and its token) needs
# run.jobs.runWithOverrides, which plain run.invoker lacks. This is the narrowest
# predefined role with it and run.executions.cancel; it is granted on each job only.
RUN_ROLE=roles/run.jobsExecutorWithOverrides
WATCHDOG_EMAIL="$WATCHDOG_ACCOUNT@$PROJECT.iam.gserviceaccount.com"
WEB_EMAIL="$WEB_ACCOUNT@$PROJECT.iam.gserviceaccount.com"
CRAWL_EMAIL="$CRAWL_ACCOUNT@$PROJECT.iam.gserviceaccount.com"
REGISTRY="$REGION-docker.pkg.dev"
IMAGES="$REGISTRY/$PROJECT/$REPO"

# The version built and deployed. Never "latest" by default: a deploy must not
# silently pick up another build.
if [ -z "${IMAGE_TAG:-}" ]; then
  IMAGE_TAG="$(git rev-parse --short HEAD)"
  if [ -n "$(git status --porcelain)" ]; then
    IMAGE_TAG="$IMAGE_TAG-dirty"
  fi
fi

show() {
  printf '+'
  printf ' %q' "$@"
  printf '\n'
}

run() {
  show "$@"
  if [ "$DRY_RUN" -eq 0 ]; then
    "$@"
  fi
}

# Does the thing exist already? Never in a dry run, so that everything is shown.
exists() {
  [ "$DRY_RUN" -eq 0 ] && "$@" >/dev/null 2>&1
}

# Let the web service's account do one thing with one secret.
grant() {
  run gcloud secrets add-iam-policy-binding "$1" --project="$PROJECT" \
    --member="serviceAccount:$WEB_EMAIL" --role="$2"
}

create_secret() {
  local name="$1" prompt="$2" value=""
  if exists gcloud secrets describe "$name" --project="$PROJECT"; then
    echo "Secret $name exists; left as it is."
  else
    show gcloud secrets create "$name" --project="$PROJECT" --replication-policy=automatic --data-file=-
    if [ "$DRY_RUN" -eq 0 ]; then
      # From a prompt into stdin: never in the command line, the shell history or a file.
      read -rsp "$prompt: " value
      echo
      if [ "$name" = "$ADMIN_SECRET" ] && [ "${#value}" -lt 32 ]; then
        echo "The admin token must be at least 32 characters (python3 -c 'import secrets; print(secrets.token_urlsafe(32))')." >&2
        exit 2
      fi
      if [ -z "$value" ]; then
        echo "Nothing entered." >&2
        exit 2
      fi
      printf '%s' "$value" | gcloud secrets create "$name" --project="$PROJECT" \
        --replication-policy=automatic --data-file=-
    fi
  fi
  grant "$name" roles/secretmanager.secretAccessor
}

# Signs the sign-in cookie. Made here and piped straight in: nobody ever sees it.
create_cookie_secret() {
  if exists gcloud secrets describe "$COOKIE_SECRET" --project="$PROJECT"; then
    echo "Secret $COOKIE_SECRET exists; left as it is."
  else
    echo "+ (48 random bytes from python3) | gcloud secrets create $COOKIE_SECRET --project=$PROJECT --replication-policy=automatic --data-file=-"
    if [ "$DRY_RUN" -eq 0 ]; then
      python3 -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(48))' |
        gcloud secrets create "$COOKIE_SECRET" --project="$PROJECT" \
          --replication-policy=automatic --data-file=-
    fi
  fi
  grant "$COOKIE_SECRET" roles/secretmanager.secretAccessor
}

# A person's Claude key: empty until they save one. The web service may add and
# destroy versions, and neither role can read what is in one.
create_key_secret() {
  if ! exists gcloud secrets describe "$1" --project="$PROJECT"; then
    run gcloud secrets create "$1" --project="$PROJECT" --replication-policy=automatic
  fi
  grant "$1" roles/secretmanager.secretVersionAdder
  grant "$1" roles/secretmanager.secretVersionManager
}

setup() {
  run gcloud services enable run.googleapis.com artifactregistry.googleapis.com \
    secretmanager.googleapis.com iam.googleapis.com cloudtasks.googleapis.com --project="$PROJECT"

  if ! exists gcloud artifacts repositories describe "$REPO" --project="$PROJECT" --location="$REGION"; then
    run gcloud artifacts repositories create "$REPO" --project="$PROJECT" --location="$REGION" \
      --repository-format=docker
  fi
  # Keep the two newest versions of each image; delete the rest.
  local policy
  policy="$(mktemp)"
  cat > "$policy" <<'JSON'
[
  {"name": "keep-two", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": 2}},
  {"name": "delete-older", "action": {"type": "Delete"}, "condition": {"tagState": "any"}}
]
JSON
  cat "$policy"
  run gcloud artifacts repositories set-cleanup-policies "$REPO" --project="$PROJECT" \
    --location="$REGION" --policy="$policy" --no-dry-run
  rm -f "$policy"

  local account
  for account in "$WEB_ACCOUNT" "$CRAWL_ACCOUNT" "$WATCHDOG_ACCOUNT" "${ANALYZE_JOBS[@]}"; do
    if ! exists gcloud iam service-accounts describe "$account@$PROJECT.iam.gserviceaccount.com" \
        --project="$PROJECT"; then
      run gcloud iam service-accounts create "$account" --project="$PROJECT"
    fi
  done

  create_secret "$DB_SECRET" "Database URL (postgresql://...)"
  create_secret "$ADMIN_SECRET" "Admin token (32+ characters)"
  create_secret "$WEB_DB_SECRET" "Database URL of the app's login (postgresql://...)"
  create_secret "$CLIENT_SECRET" "Google OAuth client secret"
  create_cookie_secret
  local name
  for name in "${KEY_SECRETS[@]}"; do
    create_key_secret "$name"
  done
  # analyze-N reads claude-key-N and nothing else.
  local number
  for number in 1 2 3; do
    run gcloud secrets add-iam-policy-binding "claude-key-$number" --project="$PROJECT" \
      --member="serviceAccount:analyze-$number@$PROJECT.iam.gserviceaccount.com" \
      --role=roles/secretmanager.secretAccessor
  done

  if ! exists gcloud tasks queues describe "$QUEUE" --project="$PROJECT" --location="$REGION"; then
    run gcloud tasks queues create "$QUEUE" --project="$PROJECT" --location="$REGION"
  fi
  # A sweep that keeps failing must not be repeated for ever; the service sets a
  # new one at the next thing that happens.
  run gcloud tasks queues update "$QUEUE" --project="$PROJECT" --location="$REGION" \
    --max-attempts=10 --min-backoff=10s --max-backoff=300s --max-doublings=5
  # The web service may add tasks to this queue, signed as the watchdog's account.
  run gcloud tasks queues add-iam-policy-binding "$QUEUE" --project="$PROJECT" --location="$REGION" \
    --member="serviceAccount:$WEB_EMAIL" --role=roles/cloudtasks.enqueuer
  run gcloud iam service-accounts add-iam-policy-binding "$WATCHDOG_EMAIL" --project="$PROJECT" \
    --member="serviceAccount:$WEB_EMAIL" --role=roles/iam.serviceAccountUser
}

build() {
  run gcloud auth configure-docker "$REGISTRY" --quiet
  run docker buildx build --platform linux/amd64 -f deploy/crawl.Dockerfile -t "$IMAGES/crawl:$IMAGE_TAG" -t "$IMAGES/crawl:latest" --push .
  run docker buildx build --platform linux/amd64 -f deploy/pilot.Dockerfile \
    --build-arg "BASE=$IMAGES/crawl:$IMAGE_TAG" -t "$IMAGES/pilot:$IMAGE_TAG" -t "$IMAGES/pilot:latest" --push .
  run docker buildx build --platform linux/amd64 -f deploy/analyze.Dockerfile -t "$IMAGES/analyze:$IMAGE_TAG" -t "$IMAGES/analyze:latest" --push .
  run docker buildx build --platform linux/amd64 -f deploy/web.Dockerfile -t "$IMAGES/web:$IMAGE_TAG" -t "$IMAGES/web:latest" --push .
}

deploy() {
  if [ "$DRY_RUN" -eq 0 ] && { [ -z "$GOOGLE_CLIENT_ID" ] || [ -z "$BASE_URL" ]; }; then
    echo "Set GOOGLE_CLIENT_ID and BASE_URL (deploy/pilot.env)." >&2
    exit 2
  fi
  # Open to the internet on purpose: the service does its own sign-in, checks its
  # own tokens, and the job has no Google identity worth anything to present.
  # A request body of up to 32 MB is held in memory, so few requests at once.
  # The app's jobs first, so the service never names one that isn't there. The
  # attempt and its token are given per execution; COORDINATOR_URL is the service.
  local coordinator="COORDINATOR_URL=${BASE_URL:-https://BASE_URL}" number job
  run gcloud run jobs deploy "$APP_CRAWL_JOB" --project="$PROJECT" --region="$REGION" \
    --image="$IMAGES/crawl:$IMAGE_TAG" --service-account="$CRAWL_EMAIL" --cpu=2 --memory=4Gi \
    --max-retries=0 --task-timeout=120m --tasks=1 "--set-env-vars=$coordinator" \
    --command=python3 "--args=-m,author_crawler.web.worker,jobs"
  for number in 1 2 3; do
    # The key is read once, from Secret Manager, at the version the service names.
    run gcloud run jobs deploy "analyze-$number" --project="$PROJECT" --region="$REGION" \
      --image="$IMAGES/analyze:$IMAGE_TAG" --service-account="analyze-$number@$PROJECT.iam.gserviceaccount.com" \
      --cpu=1 --memory=1Gi --max-retries=0 --task-timeout=120m --tasks=1 \
      "--set-env-vars=$coordinator,CLAUDE_KEY_SECRET=projects/$PROJECT/secrets/claude-key-$number"
  done
  for job in "$APP_CRAWL_JOB" "${ANALYZE_JOBS[@]}"; do
    run gcloud run jobs add-iam-policy-binding "$job" --project="$PROJECT" --region="$REGION" \
      --member="serviceAccount:$WEB_EMAIL" --role="$RUN_ROLE"
  done

  run gcloud run deploy "$SERVICE" --project="$PROJECT" --region="$REGION" \
    --image="$IMAGES/web:$IMAGE_TAG" --service-account="$WEB_EMAIL" --allow-unauthenticated \
    --min-instances=0 --max-instances=2 --cpu=1 --memory=512Mi --concurrency=20 --cpu-throttling \
    "--set-env-vars=GOOGLE_CLIENT_ID=${GOOGLE_CLIENT_ID:-CLIENT_ID},BASE_URL=${BASE_URL:-https://BASE_URL},GOOGLE_CLOUD_PROJECT=$PROJECT,CLOUD_REGION=$REGION,TASKS_QUEUE=$QUEUE,WATCHDOG_ACCOUNT=$WATCHDOG_EMAIL${FAKE_AUTHORS_URL:+,FAKE_AUTHORS_URL=$FAKE_AUTHORS_URL}" \
    "--set-secrets=DATABASE_URL=$WEB_DB_SECRET:latest,GOOGLE_CLIENT_SECRET=$CLIENT_SECRET:latest,COOKIE_SECRET=$COOKIE_SECRET:latest,PILOT_DATABASE_URL=$DB_SECRET:latest,PILOT_ADMIN_TOKEN=$ADMIN_SECRET:latest"

  # Jobs always run in the second generation environment. COORDINATOR_URL and the
  # attempt are given per execution (deploy/pilot_run.py).
  run gcloud run jobs deploy "$CRAWL_JOB" --project="$PROJECT" --region="$REGION" \
    --image="$IMAGES/crawl:$IMAGE_TAG" --service-account="$CRAWL_EMAIL" --cpu=2 --memory=4Gi \
    --max-retries=0 --task-timeout=120m --tasks=1 \
    --command=python3 "--args=-m,author_crawler.web.worker"

  run gcloud run jobs deploy "$CHECK_JOB" --project="$PROJECT" --region="$REGION" \
    --image="$IMAGES/pilot:$IMAGE_TAG" --service-account="$CRAWL_EMAIL" --cpu=2 --memory=4Gi \
    --max-retries=0 --task-timeout=10m --tasks=1 \
    --command=python3 "--args=/checks/check_isolation.py"

  run gcloud run services describe "$SERVICE" --project="$PROJECT" --region="$REGION" \
    "--format=value(status.url)"
}

check() {
  run gcloud run jobs execute "$CHECK_JOB" --project="$PROJECT" --region="$REGION" --wait
  echo "The check's JSON report is in the job's logs:"
  show gcloud logging read "resource.type=cloud_run_job AND resource.labels.job_name=$CHECK_JOB" \
    --project="$PROJECT" --freshness=1h --order=asc "--format=value(textPayload)"
}

# Delete one thing if it is there. A real failure stops the script.
remove() {
  local describe=() delete=()
  while [ "$1" != "--" ]; do describe+=("$1"); shift; done
  shift
  delete=("$@")
  if [ "$DRY_RUN" -eq 0 ] && ! "${describe[@]}" >/dev/null 2>&1; then
    echo "Not found, skipped: ${describe[*]}"
    return 0
  fi
  run "${delete[@]}"
}

teardown() {
  echo "This deletes, in project $PROJECT: the service $SERVICE, the jobs $CRAWL_JOB, $CHECK_JOB,"
  echo "$APP_CRAWL_JOB and ${ANALYZE_JOBS[*]}, the queue $QUEUE (its name can't be used again for some days),"
  echo "the secrets ${CONFIG_SECRETS[*]} ${KEY_SECRETS[*]} (with everyone's Claude keys),"
  echo "the service accounts $WEB_ACCOUNT, $CRAWL_ACCOUNT, $WATCHDOG_ACCOUNT and ${ANALYZE_JOBS[*]},"
  echo "and the image repository $REPO with every image in it. APIs stay enabled."
  if [ "$DRY_RUN" -eq 0 ]; then
    local answer=""
    read -rp "Type the project id to confirm: " answer
    if [ "$answer" != "$PROJECT" ]; then
      echo "Not confirmed; nothing deleted." >&2
      exit 1
    fi
  fi
  local where=(--project="$PROJECT" --region="$REGION")
  remove gcloud run services describe "$SERVICE" "${where[@]}" -- \
    gcloud run services delete "$SERVICE" "${where[@]}" --quiet
  local job
  for job in "$CRAWL_JOB" "$CHECK_JOB" "$APP_CRAWL_JOB" "${ANALYZE_JOBS[@]}"; do
    remove gcloud run jobs describe "$job" "${where[@]}" -- \
      gcloud run jobs delete "$job" "${where[@]}" --quiet
  done
  remove gcloud tasks queues describe "$QUEUE" --project="$PROJECT" --location="$REGION" -- \
    gcloud tasks queues delete "$QUEUE" --project="$PROJECT" --location="$REGION" --quiet
  local secret
  for secret in "${CONFIG_SECRETS[@]}" "${KEY_SECRETS[@]}"; do
    remove gcloud secrets describe "$secret" --project="$PROJECT" -- \
      gcloud secrets delete "$secret" --project="$PROJECT" --quiet
  done
  local email
  local analyze_emails=()
  for job in "${ANALYZE_JOBS[@]}"; do analyze_emails+=("$job@$PROJECT.iam.gserviceaccount.com"); done
  for email in "$WEB_EMAIL" "$CRAWL_EMAIL" "$WATCHDOG_EMAIL" "${analyze_emails[@]}"; do
    remove gcloud iam service-accounts describe "$email" --project="$PROJECT" -- \
      gcloud iam service-accounts delete "$email" --project="$PROJECT" --quiet
  done
  remove gcloud artifacts repositories describe "$REPO" --project="$PROJECT" --location="$REGION" -- \
    gcloud artifacts repositories delete "$REPO" --project="$PROJECT" --location="$REGION" --quiet
}

"$COMMAND"
