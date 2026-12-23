# scraper0 HTTP API: tenants, jobs, schedules, items

JSON everywhere, apart from SSE streams. Times are ISO-8601 UTC. Errors use the shape
`{"error": {"code": "snake_case", "message": "human text"}}` with 400 / 401 / 403 / 404 / 409 / 413 / 422 / 429 / 502 status codes.
Sites, actions, reads and writes are in [api-v2.md](api-v2.md).

## Authentication

| Caller | How | Scope |
|---|---|---|
| Programs (hashtaglocal-backend, scripts) | `X-API-Key: s0_…` header (tenant API key) | that tenant |
| Dashboard users | `s0_session` HTTP-only cookie from Sign in with Google via Zer0 (below) | user's tenants; platform admin sees all |
| Cloud Tasks / Scheduler | `Authorization: Bearer <SCRAPER0_INTERNAL_TOKEN>` | `/internal/*` only |
| Local runners (`scraper0 agent`) | `Authorization: Bearer s0r_…` (runner token from pairing) | `/v1/runner/*` only: that person's jobs in that tenant |

When a session user belongs to several tenants, they pick one with the `X-Tenant: <tenant_id>` header. Without the header, their first tenant is used.
State-changing session requests must send the `X-Requested-With: scraper0` header (CSRF guard). API-key requests are exempt.
Roles: `platform_admin` (user flag), and per tenant `admin` or `member`. Members can read everything in their tenant and run jobs.
Only admins manage keys, sources, providers and members. The person's scraper0 role in Zer0 decides the rest (see Sign-in):
`admin` = platform admin; `editor` = their tenant memberships; `viewer` = the same, read-only (every state-changing
session request answers 403 `read_only`, except logout).

## Public

```
GET  /health                              → {"status":"ok","version":"<short sha>"}, 503 {"status":"error",…} when the database is down
                                          (zer0 agent standard; version = SCRAPER0_VERSION, set by the deploy; "dev" when unset)
GET  /api/health                          → {"status":"ok","message":"Service is running","db":"ok","version":"0.1.0"}   (legacy shape kept)
POST /v1/access-requests                  {name, email, organisation?, use_case?} → 201 {"data": {"id","status":"pending"}}
                                          (rate-limited per IP: 5/hour)
GET  /v1/meta                             → {"data": {"version", "entities": [builtin names], "connectors": [{name, source, description, actions}]}}
```

## Sign-in: Sign in with Google via Zer0

The only way to sign in, the same as every Zer0 agent (Zer0 identity contract v1, part B: OIDC authorization code with
PKCE). scraper0 is the Zer0 OIDC client `scraper0`. There is no password login, invite link or password change
(`POST /v1/auth/login`, `/v1/auth/accept-invite` and `/v1/auth/password` are gone: 404).

Settings: `SCRAPER0_ZER0_ISSUER` (`https://zer0.smalltech.in`), `SCRAPER0_ZER0_CLIENT_ID` (`scraper0`),
`SCRAPER0_ZER0_CLIENT_SECRET` (Secret Manager `scraper0-zer0-client-secret`), `SCRAPER0_ZER0_TENANT` (`smalltech`).
All four are required outside local/test: the API refuses to start without them. The redirect URI is
`SCRAPER0_FRONTEND_URL` + `/auth/zer0/callback`; the dashboard proxies `/auth/zer0/*` to the API, so the cookies are
first-party on the dashboard's origin.

```
GET  /v1/auth/config          → {"data": {"google_sign_in": bool}}
GET  /auth/zer0/start?next=/app → 303 to Zer0's authorization_endpoint (from discovery) with response_type=code, client_id,
                                redirect_uri, scope=openid email profile, state, nonce, code_challenge (S256), tenant;
                                sets s0_zer0_auth (state, nonce, PKCE verifier, next; Fernet-sealed with a key derived
                                from SCRAPER0_SECRET_KEY; HttpOnly, Path=/auth/zer0, 10 min)          | 404 zer0_disabled
GET  /auth/zer0/callback?code&state → 303 to `next` + Set-Cookie s0_session, or 303 /login?error=<code>
POST /v1/auth/logout          → 204 (ends scraper0's session only; "sign out everywhere" is Zer0's /logout)
GET  /v1/auth/me              → {"data": {"user": User, "tenants": [{id, slug, name, role, status}], "zer0_role"}}   | 401
User = {id, email, name, is_platform_admin}
```

The callback checks `state` against the cookie, redeems `code` at the `token_endpoint` (`client_secret_basic`,
`redirect_uri`, `code_verifier`), and verifies the ID token: RS256 with a key from Zer0's JWKS (cached ≤ 1 h, one
refetch on an unknown `kid`), `iss`, `aud` = client id, `exp`/`iat` with 60 s skew, lifetime ≤ 10 min, `nonce`, and
`tenant` = `SCRAPER0_ZER0_TENANT`. Error codes on `/login?error=`: `start_again` (no or wrong pending cookie / state),
`no_access` (no scraper0 role in Zer0, or Zer0 answered `access_denied`), `exchange_failed` (the code was refused),
`invalid_token`, `tenant`, `email` (no verified email), `conflict` (the email belongs to a user linked to another Zer0
account), `unavailable` (Zer0 unreachable), `zer0_error`.

People: the user linked to (`zer0_tenant`, `zer0_sub`), else the user with the same verified email (then linked; they
keep their memberships, keys and jobs), else a new user. At every sign-in the Zer0 role for scraper0 sets
`is_platform_admin` (`admin` → true, `editor`/`viewer` → false) and is stored on the session (`viewer` = read-only).
Tenant memberships and their roles stay in scraper0: tenant admins and platform admins add people by email.
Auto-join: at a person's first Zer0 sign-in (user created or first linked) with the role `editor`, they become a
`member` of the tenant `SCRAPER0_ZER0_AUTO_JOIN_TENANT` (slug) if their email is in `SCRAPER0_ZER0_AUTO_JOIN_DOMAIN`
(when set). Existing memberships are not changed; a missing tenant is logged (`zer0_auto_join_tenant_missing`) and skipped.

## Tenant (session or API key; tenant from key or X-Tenant)

```
GET    /v1/tenant                         → {"data": {id, slug, name, status, monthly_ai_budget_usd, ai_spend_this_month_usd,
                                                     ai_shared_spend_this_month_usd}}   (the budget caps shared spend; BYO spend is uncapped)
GET    /v1/members                        → {"data": [{user_id, email, name, role}]}
POST   /v1/members          (admin)       {email, role} → 201 {"data": {user_id, email, name, role}}   (adds or changes the role; a new
                                          email gets a user row, linked at their first Zer0 sign-in; they need a scraper0 role in Zer0)
DELETE /v1/members/{user_id} (admin)      → 204

GET    /v1/api-keys                       → {"data": [{id, name, prefix, created_at, last_used_at, revoked_at}]}
POST   /v1/api-keys        (admin)        {name} → 201 {"data": {id, name, prefix, key}}   (key shown once)
DELETE /v1/api-keys/{id}   (admin)        → 204 (revoke)

GET    /v1/ai/providers                   → {"data": {"shared": [ProviderPublic], "own": [ProviderPublic], "active": ProviderPublic|null}}
POST   /v1/ai/providers    (admin)        {name, model, vision_model?, api_key, price_in_per_mtok?, price_out_per_mtok?} → 201  (BYO router0 key; kind, if sent, must be router0; base_url is refused)
PATCH  /v1/ai/providers/{id} (admin)      {enabled?, is_default?, model?, vision_model?, api_key?, …} → 200
DELETE /v1/ai/providers/{id} (admin)      → 204
POST   /v1/ai/providers/{id}/test (admin) → {"data": {"ok": bool, "latency_ms", "error"?}}
GET    /v1/ai/usage?days=30               → {"data": {"total_usd", "by_day": [{day, usd, calls}], "by_purpose": [{purpose, usd, calls}], "budget_usd"}}
While `SCRAPER0_ROUTER0_API_KEY` is set (scraper0's own router0 token), every API start writes it into every router0
provider row, shared and per tenant; a key set through these endpoints lasts only until the next start.
ProviderPublic = {id, name, kind, model, vision_model, base_url, enabled, is_default, price_in_per_mtok, price_out_per_mtok, key_hint ("…ab12"), scope ("shared"|"tenant")}
kind = router0 (rows from before router0 keep their old kind, disabled and never used); base_url = the router0 endpoint

GET    /v1/entities                       → {"data": [EntitySpec]}     (built-in + this tenant's)
PUT    /v1/entities/{name} (admin)        {description, fields:[{name,type,required?,description?,choices?,weight?}]} → {"data": EntitySpec}  (version bumps)
DELETE /v1/entities/{name} (admin)        → 204
EntitySpec = {name, description, fields, version, builtin}
field type ∈ text | datetime | url | image | number | bool | enum | address
```

## Jobs (history)

Every scrape runs through an onboarded site and its locked action ([api-v2.md](api-v2.md)): learning and repair
(`site_learn`), refreshes (`site_refresh`: a read past its freshness, `POST …/refresh`, a schedule) and writes
(`site_write`). A `connector` job runs a code connector for a v2 lookup that outlives its request.

```
POST /v1/jobs                → 422 invalid_input (jobs are started through /v2/sites …)
GET  /v1/jobs?status=&kind=&limit=50&before=<created_at>  → {"data": [JobSummary]}
GET  /v1/jobs/{id}           → {"data": Job}
GET  /v1/jobs/{id}/events    → text/event-stream; events: `progress` {message, ...}, `log`, `done` {status}; resumes with Last-Event-ID
POST /v1/jobs/{id}/cancel    → {"data": Job}   (cooperative; running jobs stop at the next page)
Job = {id, kind, status, input, result, error, progress: {message, pages, items, llm_calls, recipes_learned}, source_id,
       site_id, action, created_at, started_at, finished_at}
kind ∈ site_refresh | site_learn | site_write | connector
status ∈ queued | running | succeeded | failed | cancelled
result (site_refresh) = {site_id, action, version, count, stored: {created, updated, unchanged}, plan_runs?: [RunStats], ai}
result (site_learn)   = {site_id, action, version, preview, implementation_snapshot, ai}
result (connector)    = {data: <connector payload>, ai: {...}}
RunStats = see recipes.md: requests, pages, items, ai_calls, ai_tokens, ai_by_step, entry, entry_changed_to,
           alternatives, retries, expect_failures, outcomes
```

Local jobs: a job whose action is `run_on: local` is run by a person's local runner, not by a worker
([local-runner.md](local-runner.md)). `Job` also carries `error_code` (string or `null`): the machine-readable
reason a local job failed (`runner_offline`, `runner_busy`, `runner_lost`, `render_failed`, `url_blocked`,
`off_site_redirect`, …; always `null` for other jobs). A failed local job's `result` holds `{"error": {code, message, step, evidence}, "runner": {…}}`.
`/internal/tick` also fails local jobs that were not claimed by their deadline or whose runner stopped
heartbeating.

## Local runners

The exact contract (request and response bodies, error codes, timing) is in [local-runner.md](local-runner.md).

```
GET    /v1/runners                        → {"data": [Runner]}                    (session: any member; API key: read-only, to find `run_as` accounts)
POST   /v1/runners                        {name?} → 201 {"data": {runner, pairing_code, expires_at}}   (session; your own runner)
DELETE /v1/runners/{id}                   → 204 (revoke; the owner or an admin)

POST   /v1/runner/pair                    {code, name, platform, agent_version, protocol} → 201 {"data": {runner_id, token, …}}   (no auth; rate-limited)
GET    /v1/runner/me                      → {"data": {runner_id, name, status, tenant, account, settings}}
DELETE /v1/runner/me                      → 204 (the runner revokes itself)
POST   /v1/runner/claim                   {wait_s?, agent_version, protocol} → {"data": {"job": RunnerJob|null}}
POST   /v1/runner/jobs/{id}/progress      {message?, data?} → {"data": {"cancel": bool}}
POST   /v1/runner/jobs/{id}/complete      {result, duration_ms} → {"data": {"status": "succeeded"}} | 413 payload_too_large (over 10 MB)
POST   /v1/runner/jobs/{id}/fail          {error: {code, message, step?, evidence?}, duration_ms} → {"data": {"status"}}
GET    /v1/runner/sites/{site_id}/sign-in → {"data": SignIn} | 404 site_not_onboarded | sign_in_unknown   (Phase 2: `agent login`)
POST   /v1/runner/sessions/{site_id}      {state: "ok"|"logged_out"} → {"data": {"sessions"}}            (Phase 2)
```

`/v1/runner/*` uses the runner token (`Authorization: Bearer s0r_…`), never the session cookie or an API key.
The job calls answer 404 `not_found` for a job that is not this runner's and 409 `job_not_running` for one that
already ended. `complete` authenticates the token before it reads the body. `POST` and `DELETE` on `/v1/runners`
refuse an API key (403 `forbidden`).

## Sources (schedules on site actions)

```
GET    /v1/sources                        → {"data": [Source]}
POST   /v1/sources         (admin)        {name, site_id, action (default fetch_events), interval_minutes ≥ 15, enabled?} → 201
                                           404 site_not_onboarded | 404 action_not_available (nothing locked) | 422 (not a list action)
PATCH  /v1/sources/{id}    (admin)        → 200
DELETE /v1/sources/{id}    (admin)        → 204
POST   /v1/sources/{id}/run (admin)       → 202 {"data": Job}   (refresh now; a joined refresh of another tenant → {id: null, kind, status})
Source = {id, name, site_id, action, interval_minutes, enabled, next_run_at, last_job: JobSummary|null}
```
The tick refreshes due schedules (joining a running refresh; a broken action keeps its hourly retry limit).

## Stored results and change feed

There is one item store, shared through sites:

- **Every item belongs to a site + action** and is shared by every tenant. Every refresh of that action updates the
  same rows, whoever triggers it. Item `id` = `itm_` + sha256(site_id | action | item_key)[:24], the same id v2 reads
  return.
- Each run bumps `last_seen_at` on every item it saw; `updated_at` moves only when the content changed (the image URL
  is not content). No versions are kept.

```
GET /v1/items?entity=&site=&action=&q=&sort=last_seen|updated|first_seen&limit=50&offset=0  → {"data": [Item], "total"}
GET /v1/items/sites                                       → {"data": [{site_id, items}]}   (sites holding visible items)
GET /v1/items/changes?entity=event&cursor=0&limit=500     → {"data": [{change: created|updated, item: Item}], "next_cursor": int, "has_more": bool}
Item = {id: "itm_…", entity, item_key, data, site_id, action, job_id, first_seen_at, last_seen_at,
        updated_at, changed_at (= updated_at)}
```
Every tenant sees the same items, in both the list and the change feed. Consumers store
`next_cursor` and pass it back as `cursor`, so they only ever see new or changed items. (`0004` restarted the feed:
cursors from before it are not valid.) `source_id` is no longer on items; `job_id` is the last job that saw the item.

## Platform admin (session with is_platform_admin)

```
GET    /v1/admin/tenants                  → {"data": [{id, slug, name, status, monthly_ai_budget_usd, ai_spend_this_month_usd, members, created_at}]}
POST   /v1/admin/tenants                  {slug, name, monthly_ai_budget_usd?, admin_email?} → 201 {"data": {tenant, admin: Member|null}}
PATCH  /v1/admin/tenants/{id}             {name?, status?, monthly_ai_budget_usd?} → 200
POST   /v1/admin/tenants/{id}/members     {email, role?: admin|member} → 201 {"data": {user_id, email, name, role}}
GET    /v1/admin/access-requests?status=pending → {"data": [AccessRequest]}
POST   /v1/admin/access-requests/{id}/approve {slug, name?, monthly_ai_budget_usd?} → {"data": {tenant, admin}}   (the requester's email is the tenant admin)
POST   /v1/admin/access-requests/{id}/reject  → 200
GET    /v1/admin/ai/providers             → {"data": [ProviderPublic]}          (shared providers)
POST   /v1/admin/ai/providers             same body as tenant BYO → 201        (shared)
PATCH  /v1/admin/ai/providers/{id}        → 200
DELETE /v1/admin/ai/providers/{id}        → 204
POST   /v1/admin/ai/providers/{id}/test   → {"data": {ok, latency_ms, error?}}
GET    /v1/admin/usage?days=30            → {"data": {"total_usd", "by_tenant": [{tenant_id, slug, usd, calls}], "by_day": [...]}}
```

## MCP for Zer0 (SMA-128)

```
POST /mcp      MCP Streamable HTTP, stateless JSON (initialize, ping, tools/list, tools/call)
```

`Authorization: Bearer <SCRAPER0_MCP_TOKEN>` (comma-separated allowed; unset = always 401). Every `tools/call` carries
`X-Zer0-Identity` (Zer0 contract A: RS256 from Zer0's JWKS, `aud` scraper0, `typ` zer0-identity, `tenant` =
SCRAPER0_ZER0_TENANT, role viewer or above); a refused call is an `isError` result with a plain reason. Read tools only
(`readOnlyHint: true`), in `services/mcp_tools.py`:

| Tool | What | Filters |
|---|---|---|
| `list_sites` | onboarded sites with their actions | `q` |
| `list_actions` | actions (recipes): status, locked version, health, `needs_login` | `site_id`, `status`, `kind` |
| `list_jobs` | runs, newest first: status, site/action, item counts, error (never the input) | `status`, `kind`, `site_id`, `from`, `to` (created) |
| `list_items` | stored items with fields and source link | `site_id`, `action`, `entity`, `q`, `dates` (first_seen / updated / last_seen), `from`, `to` |
| `monitoring` | per site / action / version: runs, failures, events created / updated / unchanged, totals by implementation (hard-coded / recipe / action plan), what started the runs. Platform-wide (every tenant's runs, same for everyone); no limit arg | `site_id` (one, or several comma-separated), `days` (default 30, 0 = all), `from` / `to` (IST days, included) |

Every list takes `limit` (default 20, max 50) and returns `total` and `truncated`; every row has `url` into the dashboard
(`SCRAPER0_PUBLIC_URL`, else `SCRAPER0_FRONTEND_URL`). Reach is the dashboard's: Zer0 `admin` sees every tenant's jobs
and items; others see the tenants they are a member of (sites, actions and built-in-entity items are shared). In
production the dashboard proxies `/mcp` and `/health` to the API, so Zer0 calls `https://scraper0.smalltech.in/mcp`.

## Internal (Cloud Tasks / Cloud Scheduler)

```
POST /internal/jobs/{id}/run      runs a queued job to completion inside this request (Cloud Run keeps CPU allocated)
POST /internal/tick               refreshes due schedules (sources); marks jobs whose heartbeat is > 10 min old as failed
```
