# Deploying scraper0 (Cloud Run)

Two Cloud Run services built from this repo:

| Service | Image | Notes |
|---|---|---|
| `scraper0-api` | `./Dockerfile` (Python + headless Chromium) | `max-instances=1`, 60-min timeout, 2 GiB, Direct VPC egress to Cloud SQL |
| `scraper0-web` | `frontend/Dockerfile` (Next.js standalone) | proxies `/v1/*`, `/v2/*`, `/api/*` and `/auth/zer0/*` to the API. Production: https://scraper0.smalltech.in |

Background work: **Cloud Tasks** queue `scraper0-jobs` calls `POST /internal/jobs/{id}/run`. **Cloud Scheduler** calls
`POST /internal/tick` every minute to run due sources and fail stale jobs. Both send `Authorization: Bearer $SCRAPER0_INTERNAL_TOKEN`.

## 1. Database (once): a `scraper0` database on the hashtaglocal Postgres instance

scraper0 shares the hashtaglocal Cloud SQL instance but gets **its own database and user**. Migrations, backups and
table names stay independent, and it can move out later with a `pg_dump`.

```sql
-- connect as an admin: gcloud sql connect <INSTANCE> --user=postgres
CREATE USER scraper0 WITH PASSWORD '<strong password>' CONNECTION LIMIT 3;   -- hard cap at the server too
CREATE DATABASE scraper0 OWNER scraper0;
```

`CONNECTION LIMIT 3` makes Postgres itself refuse a 4th connection. The app also caps its own pool (2 + 1 overflow) and
Cloud Run runs at most one instance. **If you ever raise `max-instances`, lower `SCRAPER0_DB_POOL_SIZE`** so that
`instances × (pool + overflow) ≤ 3`.

Trade-off: during a deploy, the old revision drains while the new one starts. For those seconds, a hard limit of 3 can refuse a
connection; the request then fails, and Cloud Tasks retries jobs. To avoid that, use `CONNECTION LIMIT 4` or set
`SCRAPER0_DB_POOL_SIZE=1` (1 + 1 overflow per instance).

Connection string (private IP via Direct VPC egress; the instance is at `10.110.112.7`):
`postgresql+psycopg://scraper0:<password>@10.110.112.7:5432/scraper0`

## 2. Secrets (once)

```bash
P=ai-agent-boilerplate0
s() { printf '%s' "$2" | gcloud --project $P secrets create "$1" --data-file=- 2>/dev/null || \
      printf '%s' "$2" | gcloud --project $P secrets versions add "$1" --data-file=-; }
s scraper0-db-url        'postgresql+psycopg://scraper0:<password>@10.110.112.7:5432/scraper0'
s scraper0-secret-key    "$(uv run scraper0 gen-secret-key)"        # Fernet key: encrypts AI keys + portal sessions
s scraper0-internal-token "$(openssl rand -base64 36)"
```

### router0 token (once per stage)

Every LLM call goes through router0. scraper0 has its own router0 token per stage in Secret Manager
`scraper0-<stage>-router0-api-key` (value added by hand; `scraper0-<stage>-run` may read it, infra
`product_scraper0.tf`). `deploy/deploy.sh` and `deploy-staging.yml` mount it as `SCRAPER0_ROUTER0_API_KEY`, and every
API start writes it into every router0 AI-provider row whose stored key differs (`bootstrap.sync_router0_key`; the log
line `router0_key_synced` has counts and row ids only). So while it is set it is the source of truth: a key changed in
the dashboard is replaced at the next start, for shared rows and tenant rows alike. Rotate: add a secret version, then
redeploy (or start a new revision).

### Sign-in: the Zer0 client secret (once)

scraper0 signs people in with Google through Zer0, like every Zer0 agent. It is Zer0's OIDC client `scraper0` (one
client for staging and production). The client secret is ONE random value kept in two Secret Manager secrets, piped
straight in and never printed:

| Secret | Read by |
|---|---|
| `zer0-oidc-secret-scraper0` | `zer0-run` (Zer0 mounts it as `ZER0_OIDC_SECRET_SCRAPER0`) |
| `scraper0-zer0-client-secret` | `scraper0-staging-run`, `scraper0-production-run` (`SCRAPER0_ZER0_CLIENT_SECRET`) |

```bash
python3 -c 'import secrets;print(secrets.token_urlsafe(48),end="")' \
  | tee >(gcloud --project $P secrets versions add zer0-oidc-secret-scraper0 --data-file=-) \
  | gcloud --project $P secrets versions add scraper0-zer0-client-secret --data-file=-
```

Grants are in the infra repo (`platform_runtime_accounts.tf`, `product_scraper0.tf`). On Zer0, the GitHub
`production` variable `ZER0_OIDC_CLIENTS` lists the client with both redirect URIs:
`scraper0=https://scraper0.smalltech.in/auth/zer0/callback https://scraper0-staging-web-a23rjysfbq-uc.a.run.app/auth/zer0/callback`.
To rotate, add a new version to both secrets, deploy Zer0, then deploy scraper0 (sign-ins in between fail).

**Who gets in:** people with a scraper0 role in Zer0 (`/admin/t/smalltech` on zer0.smalltech.in, or pre-assigned by
email). `admin` = platform admin, `editor` = the tenants they are a member of in scraper0, `viewer` = read-only.

**Back up `scraper0-secret-key`.** Without it, stored AI keys and BBMP sessions can't be decrypted. You would have to
re-enter the keys, and the BBMP sessions just log in again.

### Rotating `SCRAPER0_SECRET_KEY`

The Fernet key encrypts, at rest:

| Column | What |
|---|---|
| `ai_providers.api_key_enc` | AI provider API keys (shared and tenant BYO) |
| `connector_state.value_enc` | connector and site sessions (e.g. BBMP login cookies) |
| `jobs.input["auth_enc"]` | portal credentials submitted with jobs |

`SCRAPER0_SECRET_KEY_PREVIOUS` (optional) holds the key being retired. The API encrypts only with
`SCRAPER0_SECRET_KEY` and decrypts with either. While it is set, every API startup re-encrypts all three columns under
the current key: one transaction per table, values already under the current key are skipped (so it is idempotent), and
values that neither key decrypts are left untouched. The log has one `secret_key_reencrypt` line per column with counts
only (`total`, `current`, `reencrypted`, `undecryptable`), never values.

In Cloud Run, `SCRAPER0_SECRET_KEY_PREVIOUS` comes from the Secret Manager secret
`scraper0-<stage>-secret-key-previous`. `deploy/deploy.sh` mounts it (and grants the runtime service account access to
it) only while that secret exists, and drops the mount once it is gone. The staging workflow does the same, provided the
deployer service account can read secret metadata (`roles/secretmanager.viewer`); otherwise it warns and leaves the
mount as it is.

Never print a key. Every command below pipes values straight from one secret into another.

```bash
P=ai-agent-boilerplate0; STAGE=staging; N=scraper0-$STAGE        # or STAGE=production
gc() { gcloud --project "$P" "$@"; }

# 1. Keep the current key as the "previous" key.
gc secrets versions access latest --secret $N-secret-key | gc secrets create $N-secret-key-previous --data-file=-

# 2. Deploy. The new revision mounts SCRAPER0_SECRET_KEY_PREVIOUS (still equal to the current key, so the
#    startup pass finds nothing to re-encrypt).
STAGE=$STAGE ./deploy/deploy.sh

# 3. Add the new key as the latest version of the current secret.
uv run --quiet scraper0 gen-secret-key | tr -d '\n' | gc secrets versions add $N-secret-key --data-file=-

# 4. Deploy again. The new revision reads the new key, decrypts old values with the previous one, and re-encrypts
#    every column on startup.
STAGE=$STAGE ./deploy/deploy.sh

# 5. Check the counts: `undecryptable` should be 0 for every column.
gc logging read "resource.labels.service_name=\"$N-api\" AND jsonPayload.event=\"secret_key_reencrypt\"" \
  --limit 6 --format 'value(timestamp, jsonPayload.column, jsonPayload.total, jsonPayload.reencrypted, jsonPayload.undecryptable)'

# 6. Retire the old key: delete the previous secret, deploy (the mount is dropped), and disable the old version(s)
#    of the current secret.
gc secrets delete $N-secret-key-previous
STAGE=$STAGE ./deploy/deploy.sh
gc secrets versions list $N-secret-key                 # then: gc secrets versions disable <old version> --secret $N-secret-key
```

Step 2 comes before step 3 on purpose: Cloud Run resolves `:latest` whenever an instance starts, so once the new key
version exists, any cold start must already have the previous key mounted.

Before step 6, make sure a startup after the last old-key write reported `reencrypted=0`: a revision that was still
draining during step 4 may have written a few values with the old key. Any later cold start, or one more deploy,
re-runs the pass. To run it by hand against a database you can reach (exit code 1 if anything can't be decrypted):

```bash
export SCRAPER0_ENV=$STAGE SCRAPER0_DATABASE_URL=<a URL you can reach>
export SCRAPER0_SECRET_KEY="$(gc secrets versions access latest --secret $N-secret-key)"
export SCRAPER0_SECRET_KEY_PREVIOUS="$(gc secrets versions access latest --secret $N-secret-key-previous)"
uv run scraper0 reencrypt-secrets      # prints counts only
unset SCRAPER0_SECRET_KEY SCRAPER0_SECRET_KEY_PREVIOUS
```

A value counted as `undecryptable` was encrypted with neither key, so it was already unreadable before the rotation.
To fix it, re-enter that AI provider's key in the dashboard. Sessions log in again on their own, and a job whose
credentials can't be read fails and has to be resubmitted.

## 3. Deploy

```bash
STAGE=staging ./deploy/deploy.sh        # staging: dashboard on its run.app URL
STAGE=production ./deploy/deploy.sh     # production: dashboard at https://scraper0.smalltech.in (DOMAIN=…)
```

This script sets a stage up (it builds both images, sets the service settings, secrets and the scheduler). After that,
GitHub Actions rolls new images; both workflows run CI first and share the steps in `_deploy.yml`:

- `deploy-production.yml`: every push to `main`, or Actions → deploy-production → Run workflow.
- `deploy-staging.yml`: on demand, from any branch.

No secret values live in GitHub: Cloud Run reads them from Secret Manager (`scraper0-<stage>-*`). GitHub holds only
variables: `GCP_PROJECT`, `GCP_REGION`, `GCP_WORKLOAD_IDENTITY_PROVIDER` and `GCP_DEPLOYER_SA` (repository level:
`zer0-deployer`, staging only). The GitHub Environment `production` sets its own `GCP_DEPLOYER_SA`, a deployer that
can deploy only the production services. Its one-time grants (infra repo, or by hand):

```bash
P=ai-agent-boilerplate0; R=us-central1; D=scraper0-prod-deployer@$P.iam.gserviceaccount.com
gcloud iam service-accounts create scraper0-prod-deployer --project $P --display-name "scraper0 production deployer (GitHub Actions)"
for s in scraper0-production-api scraper0-production-web; do
  gcloud run services add-iam-policy-binding $s --region $R --project $P --member serviceAccount:$D --role roles/run.developer
done
for sa in scraper0-production-run scraper0-production-web-run; do
  gcloud iam service-accounts add-iam-policy-binding $sa@$P.iam.gserviceaccount.com --project $P \
    --member serviceAccount:$D --role roles/iam.serviceAccountUser
done
gcloud artifacts repositories add-iam-policy-binding scraper0 --location $R --project $P \
  --member serviceAccount:$D --role roles/artifactregistry.writer
gcloud projects add-iam-policy-binding $P --member serviceAccount:$D --role roles/secretmanager.viewer --condition None  # metadata only, for the key-rotation check
gcloud iam service-accounts add-iam-policy-binding $D --project $P --role roles/iam.workloadIdentityUser \
  --member principalSet://iam.googleapis.com/projects/870371939888/locations/global/workloadIdentityPools/github/attribute.repository/smallTechOrg/scraper0
gh variable set GCP_DEPLOYER_SA --env production --body $D
```

Rollback: Cloud Run → `scraper0-<stage>-api` / `-web` → Revisions → send traffic to the previous revision (a migration
that already ran stays; check its downgrade first). Production's dashboard is reached at
`scraper0.smalltech.in`: a Cloud Run domain mapping to `scraper0-production-web` (infra `product_scraper0.tf`) and the
GoDaddy record `CNAME scraper0 → ghs.googlehosted.com.`. `SCRAPER0_FRONTEND_URL` is that domain, so the Zer0 redirect
URI is `https://scraper0.smalltech.in/auth/zer0/callback`.

On every boot the API runs migrations under a Postgres advisory lock, then seeds idempotently: the
shared router0 provider (when `SCRAPER0_BOOTSTRAP_ROUTER0_API_KEY` is set) and the code actions. Every LLM call goes
through router0; AI keys are router0 keys, managed in the dashboard. Tenants are created by the platform admin from access
requests. Check it with `curl $API_URL/api/health`, which returns `db: ok`.

The schema starts from a single baseline migration (then `0002_router0_only`, `0003_zer0_sign_in`). A database created by an older schema history must be reset (dropped and
recreated empty) before deploying; there is no upgrade path from it.

## 4. Connect hashtaglocal-backend

hashtaglocal-backend calls the v2 API ([spec/hashtaglocal-integration.md](../spec/hashtaglocal-integration.md)).
Onboard and lock its sites in the dashboard, create an API key for its tenant (dashboard → API keys), and set
`SCRAPER0_BASE_URL` and `SCRAPER0_API_KEY` in the backend's environment.

## Local

```bash
cp .env.example .env
uv sync && uv run playwright install chromium     # chromium for JS sites and action plans
uv run scraper0 serve                               # http://127.0.0.1:5001, docs at /api/docs
cd frontend && npm install && npm run dev           # http://localhost:3000
```
