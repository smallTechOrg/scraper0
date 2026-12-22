# scraper0 architecture

```
                 ┌──────────────── Cloud Run: scraper0-web (Next.js) ───────────────┐
 browser ───────▶│ landing · /login · /app (tenant dashboard) · /admin (platform)     │── rewrites /v1, /v2, /api, /auth/zer0 ─┐
                 └────────────────────────────────────────────────────────────────────┘                            │
 programs (e.g. hashtaglocal-backend) ── X-API-Key ── /v2/sites/… ──┐                                               ▼
 Cloud Scheduler ────── /internal/tick (1/min) ─────────────────────┤      ┌──── Cloud Run: scraper0-api (FastAPI) ────────┐
 Cloud Tasks ────────── /internal/jobs/{id}/run ────────────────────┴─────▶│ api/      routes, auth (key | session), CSRF   │
                                                                            │ jobs/     submit → dispatch → run (atomic claim)│
                                                                            │ services/ sites, site_runs, site_calls, items,  │
                                                                            │           ai (providers, budget, metering)      │
                                                                            │ core/     plans · plan_learn · crawler · fetch ·│
                                                                            │           render · json_extract · llm           │
                                                                            │ events/   event engine, extractors, dedupe      │
                                                                            │ connectors/ TEAMEVEREST MYBHARATGOVIN           │
                                                                            │            IVOLUNTEERIN                         │
                                                                            │ site_plans/ SmartOne BLR (action plans)         │
                                                                            └──────────────┬─────────────────────────────────┘
                                                                                           │ ≤ 3 connections
                                                                       Cloud SQL (shared instance) · database `scraper0_<stage>`
```

## Concepts

- **Tenant:** an organisation using scraper0. A tenant admin (or a platform admin) adds people by email, with role
  `admin` or `member`. Programs authenticate with tenant API keys. Platform admins manage tenants, access requests and
  the shared AI providers.
- **Sign-in:** "Sign in with Google" via Zer0 (zer0.smalltech.in), like every Zer0 agent: OIDC code + PKCE, ID token
  verified against Zer0's JWKS, then scraper0's own session cookie. The person's scraper0 role in Zer0 decides:
  `admin` = platform admin, `editor` = their tenant memberships, `viewer` = the same, read-only. See [api.md](api.md).
- **Site:** a website, identified by its base URL. Sites are shared by every tenant.
- **Action:** something scraper0 can do on a site, either a read (`fetch_events`, `track_issue`) or a write
  (`report_issue`). Its implementation is *learned* (list plans), an *action plan* (a lookup or write written as
  data, e.g. SmartOne BLR) or *code* (a connector).
- **Version:** each learn or repair creates a draft version. An admin locks one, and only the locked version serves
  callers. A learned version holds its plans (`implementation_snapshot.plans`) plus the preview its cold run produced.
- **Plan:** the recipe, held as data. See [recipes.md](recipes.md).
- **Item:** a stored result per (site, action, item_key), shared by every tenant, with first seen, last seen and last
  changed times. Each change appends to `item_changes`, whose id is the change-feed cursor.
- **Job:** every learn, refresh and write is a job (`site_learn`, `site_refresh`, `site_write`; a `connector` job
  runs a lookup that outlives its request). Jobs have persisted progress events (served as SSE), a result,
  cancellation and a heartbeat. A **source** is a schedule that refreshes a locked list action.
- **Entity spec:** *what* to extract, described as data (fields, types, required flags). `event` is built in, and
  learned actions currently use it.
- **Local runner:** a program on a person's own machine (`scraper0 agent`) that runs the browser work of actions
  marked `run_on: local`, in a dedicated Chrome profile where that person is signed in. See "Local runner" below
  and [local-runner.md](local-runner.md).

## Learning versus running

Learning uses AI where it must. Running a locked plan doesn't; see [recipes.md](recipes.md) for the rule.

**Learning one seed URL:**

1. **Fetch the page.** If it is a JavaScript shell, render it in headless Chromium (`core/render.py`). That uses one
   browser on a dedicated thread, every sub-request passes the SSRF guard, and images, fonts and media are blocked.
   While the page renders, every fetch or XHR call is captured.
2. **If a captured call returns the entity,** `core/plan_learn.py` turns it into a plan. It confirms the mapping,
   paging, tokens and date filters by replaying the call without the browser.
3. **Otherwise the crawler walks the site** (`core/crawler.py`). Each page goes through the cheapest route first:
   structured data (JSON-LD, microdata, ICS, RSS) → the layout rules already learned in this run → heuristics → AI.
   An AI answer is turned into CSS rules for that page layout (`core/recipes.py`), verified by re-extracting the same
   page, and reused for every other page with that layout. The detail pages that produced items define the plan's
   link patterns.
4. **Run each plan cold,** with no browser and no AI. Its output is the version's preview.

**Running:** a refresh runs the locked version's plans (`services/site_runs.py`), or its code connector. The
results are upserted into `items`. Failures keep the stored items and count toward broken.

## AI

- **Providers:** every LLM call goes through router0, smallTech's OpenAI-compatible LLM gateway
  (`SCRAPER0_ROUTER0_BASE_URL`, default `https://api.router0.smalltech.in/v1`, `POST /chat/completions`), over plain
  HTTPS with retries. A provider is a router0 key plus router0 model names (text and vision); its kind is always
  `router0`. Groq, Anthropic and other endpoints are not supported: migration 0002 disabled any such rows, which are
  never used. The tenant's own (BYO) default provider is used first, then the platform-shared default.
- **Accounting:** each call writes an `ai_usage` row (tokens, USD, purpose, BYO or shared). Shared spend is capped by
  the tenant's `monthly_ai_budget_usd`; BYO spend is not.
- **Keys** are Fernet-encrypted at rest.
- **AI during reads:** reads use AI only to apply a tenant's event filter and categories. Those verdicts are cached
  per (tenant, item content, options).

## Local runner

Some sites block datacenter IPs or need a real person's signed-in session. For those, the browser runs on that
person's machine. Full contract: [local-runner.md](local-runner.md); phases: [roadmap.md](roadmap.md); AI use:
[agent.md](agent.md).

```
 programs (sales0, content0) ── X-API-Key ── /v2/sites/…/read|write {"run_as": "person@…"} ──▶ scraper0-api
                                                                                                  │ queues a job for
 person's machine: `scraper0 agent run`                                                           │ that person's runner
   └─ Chrome, dedicated profile ◀── runs the job ── POST /v1/runner/claim (every 3 s) ───────────▶│ (never dispatched to
                                 ── progress / complete / fail (Bearer s0r_…) ──────────────────▶ │  a Cloud Run worker)
```

- **Same concepts.** A local action is a site → action → version (draft → admin-locked) → job. `site_actions.run_on`
  says where its browser runs; cloud-capable actions stay on Cloud Run.
- **The runner calls in.** scraper0 never connects to a machine. The agent polls over HTTPS, so nothing needs CPU
  between requests and no request holds a DB connection while it waits.
- **Isolation.** A runner belongs to one tenant and one person; its token (`s0r_…`, stored hashed) can only claim
  jobs addressed to that person in that tenant.
- **The session stays local.** Cookies and credentials live in the runner's Chrome profile and are never sent.
  From Phase 2 the runner strips login tokens and private session data from everything it sends and logs
  (`core/redact.py`, applied on the machine), a local plan returns only its extract output, and render actions are
  refused on signed-in sites ([local-runner.md](local-runner.md) P2.1).
- **Pacing.** The server limits local jobs per person and site, with a `runner_pacing` row changed by one
  conditional `UPDATE` (`services/pacing.py`). From Phase 3 (LinkedIn): one call per 20 s, 2000 calls and 2000
  page loads a day (a page load is one navigation; reserved at submit, settled from the runner's reported usage),
  and a cool-down after a LinkedIn safety page (15 min after a rate limit or captcha, 5 min after a checkpoint or
  sign-out). Inside a call the runner paces itself (3 to 9 s, randomised, before every page action) and stops at
  the first safety page ([local-runner.md](local-runner.md) P3.5, P3.6).
- **Long reads.** A LinkedIn post search pass runs for minutes: callers submit with `timeout_s: 0` and follow the
  job (`GET /v1/jobs/{id}`, SSE). sales0's contract: [sales0-integration.md](sales0-integration.md).
- **No AI on the run path.** The agent has no AI client. Repair of a broken local plan uses AI on the server and
  ends in a draft an admin locks.
- **Fail fast.** `runner_not_found`, `runner_offline`, `runner_busy`, `runner_lost`, `runner_needs_login`,
  `runner_rate_limited` and (Phase 3) `runner_session_missing`, `site_rate_limited`, `site_captcha`,
  `site_checkpoint`, `runner_outdated` come back as codes; nothing waits for a machine beyond a 20 s claim window,
  except scheduled refreshes (Phase 6).
- **Code:** `services/runners.py` (registry, pairing, claim, deadlines, sign-in state), `services/pacing.py`,
  `api/routes_runner.py` (`/v1/runners`, `/v1/runner/*`), `agent/` (the CLI agent), `core/render.py`
  `render_in_context` (one render implementation for cloud and local), `core/action_plans.py`
  `ActionRunner.run_in_context` (one plan runner for cloud and local), `core/redact.py`, `core/urls.py` (the
  same-site rule and the SSRF predicate, standard library only, shared by the server and the agent); from Phase 3
  `core/safety.py` (a plan's safety rules: classifier and latches), `core/pace.py` (randomised bounded waits) and
  `core/collectors/` (vetted page readers a plan's `collect` step invokes, selectors from the plan:
  `feed_posts` for LinkedIn post cards).

## Constraints and why

| Constraint | Consequence |
|---|---|
| Local runner on Cloud Run | The runner polls (`POST /v1/runner/claim`, 3 s); a held long-poll would bill the instance whenever a runner is online. Deadlines are enforced inside requests: the waiting `/v2` call, the claim query, and `/internal/tick`. |
| SSRF on a person's machine | A local render can reach that person's network, so the SSRF guard runs on the runner (its DNS, every sub-request, redirects included through CDP `Fetch` interception), and a top-level navigation that leaves the job URL's host fails the job (`off_site_redirect`). The server does no DNS lookup: it checks strict URL syntax and that host, scheme and port match the site's `base_url`, and queues the URL it rebuilt. Rule and accepted limits: [local-runner.md](local-runner.md) "The same-site rule" and "SSRF". |
| Cloud Run: CPU only while a request is in flight | Jobs run inside a request: a read waiting up to `timeout_s`, or Cloud Tasks → `/internal/jobs/{id}/run` (Tasks' 30-min deadline < the 60-min request timeout; a retry finds the job already claimed). |
| Ephemeral filesystem | Connector state (BBMP cookies) lives in the DB. |
| ≤ 3 DB connections on the shared instance | `max-instances=1`, pool 2+1, every DB use is a short session, never held across network I/O; Postgres `CONNECTION LIMIT 3`. |
| Multi-tenant | Sites, actions and items are shared. Write records, AI usage, verdicts, API keys and jobs are per tenant. Portal passwords are encrypted in job input and shown as `***`. |
| SSRF | Every URL and every redirect hop must resolve to public IPs. Plans can only make GET or POST requests through the fetcher. |
