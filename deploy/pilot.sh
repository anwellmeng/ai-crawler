#!/usr/bin/env bash
# The hosted app on Google Cloud (docs/WEB.md): creates, deploys, checks and removes
# its resources. "pilot" in the names is from how it began.
# Every gcloud and docker command is printed before it runs; --dry-run only prints.
#
#   deploy/pilot.sh --env test|production [--dry-run] setup|build|promote|deploy|schedule|alerts|check|teardown
#   deploy/pilot.sh --env test|production [--dry-run] rollback REVISION
#
# Two environments, each in a Google project of its own, with the same resource names.
# PROJECT and REGION (us-central1 unless set) come only from the environment's file,
# deploy/test.env or deploy/pilot.env (production; both untracked), never from the
# shell, so a leftover PROJECT can't redirect a command. A git worktree without the
# file uses the main checkout's.
# Images are built in test only; promote copies them, unchanged, to production.
# deploy also needs GOOGLE_CLIENT_ID (the sign-in's OAuth client) and BASE_URL
# (the service's own https address, known after the first deploy) from there.
# FAKE_AUTHORS_URL, if set, is another address of the same service: the made-up
# award (/fake/award/) then links to the made-up author sites there.
# The app's own searches use the jobs crawl and analyze-1..3, one Cloud Tasks
# queue (the watchdog) and an account per analyze job. Apply the migrations
# (web/migrate.py) before deploying a version that has new ones.
# The job backup puts a dump of the database in the bucket PROJECT-backups, which
# keeps it 28 days. schedule (after a deploy) has Cloud Scheduler call it and the
# service's daily clean-up; alerts emails ALERT_EMAIL, from the environment's file
# (else the gcloud account), when a job fails, the service answers with errors or a
# daily task can't be started. Its policies are in deploy/alerts/.
# Images are tagged with the git commit ("-dirty" with uncommitted changes), and
# promote and deploy use that tag; IMAGE_TAG=... picks another. rollback REVISION
# returns the service, and the jobs with it, to an earlier revision.
# Creating cloud resources costs money and needs the owner's go-ahead.
set -euo pipefail

cd "$(dirname "$0")/.."

usage() {
  echo "Usage: deploy/pilot.sh --env test|production [--dry-run] setup|build|promote|deploy|schedule|alerts|check|teardown|rollback REVISION" >&2
  exit 2
}

refuse() {
  echo "$1" >&2
  exit 2
}

DRY_RUN=0
ENVIRONMENT=""
COMMAND=""
REVISION=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --env)
      ENVIRONMENT="${2:-}"
      if [ $# -gt 1 ]; then shift; fi
      ;;
    -*) refuse "Unknown argument: $1" ;;
    *)
      if [ -z "$COMMAND" ]; then
        case "$1" in
          setup|build|promote|deploy|schedule|alerts|rollback|check|teardown) COMMAND="$1" ;;
          *) refuse "Unknown argument: $1" ;;
        esac
      elif [ "$COMMAND" = rollback ] && [ -z "$REVISION" ]; then
        REVISION="$1"
      else
        refuse "Unknown argument: $1"
      fi
      ;;
  esac
  shift
done
if [ -z "$COMMAND" ]; then
  usage
fi
case "$ENVIRONMENT" in
  test) OTHER=production ;;
  production) OTHER=test ;;
  *)
    echo "Say which environment: --env test or --env production." >&2
    usage
    ;;
esac
if [ "$COMMAND" = rollback ] && ! [[ "$REVISION" =~ ^pilot-web-[0-9a-z-]+$ ]]; then
  refuse "rollback needs the name of a revision (pilot-web-...)."
fi

file_name() {
  if [ "$1" = production ]; then echo pilot.env; else echo test.env; fi
}

# Where an environment's settings are: this checkout, else the main one (a git
# worktree doesn't get untracked files). Nothing if in neither.
settings_file() {
  local name common
  name="$(file_name "$1")"
  if [ -f "deploy/$name" ]; then
    echo "deploy/$name"
  elif common="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" &&
      [ -f "$(dirname "$common")/deploy/$name" ]; then
    echo "$(dirname "$common")/deploy/$name"
  fi
}

# One setting of an environment, read in a subshell so that nothing else in its
# file reaches this run.
setting() {
  local file key="$2"
  file="$(settings_file "$1")"
  if [ -n "$file" ]; then
    (
      unset PROJECT REGION GOOGLE_CLIENT_ID BASE_URL FAKE_AUTHORS_URL ALERT_EMAIL
      # shellcheck disable=SC1090
      . "$file" >/dev/null
      printf '%s' "${!key:-}"
    )
  fi
}

SETTINGS="$(settings_file "$ENVIRONMENT")"
if [ -z "$SETTINGS" ]; then
  refuse "Missing deploy/$(file_name "$ENVIRONMENT"), here and in the main checkout."
fi
unset PROJECT REGION GOOGLE_CLIENT_ID BASE_URL FAKE_AUTHORS_URL ALERT_EMAIL
# shellcheck disable=SC1090
. "$SETTINGS"
PROJECT="${PROJECT:-}"
REGION="${REGION:-us-central1}"
GOOGLE_CLIENT_ID="${GOOGLE_CLIENT_ID:-}"
BASE_URL="${BASE_URL:-}"
FAKE_AUTHORS_URL="${FAKE_AUTHORS_URL:-}"
ALERT_EMAIL="${ALERT_EMAIL:-}"
if [ -z "$PROJECT" ]; then
  refuse "Set PROJECT in $SETTINGS."
fi
OTHER_PROJECT="$(setting "$OTHER" PROJECT)"
if [ "$PROJECT" = "$OTHER_PROJECT" ]; then
  refuse "Test and production name the same PROJECT ($PROJECT); each needs a project of its own."
fi

REPO=pilot
SERVICE=pilot-web
CHECK_JOB=pilot-check
WEB_ACCOUNT=pilot-web
CRAWL_ACCOUNT=pilot-crawl   # deliberately has no roles: it runs pages written by strangers
WEB_DB_SECRET=web-database-url          # the app's own login, a member of crawler_app
CLIENT_SECRET=web-oauth-client-secret
COOKIE_SECRET=web-cookie-secret
# Keys the fingerprints of exported addresses. It must never change, or old
# "previously exported" warnings are lost.
EXPORT_SECRET=web-export-digest-key
BACKUP_DB_SECRET=backup-database-url    # the dump's own login; only the backup job reads it
CONFIG_SECRETS=("$WEB_DB_SECRET" "$CLIENT_SECRET" "$COOKIE_SECRET" "$BACKUP_DB_SECRET")
KEY_SECRETS=(claude-key-1 claude-key-2 claude-key-3)   # one per person; the web service fills them
APP_CRAWL_JOB=crawl         # the job system's, run by the web service (web/launch.py)
ANALYZE_JOBS=(analyze-1 analyze-2 analyze-3)   # each with its own account, reading only its own key
QUEUE=watchdog
WATCHDOG_ACCOUNT=watchdog   # no roles: its identity token is how the service knows the watchdog
# Running a job with another environment (the attempt and its token) needs
# run.jobs.runWithOverrides, which plain run.invoker lacks. This is the narrowest
# predefined role with it and run.executions.cancel; it is granted on each job only.
RUN_ROLE=roles/run.jobsExecutorWithOverrides
BACKUP_JOB=backup
BACKUP_ACCOUNT=backup       # reads the dump's login, adds objects to the bucket, starts its own job
BACKUP_BUCKET="$PROJECT-backups"
CLEANUP_SCHEDULE=daily-cleanup
BACKUP_SCHEDULE=daily-backup
WATCHDOG_EMAIL="$WATCHDOG_ACCOUNT@$PROJECT.iam.gserviceaccount.com"
WEB_EMAIL="$WEB_ACCOUNT@$PROJECT.iam.gserviceaccount.com"
CRAWL_EMAIL="$CRAWL_ACCOUNT@$PROJECT.iam.gserviceaccount.com"
BACKUP_EMAIL="$BACKUP_ACCOUNT@$PROJECT.iam.gserviceaccount.com"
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

# Production gets no made-up authors and only committed code that test has built.
if [ "$ENVIRONMENT" = production ]; then
  # Only deploy would pass the made-up authors on; an emergency rollback must not wait.
  if [ "$COMMAND" = deploy ] && [ -n "$FAKE_AUTHORS_URL" ]; then
    refuse "Production must not have made-up authors: remove FAKE_AUTHORS_URL from $SETTINGS."
  fi
  if [ "$COMMAND" = build ]; then
    refuse "Production's images are not built: build with --env test, then promote."
  fi
  if { [ "$COMMAND" = promote ] || [ "$COMMAND" = deploy ]; } && [[ "$IMAGE_TAG" == *-dirty ]]; then
    refuse "Production takes only committed code, not $IMAGE_TAG: commit, then build with --env test."
  fi
elif [ "$COMMAND" = promote ]; then
  refuse "promote copies test's images to production: use --env production."
fi
if [ "$COMMAND" = promote ]; then
  if [ -z "$OTHER_PROJECT" ]; then
    refuse "promote needs PROJECT in deploy/test.env, here or in the main checkout."
  fi
  TEST_REGION="$(setting test REGION)"
  TEST_REGISTRY="${TEST_REGION:-us-central1}-docker.pkg.dev"
  TEST_IMAGES="$TEST_REGISTRY/$OTHER_PROJECT/$REPO"
fi
case "$COMMAND" in
  build|promote|deploy) echo "Environment: $ENVIRONMENT (project $PROJECT), image tag $IMAGE_TAG" ;;
  *) echo "Environment: $ENVIRONMENT (project $PROJECT)" ;;
esac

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

# Let one account, the web service's unless named, do one thing with one secret.
grant() {
  run gcloud secrets add-iam-policy-binding "$1" --project="$PROJECT" \
    --member="serviceAccount:${3:-$WEB_EMAIL}" --role="$2"
}

# A secret typed in here, and the one account that reads it.
create_secret() {
  local name="$1" prompt="$2" reader="$3" value=""
  if exists gcloud secrets describe "$name" --project="$PROJECT"; then
    echo "Secret $name exists; left as it is."
  else
    show gcloud secrets create "$name" --project="$PROJECT" --replication-policy=automatic --data-file=-
    if [ "$DRY_RUN" -eq 0 ]; then
      # From a prompt into stdin: never in the command line, the shell history or a file.
      read -rsp "$prompt: " value
      echo
      if [ -z "$value" ]; then
        echo "Nothing entered." >&2
        exit 2
      fi
      printf '%s' "$value" | gcloud secrets create "$name" --project="$PROJECT" \
        --replication-policy=automatic --data-file=-
    fi
  fi
  grant "$name" roles/secretmanager.secretAccessor "$reader"
}

# A key only the service needs (the sign-in cookie's, the export fingerprints').
# Made here and piped straight in: nobody ever sees it.
create_random_secret() {
  local name="$1"
  if exists gcloud secrets describe "$name" --project="$PROJECT"; then
    echo "Secret $name exists; left as it is."
  else
    echo "+ (48 random bytes from python3) | gcloud secrets create $name --project=$PROJECT --replication-policy=automatic --data-file=-"
    if [ "$DRY_RUN" -eq 0 ]; then
      python3 -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(48))' |
        gcloud secrets create "$name" --project="$PROJECT" \
          --replication-policy=automatic --data-file=-
    fi
  fi
  grant "$name" roles/secretmanager.secretAccessor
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

# The dumps. Only the backup account can add to them, and nothing of the app's can
# read them. Soft delete is off, so a copy is really gone after its 28 days.
create_backup_bucket() {
  local bucket="gs://$BACKUP_BUCKET" lifecycle
  if ! exists gcloud storage buckets describe "$bucket" --project="$PROJECT"; then
    run gcloud storage buckets create "$bucket" --project="$PROJECT" --location="$REGION" \
      --uniform-bucket-level-access --public-access-prevention --soft-delete-duration=0
  fi
  lifecycle="$(mktemp)"
  echo '{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 28}}]}' > "$lifecycle"
  cat "$lifecycle"
  run gcloud storage buckets update "$bucket" --project="$PROJECT" --uniform-bucket-level-access \
    --public-access-prevention --soft-delete-duration=0 --lifecycle-file="$lifecycle"
  rm -f "$lifecycle"
  run gcloud storage buckets add-iam-policy-binding "$bucket" --project="$PROJECT" \
    --member="serviceAccount:$BACKUP_EMAIL" --role=roles/storage.objectCreator
}

setup() {
  run gcloud services enable run.googleapis.com artifactregistry.googleapis.com \
    secretmanager.googleapis.com iam.googleapis.com cloudtasks.googleapis.com \
    storage.googleapis.com cloudscheduler.googleapis.com monitoring.googleapis.com --project="$PROJECT"

  if ! exists gcloud artifacts repositories describe "$REPO" --project="$PROJECT" --location="$REGION"; then
    run gcloud artifacts repositories create "$REPO" --project="$PROJECT" --location="$REGION" \
      --repository-format=docker
  fi
  # Keep the newest versions of each image and delete the rest. Production keeps
  # more: the version to go back to must still be there.
  local policy keep=2
  if [ "$ENVIRONMENT" = production ]; then
    keep=5
  fi
  policy="$(mktemp)"
  cat > "$policy" <<JSON
[
  {"name": "keep-newest", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": $keep}},
  {"name": "delete-older", "action": {"type": "Delete"}, "condition": {"tagState": "any"}}
]
JSON
  cat "$policy"
  run gcloud artifacts repositories set-cleanup-policies "$REPO" --project="$PROJECT" \
    --location="$REGION" --policy="$policy" --no-dry-run
  rm -f "$policy"

  local account
  for account in "$WEB_ACCOUNT" "$CRAWL_ACCOUNT" "$WATCHDOG_ACCOUNT" "$BACKUP_ACCOUNT" "${ANALYZE_JOBS[@]}"; do
    if ! exists gcloud iam service-accounts describe "$account@$PROJECT.iam.gserviceaccount.com" \
        --project="$PROJECT"; then
      run gcloud iam service-accounts create "$account" --project="$PROJECT"
    fi
  done

  create_secret "$WEB_DB_SECRET" "Database URL of the app's login (postgresql://...)" "$WEB_EMAIL"
  create_secret "$CLIENT_SECRET" "Google OAuth client secret" "$WEB_EMAIL"
  create_secret "$BACKUP_DB_SECRET" "Database URL of the backup's login, direct, not pooled (postgresql://...)" \
    "$BACKUP_EMAIL"
  create_backup_bucket
  create_random_secret "$COOKIE_SECRET"
  create_random_secret "$EXPORT_SECRET"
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
  run docker buildx build --platform linux/amd64 -f deploy/backup.Dockerfile -t "$IMAGES/backup:$IMAGE_TAG" -t "$IMAGES/backup:latest" --push .
}

# Copy what was built and tried in test, byte for byte, so production runs the very
# same images.
promote() {
  local registries="$REGISTRY" name from to source_digest copied_digest
  local digest=(docker buildx imagetools inspect --format '{{println .Manifest.Digest}}')
  if [ "$TEST_REGISTRY" != "$REGISTRY" ]; then
    registries="$TEST_REGISTRY,$REGISTRY"
  fi
  run gcloud auth configure-docker "$registries" --quiet
  # All five must be there before any is copied.
  for name in crawl pilot analyze web backup; do
    run "${digest[@]}" "$TEST_IMAGES/$name:$IMAGE_TAG"
  done
  for name in crawl pilot analyze web backup; do
    from="$TEST_IMAGES/$name:$IMAGE_TAG"
    to="$IMAGES/$name:$IMAGE_TAG"
    # Without --prefer-index=false a single-platform image is wrapped in a new
    # manifest list, and its digest is no longer test's.
    run docker buildx imagetools create --prefer-index=false --tag "$to" "$from"
    show "${digest[@]}" "$from"
    show "${digest[@]}" "$to"
    if [ "$DRY_RUN" -eq 0 ]; then
      source_digest="$("${digest[@]}" "$from")"
      copied_digest="$("${digest[@]}" "$to")"
      if [ -z "$source_digest" ] || [ "$source_digest" != "$copied_digest" ]; then
        echo "The copy of $name differs from test's: $source_digest there, $copied_digest here." >&2
        exit 1
      fi
    fi
  done
}

deploy() {
  if [ "$DRY_RUN" -eq 0 ] && { [ -z "$GOOGLE_CLIENT_ID" ] || [ -z "$BASE_URL" ]; }; then
    echo "Set GOOGLE_CLIENT_ID and BASE_URL in $SETTINGS." >&2
    exit 2
  fi
  # Open to the internet on purpose: the service does its own sign-in, checks its
  # own tokens, and the job has no Google identity worth anything to present.
  # Request bodies are held in memory, up to 12 MB from a job, so few requests at once.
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
    "--set-secrets=DATABASE_URL=$WEB_DB_SECRET:latest,GOOGLE_CLIENT_SECRET=$CLIENT_SECRET:latest,COOKIE_SECRET=$COOKIE_SECRET:latest,EXPORT_DIGEST_KEY=$EXPORT_SECRET:latest"
  # After a rollback the traffic is pinned to one revision, and a deploy alone
  # wouldn't move it to the new one.
  run gcloud run services update-traffic "$SERVICE" --project="$PROJECT" --region="$REGION" --to-latest

  # Jobs always run in the second generation environment.
  run gcloud run jobs deploy "$CHECK_JOB" --project="$PROJECT" --region="$REGION" \
    --image="$IMAGES/pilot:$IMAGE_TAG" --service-account="$CRAWL_EMAIL" --cpu=2 --memory=4Gi \
    --max-retries=0 --task-timeout=10m --tasks=1 \
    --command=python3 "--args=/checks/check_isolation.py"

  # The dump is a file in the job's memory, hence the 1Gi.
  run gcloud run jobs deploy "$BACKUP_JOB" --project="$PROJECT" --region="$REGION" \
    --image="$IMAGES/backup:$IMAGE_TAG" --service-account="$BACKUP_EMAIL" --cpu=1 --memory=1Gi \
    --max-retries=1 --task-timeout=15m --tasks=1 \
    "--set-env-vars=BACKUP_BUCKET=$BACKUP_BUCKET" \
    "--set-secrets=DATABASE_URL=$BACKUP_DB_SECRET:latest"

  run gcloud run services describe "$SERVICE" --project="$PROJECT" --region="$REGION" \
    "--format=value(status.url)"
}

# Back to an earlier revision of the service, with the jobs of the same version.
rollback() {
  local where=(--project="$PROJECT" --region="$REGION") image="" tag=TAG_OF_REVISION name number
  local describe=(gcloud run revisions describe "$REVISION" "${where[@]}"
    "--format=value(spec.containers[0].image)")
  # Cloud Run keeps a revision's image as a digest, not the tag it was deployed
  # with, so the registry is asked which tags that digest has.
  local digest=sha256:DIGEST_OF_REVISION tags="" candidate
  show "${describe[@]}"
  if [ "$DRY_RUN" -eq 0 ]; then
    image="$("${describe[@]}")"
    if [[ "${image##*/}" == *:* && "$image" != *@* ]]; then
      tag="${image##*:}"
      digest=""
    else
      digest="${image#"$IMAGES/web@"}"
      if ! [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        echo "Revision $REVISION has no image tag or digest of $IMAGES/web to go back to: $image" >&2
        exit 1
      fi
    fi
  fi
  if [ -n "$digest" ]; then
    local lookup=(gcloud artifacts docker images list "$IMAGES/web" --include-tags
      --project="$PROJECT" "--filter=version=$digest" "--format=value(tags)")
    show "${lookup[@]}"
    if [ "$DRY_RUN" -eq 0 ]; then
      tags="$("${lookup[@]}")"
      tag=""
      # Any commit's tag will do: the web image holds all of src/, so tags that
      # share a digest are the same code.
      while read -r candidate; do
        if [ "$candidate" != latest ] && [[ "$candidate" =~ ^[0-9A-Za-z._-]+$ ]]; then
          tag="$candidate"
          break
        fi
      done < <(printf '%s\n' "$tags" | tr ',; ' '\n\n\n')
      if [ -z "$tag" ]; then
        echo "Found no tag for $image in the registry (the clean-up policy may have deleted that version)." >&2
        exit 1
      fi
    fi
  fi
  if [ "$DRY_RUN" -eq 0 ]; then
    echo "Revision $REVISION has image tag $tag."
  fi
  # The backup job stays as it is: versions before it have no such image, and it
  # depends on none of the rest.
  # Before anything changes: the clean-up policy may have deleted an old version.
  for name in crawl analyze pilot; do
    run gcloud artifacts docker images describe "$IMAGES/$name:$tag" --project="$PROJECT"
  done
  run gcloud run jobs update "$APP_CRAWL_JOB" "${where[@]}" --image="$IMAGES/crawl:$tag"
  for number in 1 2 3; do
    run gcloud run jobs update "analyze-$number" "${where[@]}" --image="$IMAGES/analyze:$tag"
  done
  run gcloud run jobs update "$CHECK_JOB" "${where[@]}" --image="$IMAGES/pilot:$tag"
  run gcloud run services update-traffic "$SERVICE" "${where[@]}" --to-revisions="$REVISION=100"
  echo "Note: the next deploy sends traffic to its own new revision again."
}

# Created, or brought up to date: a daily POST by Cloud Scheduler, New York time.
schedule_http() {
  local name="$1" cron="$2" uri="$3" verb=create
  shift 3
  if exists gcloud scheduler jobs describe "$name" --project="$PROJECT" --location="$REGION"; then
    verb=update
  fi
  run gcloud scheduler jobs "$verb" http "$name" --project="$PROJECT" --location="$REGION" \
    "--schedule=$cron" --time-zone=America/New_York "--uri=$uri" --http-method=POST "$@" \
    --max-retry-attempts=3 --min-backoff=60s --attempt-deadline=5m
}

schedule() {
  if [ "$DRY_RUN" -eq 0 ] && [ -z "$BASE_URL" ]; then
    echo "Set BASE_URL in $SETTINGS." >&2
    exit 2
  fi
  local base="${BASE_URL:-https://BASE_URL}" cleanup
  cleanup="${base%/}/internal/cleanup"   # the service accepts a token made for exactly this
  run gcloud run jobs add-iam-policy-binding "$BACKUP_JOB" --project="$PROJECT" --region="$REGION" \
    --member="serviceAccount:$BACKUP_EMAIL" --role=roles/run.invoker
  schedule_http "$CLEANUP_SCHEDULE" "0 4 * * *" "$cleanup" \
    "--oidc-service-account-email=$WATCHDOG_EMAIL" "--oidc-token-audience=$cleanup"
  # Ten minutes after the clean-up, so that the database wakes once for both.
  schedule_http "$BACKUP_SCHEDULE" "10 4 * * *" \
    "https://run.googleapis.com/v2/projects/$PROJECT/locations/$REGION/jobs/$BACKUP_JOB:run" \
    "--oauth-service-account-email=$BACKUP_EMAIL"
}

# Cloud Monitoring's REST API: gcloud has no stable command for notification
# channels. The token goes to curl on stdin, never in an argument. The reply is
# left in $WORK/reply.json.
monitoring() {
  local method="$1" url="https://monitoring.googleapis.com/v3/$2" body="${3:-}" status
  local request=(curl -sS -X "$method" -H @- -o "$WORK/reply.json" -w "%{http_code}")
  if [ -n "$body" ]; then
    request+=(-H "Content-Type: application/json" --data-binary "@$body")
  fi
  echo "With the access token on curl's stdin:"
  show "${request[@]}" "$url"
  if [ "$DRY_RUN" -eq 0 ]; then
    status="$(printf 'Authorization: Bearer %s\n' "$TOKEN" | "${request[@]}" "$url")"
    if [ "$status" != 200 ]; then
      echo "Cloud Monitoring answered HTTP $status:" >&2
      # The reply can quote the address.
      ADDRESS="$ADDRESS" python3 -c 'import os, sys
text = open(sys.argv[1], errors="replace").read()
print(text.replace(os.environ["ADDRESS"], "EMAIL")[:2000])' "$WORK/reply.json" >&2
      exit 1
    fi
  fi
}

# Sets FOUND to the name of the channel or policy with this display name; empty if
# there is none, and always in a dry run.
find_named() {
  local kind="$1" title="$2"
  FOUND=""
  monitoring GET "projects/$PROJECT/$kind?pageSize=1000"
  if [ "$DRY_RUN" -eq 0 ]; then
    FOUND="$(python3 -c 'import json, sys
items = json.load(open(sys.argv[1])).get(sys.argv[2], [])
print(next((i["name"] for i in items if i.get("displayName") == sys.argv[3]), ""))' \
      "$WORK/reply.json" "$kind" "$title")"
  fi
}

# One email channel and the policies of deploy/alerts/. Run again, it updates
# what it finds by display name and adds nothing twice.
alerts() {
  local account=(gcloud config get account) token=(gcloud auth print-access-token)
  local channel title="Alerts by email" name file filled
  ADDRESS="$ALERT_EMAIL"
  TOKEN=""
  if [ -z "$ADDRESS" ]; then
    show "${account[@]}"
    if [ "$DRY_RUN" -eq 0 ]; then
      ADDRESS="$("${account[@]}")"
    fi
  fi
  if [ "$DRY_RUN" -eq 0 ] && ! [[ "$ADDRESS" =~ ^[^[:space:]\"\\]+@[^[:space:]\"\\]+$ ]]; then
    refuse "No email address for the alerts: set ALERT_EMAIL in $SETTINGS."
  fi
  show "${token[@]}"
  if [ "$DRY_RUN" -eq 0 ]; then
    TOKEN="$("${token[@]}")"
  fi
  WORK="$(mktemp -d)"   # readable by this user only
  trap 'rm -rf "$WORK"' EXIT

  # Shown with EMAIL in the address's place; only the file has the address.
  local body='{"type": "email", "displayName": "%s", "labels": {"email_address": "%s"}}\n'
  printf "$body" "$title" EMAIL
  printf "$body" "$title" "${ADDRESS:-EMAIL}" > "$WORK/channel.json"
  find_named notificationChannels "$title"
  channel="$FOUND"
  if [ -n "$channel" ]; then
    monitoring PATCH "$channel?updateMask=labels" "$WORK/channel.json"
  else
    monitoring POST "projects/$PROJECT/notificationChannels" "$WORK/channel.json"
    if [ "$DRY_RUN" -eq 0 ]; then
      channel="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["name"])' "$WORK/reply.json")"
    fi
  fi

  for file in job-failed service-errors daily-task; do
    filled="$WORK/$file.json"
    sed -e "s|PROJECT_ID|$PROJECT|g" -e "s|CHANNEL|${channel:-CHANNEL}|g" "deploy/alerts/$file.json" > "$filled"
    cat "$filled"
    name=""
    if [ "$DRY_RUN" -eq 0 ]; then
      name="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["displayName"])' "$filled")"
    fi
    find_named alertPolicies "$name"
    if [ -n "$FOUND" ]; then
      monitoring PATCH "$FOUND" "$filled"
    else
      monitoring POST "projects/$PROJECT/alertPolicies" "$filled"
    fi
  done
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
  echo "This deletes, in project $PROJECT: the service $SERVICE, the jobs $CHECK_JOB,"
  echo "$APP_CRAWL_JOB, ${ANALYZE_JOBS[*]} and $BACKUP_JOB, the scheduled tasks $CLEANUP_SCHEDULE and $BACKUP_SCHEDULE, the queue $QUEUE (its name can't be used again for some days),"
  echo "the secrets ${CONFIG_SECRETS[*]} ${KEY_SECRETS[*]} (with everyone's Claude keys),"
  echo "the service accounts $WEB_ACCOUNT, $CRAWL_ACCOUNT, $WATCHDOG_ACCOUNT, $BACKUP_ACCOUNT and ${ANALYZE_JOBS[*]},"
  echo "and the image repository $REPO with every image in it. APIs stay enabled."
  echo "The export fingerprint key $EXPORT_SECRET is kept: the database still holds fingerprints made with it."
  echo "Delete it by hand, and only together with the database."
  echo "The bucket $BACKUP_BUCKET is kept: it holds the only copies of the database outside it."
  echo "To delete it and every copy by hand: gcloud storage rm --recursive gs://$BACKUP_BUCKET --project=$PROJECT"
  echo "The alert policies and their email channel are left too: delete them by hand in Cloud Monitoring (Alerting)."
  if [ "$DRY_RUN" -eq 0 ]; then
    local answer=""
    read -rp "Type the project id to confirm: " answer
    if [ "$answer" != "$PROJECT" ]; then
      echo "Not confirmed; nothing deleted." >&2
      exit 1
    fi
  fi
  local where=(--project="$PROJECT" --region="$REGION") scheduled
  for scheduled in "$CLEANUP_SCHEDULE" "$BACKUP_SCHEDULE"; do
    remove gcloud scheduler jobs describe "$scheduled" --project="$PROJECT" --location="$REGION" -- \
      gcloud scheduler jobs delete "$scheduled" --project="$PROJECT" --location="$REGION" --quiet
  done
  remove gcloud run services describe "$SERVICE" "${where[@]}" -- \
    gcloud run services delete "$SERVICE" "${where[@]}" --quiet
  local job
  for job in "$CHECK_JOB" "$APP_CRAWL_JOB" "${ANALYZE_JOBS[@]}" "$BACKUP_JOB"; do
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
  for email in "$WEB_EMAIL" "$CRAWL_EMAIL" "$WATCHDOG_EMAIL" "$BACKUP_EMAIL" "${analyze_emails[@]}"; do
    remove gcloud iam service-accounts describe "$email" --project="$PROJECT" -- \
      gcloud iam service-accounts delete "$email" --project="$PROJECT" --quiet
  done
  remove gcloud artifacts repositories describe "$REPO" --project="$PROJECT" --location="$REGION" -- \
    gcloud artifacts repositories delete "$REPO" --project="$PROJECT" --location="$REGION" --quiet
}

"$COMMAND"
