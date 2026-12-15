#!/usr/bin/env bash
# Deploy scraper0 (API + dashboard) to Cloud Run. Idempotent: safe to re-run.
#
#   STAGE=staging ./deploy/deploy.sh          # or STAGE=production (dashboard at https://scraper0.smalltech.in)
#
# Creates (if missing) everything for the stage, all named scraper0-<stage>-*:
#   - database + user on the shared Cloud SQL instance (private IP, Direct VPC egress)
#   - secrets (generated, never printed): db url, Fernet key, internal token
#     (+ scraper0-<stage>-secret-key-previous is mounted when it exists: key rotation, docs/deploy.md)
# Sign-in is "Sign in with Google" via Zer0 (OIDC client `scraper0`): the client secret must already be in Secret
# Manager as scraper0-zer0-client-secret (same value as Zer0's zer0-oidc-secret-scraper0; docs/deploy.md).
#   - a service account that can read only those secrets and enqueue to its own queue
#   - Cloud Tasks queue, API + web Cloud Run services, Cloud Scheduler tick
set -euo pipefail

: "${PROJECT:=ai-agent-boilerplate0}"
: "${REGION:=us-central1}"
: "${STAGE:=staging}"
: "${SQL_INSTANCE:=ai-agent-db}"
: "${SQL_HOST:=10.110.112.7}"            # private IP of SQL_INSTANCE
: "${VPC_NETWORK:=default}"
: "${VPC_SUBNET:=default}"
: "${ZER0_ISSUER:=https://zer0.smalltech.in}"
: "${ZER0_TENANT:=smalltech}"
: "${ZER0_CLIENT_ID:=scraper0}"
: "${ZER0_AUTO_JOIN_TENANT:=smalltech}"   # first-time Zer0 editors join this scraper0 tenant as member
: "${ZER0_AUTO_JOIN_DOMAIN:=smalltech.in}"
ZER0_SECRET="scraper0-zer0-client-secret"     # one Zer0 client for staging and production
# The dashboard's public name. Production: scraper0.smalltech.in (Cloud Run domain mapping, infra repo). Staging has
# none and uses its run.app URL. The Zer0 redirect URI is <dashboard URL>/auth/zer0/callback: register it in Zer0.
if [ -z "${DOMAIN+x}" ]; then [ "$STAGE" = production ] && DOMAIN=scraper0.smalltech.in || DOMAIN=""; fi

NAME="scraper0-${STAGE}"
DB_NAME="scraper0_${STAGE//-/_}"
DB_USER="$DB_NAME"
API_SERVICE="${NAME}-api"
WEB_SERVICE="${NAME}-web"
QUEUE="${NAME}-jobs"
SA_ID="${NAME}-run"
SA="${SA_ID}@${PROJECT}.iam.gserviceaccount.com"
REPO="${REGION}-docker.pkg.dev/${PROJECT}/scraper0"
TAG="$(git rev-parse --short HEAD)$(git diff --quiet HEAD -- src frontend migrations pyproject.toml uv.lock Dockerfile || echo -dirty)-$(date +%m%d%H%M)"
gc() { gcloud --project "$PROJECT" --quiet "$@"; }
secret_name() { echo "${NAME}-$1"; }

echo "==> [$NAME] APIs"
gc services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  cloudtasks.googleapis.com cloudscheduler.googleapis.com secretmanager.googleapis.com sqladmin.googleapis.com >/dev/null

echo "==> artifact registry"
gc artifacts repositories describe scraper0 --location "$REGION" >/dev/null 2>&1 || \
  gc artifacts repositories create scraper0 --repository-format docker --location "$REGION"

echo "==> service account"
gc iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gc iam service-accounts create "$SA_ID" --display-name "scraper0 ${STAGE} (Cloud Run)"
gc iam service-accounts describe "${NAME}-web-run@${PROJECT}.iam.gserviceaccount.com" >/dev/null 2>&1 || \
  gc iam service-accounts create "${NAME}-web-run" --display-name "scraper0 ${STAGE} dashboard (Cloud Run, no roles)"

echo "==> database ${DB_NAME} on ${SQL_INSTANCE}"
DB_PASSWORD_SECRET="$(secret_name db-password)"
# Cloud SQL password policy: lower + upper + digit + symbol. Symbols kept URL-safe ("-" "_" ".") for the DB URL.
gen_db_password() { printf '%s-Aa1.%s' "$(openssl rand -hex 12)" "$(openssl rand -base64 12 | tr -d '/+=\n')"; }
strong() { [[ "$1" =~ [a-z] && "$1" =~ [A-Z] && "$1" =~ [0-9] && "$1" =~ [-_.] && ${#1} -ge 16 ]]; }
if ! gc secrets describe "$DB_PASSWORD_SECRET" >/dev/null 2>&1; then
  gen_db_password | gc secrets create "$DB_PASSWORD_SECRET" --data-file=- >/dev/null
fi
DB_PASSWORD="$(gc secrets versions access latest --secret "$DB_PASSWORD_SECRET")"
if ! strong "$DB_PASSWORD"; then
  gen_db_password | gc secrets versions add "$DB_PASSWORD_SECRET" --data-file=- >/dev/null
  DB_PASSWORD="$(gc secrets versions access latest --secret "$DB_PASSWORD_SECRET")"
fi
if gc sql users list --instance "$SQL_INSTANCE" --format="value(name)" | grep -qx "$DB_USER"; then
  gc sql users set-password "$DB_USER" --instance "$SQL_INSTANCE" --password "$DB_PASSWORD" >/dev/null
else
  gc sql users create "$DB_USER" --instance "$SQL_INSTANCE" --password "$DB_PASSWORD" >/dev/null
fi
gc sql databases describe "$DB_NAME" --instance "$SQL_INSTANCE" >/dev/null 2>&1 || \
  gc sql databases create "$DB_NAME" --instance "$SQL_INSTANCE" >/dev/null

echo "==> secrets"
ensure_secret() {   # name, value-generating command (only run when the secret is new)
  local s; s="$(secret_name "$1")"
  if ! gc secrets describe "$s" >/dev/null 2>&1; then
    eval "$2" | gc secrets create "$s" --data-file=- >/dev/null
  fi
}
printf 'postgresql+psycopg://%s:%s@%s:5432/%s' "$DB_USER" "$DB_PASSWORD" "$SQL_HOST" "$DB_NAME" > /tmp/.s0dburl.$$
if gc secrets describe "$(secret_name db-url)" >/dev/null 2>&1; then
  [ "$(gc secrets versions access latest --secret "$(secret_name db-url)")" = "$(cat /tmp/.s0dburl.$$)" ] || \
    gc secrets versions add "$(secret_name db-url)" --data-file=/tmp/.s0dburl.$$ >/dev/null
else
  gc secrets create "$(secret_name db-url)" --data-file=/tmp/.s0dburl.$$ >/dev/null
fi
rm -f /tmp/.s0dburl.$$
unset DB_PASSWORD
ensure_secret secret-key     "uv run --quiet scraper0 gen-secret-key | tr -d '\n'"
ensure_secret internal-token "openssl rand -base64 36 | tr -d '\n'"
for s in db-url secret-key internal-token; do
  gc secrets add-iam-policy-binding "$(secret_name $s)" --member "serviceAccount:$SA" \
    --role roles/secretmanager.secretAccessor >/dev/null
done
if ! gc secrets describe "$ZER0_SECRET" >/dev/null 2>&1; then
  echo "Secret $ZER0_SECRET is missing: create the Zer0 client secret first (docs/deploy.md, Sign-in)" >&2; exit 1
fi
gc secrets add-iam-policy-binding "$ZER0_SECRET" --member "serviceAccount:$SA" \
  --role roles/secretmanager.secretAccessor >/dev/null
API_SECRETS="SCRAPER0_DATABASE_URL=$(secret_name db-url):latest,SCRAPER0_SECRET_KEY=$(secret_name secret-key):latest,SCRAPER0_INTERNAL_TOKEN=$(secret_name internal-token):latest,SCRAPER0_ZER0_CLIENT_SECRET=${ZER0_SECRET}:latest"
# scraper0's own router0 token (scraper0-<stage>-router0-api-key, value added by hand; access granted in the infra
# repo): mounted as SCRAPER0_ROUTER0_API_KEY, which every start writes into the router0 AI-provider rows.
if gc secrets describe "$(secret_name router0-api-key)" >/dev/null 2>&1; then
  gc secrets add-iam-policy-binding "$(secret_name router0-api-key)" --member "serviceAccount:$SA" \
    --role roles/secretmanager.secretAccessor >/dev/null
  API_SECRETS+=",SCRAPER0_ROUTER0_API_KEY=$(secret_name router0-api-key):latest"
else
  echo "    no $(secret_name router0-api-key): router0 provider keys stay as stored in the database"
fi
# MCP for Zer0 (production): scraper0-mcp-token (infra repo; same value as Zer0's zer0-mcp-token-scraper0), mounted as
# SCRAPER0_MCP_TOKEN once it has a version. Without it POST /mcp answers 401.
if [ "$STAGE" = production ] && [ -n "$(gc secrets versions list scraper0-mcp-token --filter state=enabled --format 'value(name)' 2>/dev/null)" ]; then
  API_SECRETS+=",SCRAPER0_MCP_TOKEN=scraper0-mcp-token:latest"
fi
# Key rotation (docs/deploy.md): while scraper0-<stage>-secret-key-previous exists, mount it as
# SCRAPER0_SECRET_KEY_PREVIOUS. Never created here. Once it is deleted, the next deploy drops the mount
# (--set-secrets below replaces the whole list).
if gc secrets describe "$(secret_name secret-key-previous)" >/dev/null 2>&1; then
  echo "    key rotation in progress: mounting SCRAPER0_SECRET_KEY_PREVIOUS from $(secret_name secret-key-previous)"
  gc secrets add-iam-policy-binding "$(secret_name secret-key-previous)" --member "serviceAccount:$SA" \
    --role roles/secretmanager.secretAccessor >/dev/null
  API_SECRETS+=",SCRAPER0_SECRET_KEY_PREVIOUS=$(secret_name secret-key-previous):latest"
fi

echo "==> Cloud Tasks queue"
gc tasks queues describe "$QUEUE" --location "$REGION" >/dev/null 2>&1 || \
  gc tasks queues create "$QUEUE" --location "$REGION" --max-concurrent-dispatches 2 --max-attempts 3 --min-backoff 30s
gc tasks queues add-iam-policy-binding "$QUEUE" --location "$REGION" --member "serviceAccount:$SA" \
  --role roles/cloudtasks.enqueuer >/dev/null

echo "==> build API image ($TAG)"
gc builds submit --tag "$REPO/api:$TAG" .

echo "==> deploy API"
# max-instances=1 + pool 2 (+1 overflow): ≤ 3 connections on the shared instance.
# 60-min timeout: long jobs run inside a request (wait=true, or Cloud Tasks → /internal/jobs/{id}/run).
gc run deploy "$API_SERVICE" --image "$REPO/api:$TAG" --region "$REGION" --service-account "$SA" \
  --allow-unauthenticated --port 8080 --timeout 3600 --cpu 1 --memory 2Gi --concurrency 20 \
  --min-instances 0 --max-instances 1 --cpu-boost \
  --network "$VPC_NETWORK" --subnet "$VPC_SUBNET" --vpc-egress private-ranges-only \
  --set-env-vars "^|^SCRAPER0_ENV=${STAGE}|SCRAPER0_JOB_MODE=cloud_tasks|SCRAPER0_DB_POOL_SIZE=2|SCRAPER0_DB_MAX_OVERFLOW=1|SCRAPER0_COOKIE_SECURE=true|SCRAPER0_ZER0_ISSUER=${ZER0_ISSUER}|SCRAPER0_ZER0_TENANT=${ZER0_TENANT}|SCRAPER0_ZER0_CLIENT_ID=${ZER0_CLIENT_ID}|SCRAPER0_ZER0_AUTO_JOIN_TENANT=${ZER0_AUTO_JOIN_TENANT}|SCRAPER0_ZER0_AUTO_JOIN_DOMAIN=${ZER0_AUTO_JOIN_DOMAIN}|SCRAPER0_CLOUD_TASKS_QUEUE=projects/${PROJECT}/locations/${REGION}/queues/${QUEUE}" \
  --set-secrets "$API_SECRETS"
API_URL="$(gc run services describe "$API_SERVICE" --region "$REGION" --format 'value(status.url)')"

echo "==> build + deploy dashboard (API URL is compiled into the Next.js rewrites)"
gc builds submit frontend --config deploy/cloudbuild-web.yaml --substitutions "_IMAGE=$REPO/web:$TAG,_API_URL=$API_URL"
gc run deploy "$WEB_SERVICE" --image "$REPO/web:$TAG" --region "$REGION" --allow-unauthenticated \
  --service-account "${NAME}-web-run@${PROJECT}.iam.gserviceaccount.com" \
  --port 8080 --cpu 1 --memory 512Mi --min-instances 0 --max-instances 3
WEB_URL="$(gc run services describe "$WEB_SERVICE" --region "$REGION" --format 'value(status.url)')"
[ -n "$DOMAIN" ] && WEB_URL="https://${DOMAIN}"

echo "==> wire URLs back into the API"
gc run services update "$API_SERVICE" --region "$REGION" \
  --update-env-vars "^|^SCRAPER0_PUBLIC_BASE_URL=${API_URL}|SCRAPER0_FRONTEND_URL=${WEB_URL}|SCRAPER0_PUBLIC_URL=${WEB_URL}|SCRAPER0_CORS_ORIGINS=[\"${WEB_URL}\"]"

echo "==> Cloud Scheduler tick (every minute)"
TOKEN="$(gc secrets versions access latest --secret "$(secret_name internal-token)")"
if gc scheduler jobs describe "${NAME}-tick" --location "$REGION" >/dev/null 2>&1; then
  gc scheduler jobs update http "${NAME}-tick" --location "$REGION" --schedule "* * * * *" \
    --uri "${API_URL}/internal/tick" --http-method POST --update-headers "Authorization=Bearer ${TOKEN}" >/dev/null
else
  gc scheduler jobs create http "${NAME}-tick" --location "$REGION" --schedule "* * * * *" \
    --uri "${API_URL}/internal/tick" --http-method POST --headers "Authorization=Bearer ${TOKEN}" \
    --attempt-deadline 300s >/dev/null
fi
unset TOKEN

echo
echo "API:       $API_URL   (health: $API_URL/health, docs: $API_URL/api/docs, MCP: ${WEB_URL}/mcp)"
echo "Dashboard: $WEB_URL"
echo "Sign-in:   Google via Zer0 ($ZER0_ISSUER, tenant $ZER0_TENANT, client $ZER0_CLIENT_ID); redirect URI ${WEB_URL}/auth/zer0/callback"
echo "           platform admins = Zer0 role admin for scraper0; check: curl -sI ${WEB_URL}/auth/zer0/start"
