# Roadmap: local browser automation (SMA-187)

This roadmap covers one capability only: the **local runner** ([local-runner.md](local-runner.md)). The rest of
scraper0 is already built and is described by the other files in `spec/`.

## What and who

- **What:** scraper0 can run a browser job on a person's own machine, in a dedicated Chrome profile where that
  person is signed in, for sites that cannot be reached or acted on from GCP.
- **Who:** people at smallTech tenants who pair a runner (`/app/runners`, `scraper0 agent`); the backends that call
  scraper0 for them (sales0: LinkedIn lead research; content0: posting to LinkedIn and X); tenant admins who lock
  actions and watch failures.
- **Unchanged for callers:** the `/v2/sites/{site}/actions/{action}/read|write` API. A local call adds one body
  field, `run_as`.

## Success criteria

- [ ] A person pairs a runner with a code from `/app/runners` and sees it go online within 10 s of `scraper0 agent run`.
- [ ] A `/v2` read of a locked local render action, naming that person, returns the page rendered in their Chrome
      profile (HTML and captured xhr/fetch calls) through the normal job.
- [ ] Once a stopped runner shows offline (45 s after its last call), the same call answers 503 `runner_offline`
      within 1 s and creates no job.
- [ ] Another person's runner, or a runner of another tenant, can never claim the job (tested).
- [ ] A local run makes zero LLM calls (the agent imports and calls no AI client; tested by the job's `ai` block
      and by import).
- [ ] No cookie, password or credential header from the runner's profile reaches scraper0 (tested on the wire format).
- [ ] Existing `/v2` calls, without `run_as`, behave exactly as before (the existing suite stays green).
- [ ] (Phase 2) A LinkedIn profile, company or search read returns structured output; a logged-out profile answers
      `runner_needs_login` and shows in `/app/runners`.
- [ ] (Phase 3) A post to LinkedIn or X runs only from an admin-locked write version; a failure names the step and
      carries a screenshot; nothing is ever submitted twice for one idempotency key.
- [ ] (Phase 4) A failed local action can be repaired into a new draft version, which an admin locks.

## Out of scope

- A desktop or tray application, an installer, auto-update, Windows as a supported platform.
- Driving the person's everyday Chrome profile, or a browser extension.
- Sending cookies or sessions to the cloud, or running a person's session from Cloud Run.
- More than one runner or more than one site identity per person per tenant.
- Proxies, residential IP pools, captcha solving on the runner.
- New cloud resources (buckets, queues, Pub/Sub, websockets). Anything that would need one is marked deferred.

## Phases of Development

**Scaffold:** not applicable. The project exists and runs; there is no skeleton to build. The baseline every phase
starts from, checked before the first slice is written:

```bash
uv sync && uv run ruff check src tests && uv run pytest -q
```

Expected: exactly three failures, all in `tests/test_api.py` and all present on `main` before this work
(`test_api_keys_and_isolation`, `test_refresh_items_and_change_feed`, `test_ai_unavailable_is_reported_not_silent`).
Date-dependent fixtures are suspected; the cause was not investigated and they are not fixed by this work.
Every gate below is "no new failures".

---

### Phase 1: Pair a runner and render a page locally

**Goal.** The transport, proved end to end with no site-specific logic: pairing code from `/app/runners` →
`scraper0 agent pair <code>` → `scraper0 agent run` shows the runner online → a locked render action called through
`/v2` with `run_as` is claimed by that person's runner, rendered in the dedicated Chrome profile, and its result
returns through the normal job; `runner_offline` at once when the runner is not running.

**Capabilities (4).** Runner registry and pairing · runner protocol (claim, heartbeat, progress, complete, fail,
deadlines) · local render action through `/v2` with `run_as` and fail-fast errors · the agent CLI with its
dedicated Chrome profile · (UI for all of it: `/app/runners`).

**Slices.** A, C and D have no dependency on each other and start together. B builds against A's contract (below)
and can be written at the same time; its tests run once A has landed. E starts when A, B and C have landed.

| Slice | Owns (only these files) | Depends on |
|---|---|---|
| **A. runner-core** (backend) | `src/scraper0/db/models.py`, `migrations/versions/0005_local_runners.py`, `src/scraper0/config.py`, `.env.example`, `src/scraper0/services/runners.py` (new), `src/scraper0/api/routes_runner.py` (new), `src/scraper0/api/app.py`, `src/scraper0/jobs/runner.py`, `src/scraper0/jobs/scheduler.py`, `tests/test_runners.py` (new) | none |
| **B. v2-local-calls** (backend) | `src/scraper0/services/sites.py`, `src/scraper0/services/site_calls.py`, `src/scraper0/api/routes_v2.py`, `src/scraper0/services/recipe_export.py`, `tests/test_local_calls.py` (new) | A: the `Job` and `SiteAction` columns, and the `services/runners.py` functions listed below |
| **C. agent** (CLI) | `src/scraper0/cli.py`, `src/scraper0/agent/` (new: `__init__.py`, `cli.py`, `store.py`, `client.py`, `browser.py`, `wire.py`, `loop.py`, `demo.py`), `src/scraper0/core/render.py`, `README.md`, `tests/test_agent.py` (new), `tests/test_agent_browser.py` (new, `browser` marker), `tests/runner_fake.py` (new) | the protocol in [local-runner.md](local-runner.md) only. `cli.py`'s `create-runner-pairing` command calls A's `create_pairing`. |
| **D. runners-ui** (frontend) | `frontend/lib/api.ts`, `frontend/app/app/layout.tsx`, `frontend/app/app/runners/page.tsx` (new) | the dashboard API and `/v2` additions in [local-runner.md](local-runner.md) only |
| **E. end-to-end** (tests) | `tests/test_local_runner_e2e.py` (new), `tests/smoke_local_runner.py` (new) | A, B, C |

No file appears in two slices. `spec/` and `NOTES.md` belong to the spec-writer. No slice adds a dependency:
`pyproject.toml`, `uv.lock`, `frontend/package.json` and `tests/conftest.py` are not touched (httpx, Playwright and
structlog are already there).

**Slice A: what it builds.** Everything in [local-runner.md](local-runner.md) under "Data model", "Runner protocol
v1", "Dashboard API", the four `runner_*` settings, the `run_job` guard, `job_public.error_code`, the access-log
skip, and the tick sweep. Its service interface, which B and C call:

```python
# src/scraper0/services/runners.py     (errors are services.sites.SiteError(status, code, message, **extra))
TOKEN_PREFIX = "s0r_"
PROTOCOL = 1
RUNNER_UNAVAILABLE = {"runner_offline", "runner_busy", "runner_lost", "runner_needs_login"}   # → 503 in /v2

def create_pairing(s, tenant_id: str, user_id: str, name: str | None = None) -> tuple[Runner, str, datetime]
    # → (runner, pairing code as shown "XXXXX-XXXXX", expires_at); SiteError(409, "runner_exists")
def pair(code: str, name: str | None, platform: str, agent_version: str) -> dict       # the /pair "data"
def runner_for_token(s, raw: str | None) -> Runner        # SiteError 401 invalid_runner_token | runner_revoked, 403
def status_of(r: Runner, at: datetime | None = None) -> str    # pending | expired | online | offline | revoked
def runner_public(s, r: Runner, viewer_user_id: str | None) -> dict
def revoke(s, r: Runner) -> None

def resolve_account(tenant_id: str, email: str) -> dict
    # → {"runner_id", "user_id", "email"} for a paired, unrevoked, ONLINE runner of that member.
    # SiteError(404, "runner_not_found") | SiteError(503, "runner_offline"). Logs local_call_refused.
def submit_local(tenant_id: str, user_id: str, kind: str, input: dict) -> str
    # adds a queued job (runner.add_job) with runner_user_id and claim_deadline_at; never dispatches → job id
def wait_local(job_id: str, timeout_s: float) -> str | None
    # as site_calls.wait_job (final status, or None when still running at the timeout), and on every poll fails
    # an unclaimed job past its deadline (runner_offline | runner_busy) or a running one with no heartbeat
    # (runner_lost). No DB session is held between polls.
def claim(runner_id: str, wait_s: float = 0) -> dict | None           # → RunnerJob
def report_progress(runner_id: str, job_id: str, message: str | None, data: dict | None) -> bool   # → cancel
def complete(runner_id: str, job_id: str, result: dict, duration_ms: int) -> str
def fail(runner_id: str, job_id: str, error: dict, duration_ms: int) -> str
def sweep() -> dict        # {"unclaimed_failed": n, "lost_failed": n}; called by jobs.scheduler.tick
```

`complete` checks the result against the job's `input.local.type` (`render`: an object with string `html`, string
`final_url`, a list `requests` of at most 60 objects) and stores `{"data": result, "runner": {…}}`.
Tests in `tests/test_runners.py` cover at least: pairing (code single-use, expiry, wrong code, rate limit, API key
refused, viewer refused, `runner_exists`); token auth (unknown, revoked, removed member, suspended tenant); online
window; claim isolation (another person's runner and another tenant's runner get `null`); one job at a time; atomic
claim under two concurrent claims; claim deadline → `runner_offline` versus `runner_busy`; heartbeat loss →
`runner_lost`; progress events and cancel flag; complete/fail finishing rules and `job_not_running`;
`invalid_result`; `run_job` refusing a local job; the long-poll returning a job submitted while it waits; the
token and code never appearing in captured logs.

**Slice B: what it builds.** "Marking an action local, and the render action" and "Calling a local action" in
[local-runner.md](local-runner.md): `implementation: "render"` in `create_action`, `run_on` in `action_public`,
`site_summary` and `contract`, the local branch of `read_lookup` (signature gains
`caller_email: str | None = None`, passed by `routes_v2.read` from the session user), the status mapping of the
failure table, and render actions in recipe export/import. It submits with exactly this job input:
`{"site_id", "action", "version", "data": {"url"}, "run_as", "local": {"type": "render", "options": {"timeout_s":
75, "block_resources": true}}}`. `tests/test_local_calls.py` plays the runner through A's HTTP endpoints from a
thread (pair → claim → complete or fail) and covers: create/lock/contract of a render action; a successful read;
202 on timeout then the result on `GET /v1/jobs/{id}`; `run_as` rules (ignored on a cloud action, default for a
session, required for an API key); URL off-site → 422 with no job; `runner_not_found`; `runner_offline` with no job
row; `runner_busy`; a runner failure → 422 `action_failed` with `reason` and `job_id`; a second tenant cannot see
the job; an existing cloud lookup and list read are unchanged; the job result's `ai.calls` is absent or 0.

**Slice C: what it builds.** "The agent" and "SSRF" in [local-runner.md](local-runner.md), with the module
interface given there. `core/render.py` gains `render_in_context(ctx, url, allowed, block_resources=True,
clicks=None) -> RenderResult`, and `Renderer._render_one` becomes a thin wrapper that creates its context and calls
it (the existing JS-site tests must pass unchanged). `cli.py` adds the `agent` sub-commands, routed before
`migrate()`, and the server-side `create-runner-pairing`. `README.md` gains the agent commands and a "Local
runner" row. `tests/runner_fake.py` is an in-memory protocol server behind `httpx.MockTransport`.
`tests/test_agent.py` (offline) covers: `store` permissions (`0700`/`0600`, refusal when group-readable); `pair`
writing the config and refusing plain http to a non-local host; `status` exit codes; the loop (claim → render →
complete; `RenderError` → fail with its code; `JobGone`; 401 → stop; network error → retry; cancel → `cancelled`;
unknown job type → `unsupported_job`; heartbeats sent during a slow render); `wire` (round trip equals the
`RenderResult`, `json_responses` rebuilt, `raw_secret_values` and `set-cookie` absent, the three size caps); the
guard (`url_blocked` for `http://127.0.0.1:…` without `--allow-host`, allowed with it); the `agent` commands never
importing `scraper0.db`, `scraper0.bootstrap`, `scraper0.core.llm` or `scraper0.services.ai` (no database, and no
AI client imported or called on the runner: [agent.md](agent.md); `core.llm_extract`, a prompt builder without a
client, is still loaded through `core/__init__.py`, see the deferred follow-ups). `tests/test_agent_browser.py` (`browser` marker, real headless
Chromium, the demo page on a free port) asserts the rendered HTML contains `scraper0 local runner demo`, one
captured `GET /data.json` with the body `{"hello": "runner"}`, a cookie set in one render being present in the
next (the profile persists), and no `cookie` header in any captured call.

**Slice D: what it builds.** "`/app/runners`" in [local-runner.md](local-runner.md): the nav entry, the page with
its three real parts and three labelled stubs, and in `lib/api.ts` the `Runner` types, `runnersApi`
(`list`, `create`, `revoke`), `run_on` on `Action`/`ActionSummary`/`ActionContract`, `"render" | "plan"` added to
`ActionImplementation`, `implementation?` on `ActionCreate` (with `kind` and `entity` optional), `run_as?` on
`LookupRequest`, `error_code` on `Job`, and friendly messages for the `runner_*` codes. It reuses the components
of `app/app/api-keys/page.tsx` (modal, copy field, confirm, table) and adds no dependency.

**Slice E: what it builds.**
- `tests/test_local_runner_e2e.py`: the FastAPI app under `TestClient`, and the real agent (`AgentClient(http=<the
  TestClient>)`, `run_once`) in the same process. Offline part (default run): sign in through the fake Zer0, onboard
  a site, create and lock `render_page`, `POST /v1/runners`, pair with the code, run the agent loop in a thread with
  a fake browser returning a `RenderResult` that includes a `Cookie` and an `Authorization` request header and a
  `Set-Cookie` response header; assert the `/v2` read's `output` has the HTML, the captured call and none of those
  three headers, that `/v1/runners` shows the runner `online`, that the job is `succeeded` with `runner_id` set, and
  that stopping the agent and letting the online window pass (a 1 s window through settings) gives 503
  `runner_offline`. `browser`-marked part: the same journey with `LocalBrowser` (headless Chromium) against the
  demo page.
- `tests/smoke_local_runner.py`: a plain script (`uv run python tests/smoke_local_runner.py`) that proves the
  documented commands on a live server: a temporary SQLite database; `scraper0 migrate`, `create-tenant`,
  `create-api-key`, `create-runner-pairing`; the site, the render action and its lock set up through the service
  functions; `scraper0 serve` on a free port and `scraper0 agent demo-page` as child processes; `scraper0 agent
  pair` and `scraper0 agent run --once --headless --browser chromium --long-poll --allow-host 127.0.0.1:<demo
  port>` with a temporary `--home` (`--long-poll` because the smoke's 2 s online window is below what a
  short-polling agent supports: [local-runner.md](local-runner.md) A34); then, over HTTP with the API key, the
  `/v2` read with `run_as`. It asserts the output HTML
  contains `scraper0 local runner demo` and the captured `/data.json` body, that the server log has a
  `runner_job_done` line for the job, then that a second read (agent exited, `SCRAPER0_RUNNER_ONLINE_WINDOW_S=2`)
  answers 503 `runner_offline`. It prints `SMOKE OK` and exits 0, or exits 1 naming the failed step, and always
  stops its child processes.

**Gate (all must pass, run from the repo root).**

```bash
# 1. migration on a fresh database, and no drift between models and migrations
GATE_DIR="$(mktemp -d)"            # a scratch directory; any empty writable path works
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="sqlite:///$GATE_DIR/gate.db" uv run alembic upgrade head
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="sqlite:///$GATE_DIR/gate.db" uv run alembic check

# 2. lint and the offline suite: no new failures (the three known ones are deselected, so this must exit 0)
uv run ruff check src tests
uv run pytest -q \
  --deselect tests/test_api.py::test_api_keys_and_isolation \
  --deselect tests/test_api.py::test_refresh_items_and_change_feed \
  --deselect tests/test_api.py::test_ai_unavailable_is_reported_not_silent

# 3. real Chromium: the agent's browser tests and the end-to-end journey
uv run playwright install chromium
uv run pytest -q -m browser tests/test_agent_browser.py tests/test_local_runner_e2e.py
uv run pytest -q -m browser      # the older browser tests too (the pre-existing browser-marked files are
                                 # tests/test_action_plans.py and tests/test_js_sites.py): slice C refactors
                                 # core/render.py. A test that fails here must be shown to fail the same way
                                 # on main, or it blocks.

# 4. live server, documented commands, content asserted
uv run python tests/smoke_local_runner.py          # must print SMOKE OK

# 5. frontend
cd frontend && npm ci && npm run lint && npx tsc --noEmit && npm run build
```

Production runs Postgres, so the suite and the migration must also pass there. This step is **required whenever a
local Postgres can be started**, by either method below; if neither is possible, the gate report must say so
explicitly instead of passing silently. Both methods end with a server on `127.0.0.1:55432`, user `scraper0`,
password `pw`, and two empty databases, `scraper0` and `scraper0_mig`.

Start it, method A (Docker):

```bash
docker run -d --rm --name scraper0-pg -e POSTGRES_USER=scraper0 -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=scraper0 \
  -p 55432:5432 postgres:16
docker exec scraper0-pg sh -c 'until pg_isready -U scraper0; do sleep 1; done'
docker exec scraper0-pg createdb -U scraper0 scraper0_mig
```

Start it, method B (no Docker: a throwaway instance from a local PostgreSQL install, e.g. Homebrew's; `initdb`,
`pg_ctl` and `createdb` must be on `PATH`, for Homebrew under `$(brew --prefix postgresql@16)/bin`):

```bash
PG_DIR="$(mktemp -d)"
printf 'pw\n' > "$PG_DIR/pw"
initdb -D "$PG_DIR/data" -U scraper0 --auth=scram-sha-256 --pwfile="$PG_DIR/pw" >/dev/null
pg_ctl -D "$PG_DIR/data" -o "-p 55432 -c listen_addresses=127.0.0.1" -l "$PG_DIR/log" -w start
PGPASSWORD=pw createdb -h 127.0.0.1 -p 55432 -U scraper0 scraper0
PGPASSWORD=pw createdb -h 127.0.0.1 -p 55432 -U scraper0 scraper0_mig
```

Then, with either:

```bash
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0_mig \
  uv run alembic upgrade head
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0_mig \
  uv run alembic check
SCRAPER0_TEST_POSTGRES_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0 uv run pytest -q \
  --deselect tests/test_api.py::test_api_keys_and_isolation \
  --deselect tests/test_api.py::test_refresh_items_and_change_feed \
  --deselect tests/test_api.py::test_ai_unavailable_is_reported_not_silent
```

Stop it: `docker stop scraper0-pg` (A), or `pg_ctl -D "$PG_DIR/data" -m fast stop && rm -rf "$PG_DIR"` (B).

No infrastructure changes in Phase 1: no new cloud resource, no change under `deploy/` or `.github/workflows/`.
The migration runs at start-up as every migration does (`auto_migrate`).

**How the user tests it.** Needs a working dashboard sign-in (Zer0 settings in `.env`) and Google Chrome. The
agent commands are the ones in `README.md` "Local runner", run from the repository root after `uv sync`; the agent
itself needs no `.env` and no database. Without Google Chrome, run `uv run playwright install chromium` once (the
fallback browser).

1. Terminal 1: `uv run scraper0 serve`. Terminal 2: `cd frontend && npm run dev`. Open `http://localhost:3000`,
   sign in, open **Local runners** in the sidebar.
2. Click **Add local runner**. The modal shows a code such as `K7M2Q-9XPTD` and two commands in the
   `uv run scraper0 agent …` form, to be run from the root of a checkout.
3. Terminal 3, in the repository root: `uv run scraper0 agent pair K7M2Q-9XPTD --server http://localhost:3000`
   (`--server` is needed for a local server; without it the agent pairs with `$SCRAPER0_AGENT_SERVER`, else
   `https://scraper0.smalltech.in`). It prints the workspace and your email, and
   `start it with: uv run scraper0 agent run`. The modal changes to "Paired".
4. `uv run scraper0 agent run`. A Chrome window opens on an empty profile. Within 10 s the list shows your runner
   **online**. That window is the runner's: a tab you open in it while a job runs is closed when the job ends.
5. In **Test your runner**, as a workspace admin, click **Set up a test action** with `https://example.com`, then
   **Render on my runner**. The Chrome window opens example.com in a tab and closes it; the card shows the final
   URL, the title "Example Domain", the HTML size and "0 captured calls". The job appears under **Jobs** as
   `site_lookup`, succeeded. (The card asks for 25 s and then follows the job, because the dashboard proxy cuts
   requests at 30 s; a slow page still shows its result.)
6. The same call from a program:
   ```bash
   curl -sS -X POST "http://127.0.0.1:5001/v2/sites/example-com/actions/render_page/read" \
     -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
     -d '{"input": {"url": "https://example.com/"}, "run_as": "<your sign-in email>"}'
   ```
   Expected: 200 with `data.output.html` containing `Example Domain`.
7. A local test page with a captured call: Terminal 4 `uv run scraper0 agent demo-page`; stop the agent and start it
   as `uv run scraper0 agent run --allow-host 127.0.0.1:8765` (it prints a warning about the exemption); below the
   test form, under **Set up a test action for another site**, set one up for `http://127.0.0.1:8765`; pick it
   and render it. Expected: the HTML contains `scraper0 local runner demo` and
   one captured call, `GET /data.json` 200, with body `{"hello": "runner"}`. Without `--allow-host` the same render
   fails with `url_blocked`: that is the SSRF guard working.
8. Stop the agent (Ctrl-C). After at most 45 s the runner shows **offline**; **Render on my runner** now fails at
   once with `runner_offline` and the hint to start the agent, and no new job appears. (A render tried before the
   runner shows offline waits 20 s and fails as `runner_busy`: a known wording limit,
   [local-runner.md](local-runner.md) A33.)
9. Click **Revoke**. `uv run scraper0 agent status` now exits 2 with "this runner was revoked" and the hint to run
   `uv run scraper0 agent unpair` and pair again.

Do not test against LinkedIn or X in this phase. Labelled stubs, not bugs: the **Site sign-ins** column, the
**Queue while offline** switch and the **Failures and repair** card (each says "Coming soon").

---

### Phase 2: LinkedIn reads and sign-in state

**Goal.** sales0 reads a LinkedIn profile, a company page and a search result list through `/v2`, as a named
person, from that person's signed-in Chrome profile; a logged-out profile is visible and reported, never guessed.

**Entry gate (decide before any slice touches LinkedIn).**
- **What captured calls may leave the machine.** In Phase 1 the runner filters headers only: request bodies, URLs,
  response bodies and the page HTML are returned as the page produced them
  ([local-runner.md](local-runner.md) A30). A signed-in LinkedIn page carries CSRF and session tokens and other
  people's private data in exactly those places, which conflicts with the rule that cookies and credentials never
  leave the machine. Decide and specify the redaction or allow-list first: for example, a plan action returns only
  its `extract` output and no captured calls, and a render action is refused on a site that has a sign-in.
- **Revoke a member's runners when they are removed from a tenant** (A31; touches `api/routes_tenant.py`).
- **Whether the WebSocket guard can stay as it is.** The runner guards WebSockets with Playwright's
  `route_web_socket`, which replaces `window.WebSocket` with Playwright's mock in job tabs and popups
  ([local-runner.md](local-runner.md) "SSRF", A25). A site can detect that. Evaluate it against LinkedIn before
  any plan runs there: keep it, or guard the handshake another way (for example at the CDP level).
- Optional accuracy fix: tell `runner_busy` from "stopped a moment ago" with `runners.is_busy()` (A33).

**Capabilities (5).**
1. **Local action plans.** A lookup action plan (`core/action_plans.py`, unchanged schema where possible) with
   `run_on: local` is sent to the runner as `type: "plan"` and run there by the same generic plan runner against
   the persistent profile, with zero AI. A plan with a `captcha` step cannot be local (422 at lock).
2. **Per-site setting.** `sites.run_on` (the default for a site's actions) and `PATCH /v2/sites/{site_id}` /
   `PATCH /v2/sites/{site_id}/actions/{name}` `{"run_on"}` (tenant admin), plus a `local` badge on the Sites pages.
3. **Needs-login detection.** A `session` step whose `logged_in` check fails on the runner reports
   `runner_needs_login` (503) instead of logging in; `runners.sessions[site_id] = {"state", "checked_at"}`;
   `/app/runners` turns the "Site sign-ins" stub into real badges; `scraper0 agent login <site_id>` opens the
   site's sign-in page in the profile window and waits until the check passes.
4. **Shipped LinkedIn read plans**, seeded as drafts like SmartOne BLR's (`site_plans/linkedin-com/`):
   `read_profile`, `read_company`, `search_people`, each with an input schema, an output schema and `expect` steps.
5. **Pacing per account.** A per-site minimum interval between jobs on one runner and a daily cap, enforced on the
   server at submit (`runner_rate_limited`, 429) so that a caller cannot burn a person's account.

**Slices (outline).** plan-transport (server: payload, result, lock rules) · agent plan runner (agent: run
`action_plans` in the persistent context, needs-login, `agent login`) · site setting + pacing (server + migration
`0006`) · LinkedIn plans + fixtures (data + a fake LinkedIn-like site in `tests/`) · UI (sign-in badges, `local`
badge, pacing display).

**Gate.** The Phase 1 gate, plus `uv run pytest -q -m browser tests/test_local_plans_browser.py` (the three plans
against the fake site in real Chromium), plus a human-run check against the real site with the tester's own
account: one profile, one company, one search, and one deliberate logged-out run.

**How the user tests it.** Lock the three LinkedIn drafts; run `scraper0 agent login linkedin-com` and sign in;
call each read from the dashboard and by curl; sign out in the profile window and see `runner_needs_login` and the
badge.

> **Assumed:** Pacing defaults for LinkedIn are 20 s between jobs and 80 reads per person per day; both are per-site settings an admin can lower.

> **Assumed:** LinkedIn read plans are written by hand from the live pages (like the SmartOne plans), not learned.

---

### Phase 3: Posting to LinkedIn and X, with evidence

**Goal.** content0 posts to LinkedIn and X as a named person through `…/write`, only from an admin-locked write
version, with the existing idempotency and outcome rules, and every failure explains itself.

**Capabilities (4).**
1. **Local writes.** `site_write` jobs on the runner; `write_records` unchanged. The commit rule crosses the wire:
   the runner reports `submit_started`, waits for the server's 200, then clicks. Silence, a crash or a timeout after
   that is 409 `outcome_unknown`; before it, 422 `action_failed`. Never retried, never queued.
2. **Shipped write plans** as drafts: `linkedin-com` `create_post`, `x-com` `create_post` (text, optional link,
   optional image by URL downloaded on the runner through the SSRF guard), each with a `verify` lookup that finds
   the new post.
3. **Error evidence.** A failed step reports its id, the reason, the page text the plan runner already quotes, a
   screenshot and a DOM excerpt (secrets scrubbed, capped), stored with the job and shown on the job page.
4. **Write-lock safeguards.** Locking a local write version shows what it will post as whom, and a dry run that
   stops before the commit step can be run on the admin's own runner from the dashboard.

**Slices (outline).** write transport (server) · agent commit handshake + evidence capture (agent) · evidence
storage and job page (server + UI) · post plans + fake social site fixtures (data + tests) · lock/dry-run UI.

**Gate.** The Phase 2 gate, plus browser tests of both plans against the fake site covering success, failure before
commit, failure after commit, and a replayed idempotency key; plus a human-run real post to a test account on each
network, deleted afterwards.

**How the user tests it.** Lock `create_post`; post once from the dashboard's dry run, then for real by curl with an
`Idempotency-Key`; repeat the same key and see `replayed: true`; break a selector in a draft and see the failure's
step and screenshot.

---

### Phase 4: Learn from failures, repair, and judicious queuing

**Goal.** A local action that breaks is diagnosed and repaired through the existing draft → lock flow, and scheduled
work survives a closed laptop.

**Capabilities (4).**
1. **Failure memory.** Failures of local actions are grouped by action, version and step in `/app/runners`
   ("Failures and repair" becomes real); repeated failures mark the action `broken` under the existing rule.
2. **AI repair of a plan.** `POST …/repair` on a local plan action builds a new **draft** version from the failure
   evidence, on the server, through router0 ([agent.md](agent.md)). This is the only AI in the capability.
3. **Dry-run verification on the runner.** The draft is run on a consenting person's runner up to, never past, the
   commit step; the result is the draft's preview. An admin reviews and locks it.
4. **Queuing for scheduled refreshes** exactly as [local-runner.md](local-runner.md) "Queuing" states; the "Queue
   while offline" stub becomes real for schedules.

**Slices (outline).** failure grouping (server + UI) · repair graph (server, AI) · dry-run job type (server + agent)
· queue policy (server: sources, tick, deadlines).

**Gate.** The Phase 3 gate, plus `uv run pytest -q -m llm tests/test_local_repair.py` against router0 with the key
from `.env` (a plan with a deliberately broken target is repaired into a draft whose dry run passes on the fake
site), plus queue tests (a queued refresh is claimed when the runner returns, and fails at its deadline).

**How the user tests it.** Break a locked plan's selector, run it, open the failure, click **Repair**, review the
proposed draft and its dry-run preview, lock it, and run again. Schedule a local refresh, stop the agent, start it
an hour later and see the refresh run.

**Deferred beyond these phases (would need infrastructure or a separate decision):** a bucket for screenshots;
push transport (websocket or Pub/Sub) if polling latency ever matters; a packaged desktop app; Windows support.

**Deferred follow-ups found by the Phase 1 audits:**
- **Redirect guard on the cloud renderer.** `core/render.py` `Renderer` (the pre-existing cloud path) guards
  requests through Playwright's route handler, which does not see redirected requests in Chromium, so a rendered
  page can redirect a sub-request or the navigation to a non-public address. The local runner closes this with CDP
  `Fetch` interception ([local-runner.md](local-runner.md) "SSRF"); the cloud path needs the same, as its own
  change with its own tests.
- **Revoke a member's runners on removal** (Phase 2 entry gate above; until then the token is refused but the row
  stays, A31).
- **DNS rebinding on the runner** (the guard resolves once per host per job, Chrome resolves again): needs the
  browser pinned to the resolved address.
- **A shared pair rate limit** (today in memory per instance and keyed on a client-supplied header, A32).
- **Make `scraper0/core/__init__.py` lazy.** Importing any `scraper0.core.*` module runs that `__init__`, which
  eagerly imports the crawler, so the agent loads `crawler`, `llm_extract` (a prompt builder: no AI client, no
  key), `bs4` and `curl_cffi` although it uses none of them. No AI client is imported or called on the runner
  today; a lazy `__init__` would make the agent's import set match what it runs.
- **A redirect hop of a popup's first navigation** can pass before the CDP guard is attached to the popup
  ([local-runner.md](local-runner.md) "SSRF", accepted limits).
