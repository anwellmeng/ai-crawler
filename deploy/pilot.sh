#!/usr/bin/env bash
# The cloud pilot (docs/WEB.md): creates, deploys, checks and removes its resources.
# Every gcloud and docker command is printed before it runs; --dry-run only prints.
#
#   PROJECT=... [REGION=us-central1] deploy/pilot.sh [--dry-run] setup|build|deploy|check|teardown
#
# PROJECT and REGION come from the environment, else from deploy/pilot.env (untracked).
# Images are tagged with the git commit ("-dirty" with uncommitted changes), and
# deploy uses that tag; IMAGE_TAG=... picks another, e.g. to roll back.
# Creating cloud resources costs money and needs the owner's go-ahead.
set -euo pipefail

cd "$(dirname "$0")/.."

env_project="${PROJECT:-}"
env_region="${REGION:-}"
if [ -f deploy/pilot.env ]; then
  # shellcheck disable=SC1091
  . deploy/pilot.env
fi
PROJECT="${env_project:-${PROJECT:-}}"
REGION="${env_region:-${REGION:-us-central1}}"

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
  run gcloud secrets add-iam-policy-binding "$name" --project="$PROJECT" \
    --member="serviceAccount:$WEB_EMAIL" --role=roles/secretmanager.secretAccessor
}

setup() {
  run gcloud services enable run.googleapis.com artifactregistry.googleapis.com \
    secretmanager.googleapis.com iam.googleapis.com --project="$PROJECT"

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
  for account in "$WEB_ACCOUNT" "$CRAWL_ACCOUNT"; do
    if ! exists gcloud iam service-accounts describe "$account@$PROJECT.iam.gserviceaccount.com" \
        --project="$PROJECT"; then
      run gcloud iam service-accounts create "$account" --project="$PROJECT"
    fi
  done

  create_secret "$DB_SECRET" "Database URL (postgresql://...)"
  create_secret "$ADMIN_SECRET" "Admin token (32+ characters)"
}

build() {
  run gcloud auth configure-docker "$REGISTRY" --quiet
  run docker buildx build --platform linux/amd64 -f deploy/crawl.Dockerfile -t "$IMAGES/crawl:$IMAGE_TAG" -t "$IMAGES/crawl:latest" --push .
  run docker buildx build --platform linux/amd64 -f deploy/pilot.Dockerfile \
    --build-arg "BASE=$IMAGES/crawl:$IMAGE_TAG" -t "$IMAGES/pilot:$IMAGE_TAG" -t "$IMAGES/pilot:latest" --push .
  run docker buildx build --platform linux/amd64 -f deploy/web.Dockerfile -t "$IMAGES/web:$IMAGE_TAG" -t "$IMAGES/web:latest" --push .
}

deploy() {
  # Open to the internet on purpose: the service checks its own tokens, and the
  # job has no Google identity worth anything to present.
  # A request body of up to 32 MB is held in memory, so few requests at once.
  run gcloud run deploy "$SERVICE" --project="$PROJECT" --region="$REGION" \
    --image="$IMAGES/web:$IMAGE_TAG" --service-account="$WEB_EMAIL" --allow-unauthenticated \
    --min-instances=0 --max-instances=2 --cpu=1 --memory=512Mi --concurrency=20 --cpu-throttling \
    "--set-secrets=DATABASE_URL=$DB_SECRET:latest,PILOT_ADMIN_TOKEN=$ADMIN_SECRET:latest"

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
  echo "This deletes, in project $PROJECT: the service $SERVICE, the jobs $CRAWL_JOB and $CHECK_JOB,"
  echo "the secrets $DB_SECRET and $ADMIN_SECRET, the service accounts $WEB_ACCOUNT and $CRAWL_ACCOUNT,"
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
  for job in "$CRAWL_JOB" "$CHECK_JOB"; do
    remove gcloud run jobs describe "$job" "${where[@]}" -- \
      gcloud run jobs delete "$job" "${where[@]}" --quiet
  done
  local secret
  for secret in "$DB_SECRET" "$ADMIN_SECRET"; do
    remove gcloud secrets describe "$secret" --project="$PROJECT" -- \
      gcloud secrets delete "$secret" --project="$PROJECT" --quiet
  done
  local email
  for email in "$WEB_EMAIL" "$CRAWL_EMAIL"; do
    remove gcloud iam service-accounts describe "$email" --project="$PROJECT" -- \
      gcloud iam service-accounts delete "$email" --project="$PROJECT" --quiet
  done
  remove gcloud artifacts repositories describe "$REPO" --project="$PROJECT" --location="$REGION" -- \
    gcloud artifacts repositories delete "$REPO" --project="$PROJECT" --location="$REGION" --quiet
}

"$COMMAND"
