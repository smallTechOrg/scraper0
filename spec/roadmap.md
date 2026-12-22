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
      `runner_needs_login` and shows in `/app/runners`; a second read within 20 s answers 429
      `runner_rate_limited` with no job; no token value planted in the test site appears in anything the runner
      sends or logs (tested), and a real LinkedIn job's stored result has no `ajax:`, `li_at`, `JSESSIONID` or
      `csrf` text.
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
Date-dependent fixtures are suspected; the cause was not investigated and they are not fixed by this work. Since
2026-12-23 three more fail for the same date-dependent-fixture reason, identically on `main`, not caused by this
work (`test_sse_stream_and_cancel`, `test_sources_and_tick`, `test_sse_accepts_tenant_query_param`): six in all
(A37 in [local-runner.md](local-runner.md)).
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

# 2. lint and the offline suite: no new failures (the six known ones, A37, are deselected, so this must exit 0;
#    all six fail the same way on main and are not caused by this work)
uv run ruff check src tests
uv run pytest -q \
  --deselect tests/test_api.py::test_api_keys_and_isolation \
  --deselect tests/test_api.py::test_refresh_items_and_change_feed \
  --deselect tests/test_api.py::test_ai_unavailable_is_reported_not_silent \
  --deselect tests/test_api.py::test_sse_stream_and_cancel \
  --deselect tests/test_api.py::test_sources_and_tick \
  --deselect tests/test_api.py::test_sse_accepts_tenant_query_param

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
  --deselect tests/test_api.py::test_ai_unavailable_is_reported_not_silent \
  --deselect tests/test_api.py::test_sse_stream_and_cancel \
  --deselect tests/test_api.py::test_sources_and_tick \
  --deselect tests/test_api.py::test_sse_accepts_tenant_query_param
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

**Entry gate: decided.** Every item the Phase 1 gate left open is now settled in
[local-runner.md](local-runner.md) "Phase 2":
- **What leaves the machine:** strip on the machine (the user's decision, A30). The runner redacts tokens and
  private session data from everything it sends and logs; a plan returns only its extract output and declared
  calls; a render action is refused on a site with a sign-in (P2.1, A38 to A40). LinkedIn plans cannot run without
  it: the only agent that can run a plan job is slice D's, whose client redacts every job call it sends (an older
  agent fails plan jobs as `unsupported_job`, A53); the plans are seeded as drafts that nobody can call until they
  are locked; and the gate's redaction tests (R, D, L, E) must pass before the human gate.
- **Revoke a member's runners on removal:** built (slice A, A49).
- **WebSocket guard:** kept, with the risk recorded and watched at the human gate (P2.12, A47).
- **`runner_busy` accuracy:** fixed (slice A, A50).
- **Bug from the Phase 1 gate:** "Set up a test action" accepted `https://example.comhttps://example.com`; the
  onboarding path is made strict (P2.9, A48, slice B).

**Capabilities (5), plus redaction and two fixes.**
1. **Local action plans.** A lookup action plan (`core/action_plans.py`, unchanged schema where possible) with
   `run_on: local` is sent to the runner as `type: "plan"` and run there by the same generic plan runner against
   the persistent profile, with zero AI. A plan with an AI or `captcha` step, `auth` fields or an `upload` step
   cannot be local (422 at lock and at `PATCH`).
2. **Per-site setting.** `sites.run_on` (the default for a site's new actions) and `PATCH /v2/sites/{site_id}` /
   `PATCH /v2/sites/{site_id}/actions/{name}` `{"run_on"}` (tenant admin), plus a `local` badge on the Sites pages.
3. **Needs-login detection.** A `session` step whose `logged_in` check fails on the runner reports
   `runner_needs_login` (503) instead of logging in; `runners.sessions[site_id] = {"state", "checked_at"}`;
   `/app/runners` turns the "Site sign-ins" stub into real badges; `scraper0 agent login <site_id>` opens the
   site's sign-in page in the profile window and waits until the check passes.
4. **Shipped LinkedIn read plans**, seeded as drafts like SmartOne BLR's (`site_plans/linkedin-com/`):
   `read_profile`, `read_company`, `search_people`, each with an input schema, an output schema and `expect` steps.
5. **Pacing per account.** A per-site minimum interval between jobs of one person and a daily cap (LinkedIn: 20 s
   and 80 a day, which admins can only tighten), enforced on the server at submit (`runner_rate_limited`, 429, no
   job) so that a caller cannot burn a person's account.

Also in this phase: **redaction** on the machine (P2.1), **base URL strictness** (P2.9), **revoke on member
removal** and **accurate `runner_busy`** (P2.7), and a **lazy `scraper0.core`** so the agent's import set is what it
runs (P2.8). The contract for all of it is [local-runner.md](local-runner.md) "Phase 2" (P2.1 to P2.13; A38 to A54).

**Slices.** R, C, A, B, D, L and U start together: each builds against the interfaces written in
[local-runner.md](local-runner.md) (and below for A), so none waits for another to land before writing code. What
does wait is running some tests: B's tests need A, C and R landed; D's need R and C; L's browser tests need C and D
(and A and B for the journey through the app). E starts when all of R, C, A, B, D and L have landed.

| Slice | Owns (only these files) | Depends on |
|---|---|---|
| **R. redaction + core hygiene** | `src/scraper0/core/redact.py` (new), `src/scraper0/core/urls.py` (new), `src/scraper0/core/__init__.py`, `src/scraper0/core/fetch.py`, `src/scraper0/core/render.py`, `tests/test_redact.py` (new), `tests/test_core_imports.py` (new) | none |
| **C. plan runtime** | `src/scraper0/core/action_plans.py`, `tests/test_action_plans_local.py` (new) | none |
| **A. runner server** | `src/scraper0/db/models.py`, `migrations/versions/0006_local_plans.py` (new), `src/scraper0/services/pacing.py` (new), `src/scraper0/services/runners.py`, `src/scraper0/api/routes_runner.py`, `src/scraper0/api/routes_tenant.py`, `migrations/env.py` (SQLite `PRAGMA foreign_keys=OFF`, P2.6), `tests/test_runner_plans.py` (new), `tests/test_pacing.py` (new), `tests/test_migrations_data.py` (new, added by the audit) | contracts of C (`sign_in_descriptor`) and R (`redact.GENERIC`); reads B's `sites.PLAN_ACTIONS` (5-tuples, below) |
| **B. v2 sites, settings and calls** | `src/scraper0/services/sites.py`, `src/scraper0/services/site_calls.py`, `src/scraper0/services/site_runs.py`, `src/scraper0/services/recipe_export.py`, `src/scraper0/api/routes_v2.py`, `tests/test_local_plans.py` (new), `tests/test_base_url.py` (new) | A (columns, `pacing`, `runners` functions below), C (`local_problem`, `cloud_problem`, `has_session`, `static_goto_urls`, `check_inputs` with `normalize`), R (`core.urls`) |
| **D. agent** | `src/scraper0/agent/browser.py`, `src/scraper0/agent/loop.py`, `src/scraper0/agent/client.py`, `src/scraper0/agent/wire.py`, `src/scraper0/agent/cli.py`, `src/scraper0/agent/plans.py` (new), `README.md`, `tests/runner_fake.py`, `tests/test_agent.py`, `tests/test_agent_plans.py` (new), `tests/test_agent_redaction.py` (new) | R (`core.redact`, `core.urls`), C (`ActionRunner.run_in_context`, `LocalStop`, `check_condition`, `local_problem`) |
| **L. LinkedIn plans + fixture** | `src/scraper0/site_plans/linkedin-com/read_profile.json` (new), `src/scraper0/site_plans/linkedin-com/read_company.json` (new), `src/scraper0/site_plans/linkedin-com/search_people.json` (new), `tests/fake_linkedin.py` (new), `tests/test_linkedin_plans.py` (new), `tests/test_local_plans_browser.py` (new, `browser` marker) | C (plan language); D (`LocalBrowser.run_plan`, `sign_in`) and A, B for its browser tests |
| **U. dashboard** | `frontend/lib/api.ts`, `frontend/app/app/runners/page.tsx`, `frontend/app/app/sites/page.tsx`, `frontend/app/app/sites/[site_id]/page.tsx`, `frontend/app/app/sites/[site_id]/action-panel.tsx`, `frontend/components/sites.tsx` | the `/v2` and `/v1/runners` shapes in [local-runner.md](local-runner.md) only |
| **E. end-to-end + smoke** | `tests/test_local_plans_e2e.py` (new), `tests/smoke_local_plans.py` (new) | R, C, A, B, D, L |

No file appears in two slices. `spec/` and `NOTES.md` belong to the spec-writer. No slice adds a dependency:
`pyproject.toml`, `uv.lock`, `frontend/package.json`, `tests/conftest.py`, `src/scraper0/cli.py`,
`src/scraper0/config.py` and `src/scraper0/site_plans/__init__.py` are not touched (Playwright, httpx, bs4 and
structlog are already there; the `agent` sub-command is already routed to `agent/cli.py`). The Phase 1 test files
not listed here (`tests/test_runners.py`, `tests/test_local_calls.py`, `tests/test_local_runner_e2e.py`,
`tests/smoke_local_runner.py`, `tests/test_action_plans.py`) are not edited and must keep passing.

**Slice R: what it builds.** P2.1's `core/redact.py`, exactly the interface and rules there. `core/urls.py`:
`is_public_url` moved from `core/fetch.py` unchanged, and `MAX_URL_CHARS`, `DEFAULT_PORTS`, `encodable`,
`bare_host`, `strict_url`, `same_site_url` copied unchanged from `services/sites.py` (B deletes its copies and
imports these). `core/fetch.py` imports `is_public_url` from `core.urls` (the name stays importable from
`core.fetch`); `core/render.py` imports it from `core.urls` and nothing else changes there. `core/__init__.py`
becomes lazy (PEP 562 `__getattr__` over the same `__all__`). Tests: `tests/test_redact.py`: `is_secret_name`
(true for `csrfToken`, `JSESSIONID`, `li_at`, `x-csrf-token`, `loginCsrfParam`, `access_token`, `apiKey`,
`__Secure-next-auth.session-token`, `sessionid`; false for `author`, `authorName`, `headline`, `keywords`, `origin`,
`trk`, `page`); each of rules 2 to 8 with LinkedIn-shaped samples (a cookie string with `li_at` and
`JSESSIONID="ajax:…"`, a `<code>` blob with `&quot;csrfToken&quot;:&quot;ajax:…&quot;`, a hidden
`loginCsrfParam` input, `<meta name="csrf-token">`, an inline `csrfToken = "…"` script, a URL with `csrfToken`
and `access_token` in query and fragment plus `keywords` kept, a JSON body with nested secret keys, a form body,
`Bearer`, a JWT, userinfo); exact values (also URL-encoded; shorter than 8 ignored); idempotence; a realistic
profile output and a 1 MB HTML page without secrets come out byte-identical; a failing input becomes `[redacted]`.
`tests/test_core_imports.py`: in a fresh subprocess, importing `scraper0.core.urls`, `scraper0.core.redact`,
`scraper0.core.render` and `scraper0.core.action_plans` loads none of `scraper0.core.crawler`,
`scraper0.core.llm_extract`, `curl_cffi`, `bs4`; `from scraper0.core import Crawler, Store, BUILTIN_SPECS` still
works; `scraper0.core.fetch.is_public_url is scraper0.core.urls.is_public_url`.

**Slice C: what it builds.** P2.2's plan language additions, `LocalStop`, `local_problem`, `cloud_problem`,
`has_session`, `sign_in_descriptor`, `static_goto_urls`, `check_condition`, `ActionRunner(site=, login=, on_goto=,
after_goto=)`, `run_in_context` (with `capture`, `final_url`, `calls`) and `run_action_plan(…, site=None)`. Tests:
`tests/test_action_plans_local.py`, offline part: each addition validates and each malformed form is a
`PlanError`; both SmartOne BLR plans still validate unchanged; `local_problem` and `cloud_problem` for every case of
P2.2; `normalize` (idempotent; a pattern without a `value` group, or with `pattern` beside it, refused); `encode`;
`static_goto_urls`; `sign_in_descriptor`. `browser`-marked part (real headless Chromium,
`launch_persistent_context` on a temporary profile, small pages served by `http.server` on 127.0.0.1, an allow-all
predicate): `run_in_context` opens one tab and closes it and leaves the context open; `login="report"` raises
`LocalStop("runner_needs_login")` from the session step without running its `login` steps; an `on_goto` that raises
`LocalStop` reaches the caller unchanged; `each` with `css` alternatives and `url: true`; `capture` keeps only the
matching same-site calls; `check_condition` on a page. `tests/test_action_plans.py` passes unchanged.

**Slice A: what it builds.** P2.4 (the `sessions` writes and the two runner endpoints), P2.5 (`services/pacing.py`),
P2.6 (models and migration), P2.7 (revoke on removal, accurate `runner_busy`), the plan `RunnerJob` (`_runner_job`
loads the version's plan), `_result_problem` for `type: plan`, the stored result shape, and the server redaction pass
on `fail` and on plan `complete`. Interface for B:

```python
# src/scraper0/services/runners.py (additions)
LOCAL_PLAN_TIMEOUT_S = 90
def revoke_member_runners(s, tenant_id: str, user_id: str) -> int
def sign_in_for_site(site_id: str) -> dict          # SignIn; SiteError 404 site_not_onboarded | sign_in_unknown
def set_session(s, r: Runner, site_id: str, state: str) -> dict      # → the runner's sessions
# src/scraper0/services/pacing.py: Limits, BUILTIN, DEFAULT, MAX_INTERVAL_S, builtin, effective, check_setting,
# reserve, exactly as in local-runner.md P2.5
# src/scraper0/db/models.py: Site.run_on, Site.pace_min_interval_s, Site.pace_daily_cap; RunnerPacing
# B's contract that A reads: sites.PLAN_ACTIONS entries are (base_url, action, entity, file, run_on)
```

Tests: `tests/test_runner_plans.py`: a claimed plan job is a `RunnerJob` with `type: plan`, the version's plan,
`site.base_url` and `deadline_s` 135, and `plan: null` when the version is gone; a valid `PlanWire` is stored as
`{"data", "plan_run", "runner"}` and sets `sessions[site] = ok`; `invalid_result` for an `html` key, `ai_calls: 1`,
21 calls, `session: "maybe"`, `output` not an object; `fail` with `runner_needs_login` sets `logged_out`; a token
in a failure's message and evidence is stored redacted; `GET …/sign-in` from a locked local plan, from the shipped
plan when none is locked, 404 `site_not_onboarded` and `sign_in_unknown`, a descriptor with an off-site URL skipped;
(the tests write their own small plans and monkeypatch `sites.PLAN_ACTIONS` and `site_plans.load` for the shipped
case, so they do not wait for slices B and L); `POST …/sessions` (ok, 422 for a bad state, 404s, another runner's
sessions untouched); removing a member revokes
their runner (claim 401 `runner_revoked`, a running job `runner_lost`, the list no longer shows it, re-adding does
not restore it); an unclaimed job past its deadline is `runner_offline` for an online runner with nothing running
and `runner_busy` for one with a running job. `tests/test_pacing.py`: interval, daily cap, the Asia/Kolkata day
rollover, `retry_after_s` and `limit` values, one person counted across two tenants, `check_setting` (looser or
out-of-range values, booleans and unknown keys refused; `null` resets); concurrency: two threads behind a barrier
with a 20 s interval → exactly one reserved; ten threads with interval 0 and cap 3 → exactly three (the suite's
Postgres pass runs the same tests on Postgres). `tests/test_migrations_data.py` (added by the audit): on a scratch
SQLite file, rows in the children of `sites` survive `upgrade head`, `downgrade 0005` and `upgrade head` again (a
batch rebuild of `sites` must not cascade-delete them).

**Slice B: what it builds.** P2.2 "Calling a local plan" (`site_calls._read_local` for plans, the check order, the
`calls` field, `Retry-After`), P2.3 (both `PATCH` endpoints, the create, lock and import rules, `Site.run_on`,
`has_sign_in`, `pacing`, the contract's `run_as`), the `signed_in_site` refusals (A39), P2.7 seeding (5-tuple
`PLAN_ACTIONS` with the three LinkedIn plans, `local`), P2.9 (`parse_base_url`), `services/sites.py` taking the URL
helpers from `core.urls` (its old names stay importable), and `site_runs.run_action` passing
`site={"base_url"}`. Tests: `tests/test_local_plans.py` (plays the runner over HTTP from a thread, as
`tests/test_local_calls.py` does): the seeded LinkedIn drafts are `local` on a `local` site; the `PATCH` table of
P2.3 row by row, including 403 for a viewer and an API key and 422 for an unknown key; lock refusals (a captcha plan
on a local action, a sign-in-only plan on a cloud one); create defaults from the site; a local plan read: the
queued input is normalised (a full profile URL becomes the handle), 200 with the output, `calls` when kept, `auth`
refused, a static goto off the site 422 with no job, `plan_not_local` for a stale lock, `runner_needs_login` 503
with `job_id` and the badge in `GET /v1/runners`, `plan_failed` 422 with `reason`; a second read within 20 s →
429 with `retry_after_s`, `limit` and `Retry-After`; a render action on `linkedin-com` refused at create and at
call (`signed_in_site`, no job); contract curl with `run_as`; recipe export/import keeps `run_on`; an existing cloud
lookup and list read are unchanged. `tests/test_base_url.py`: every accepted and refused example of P2.9 through
`POST /v2/sites` (422 and no new row for each refused one); seeding twice is idempotent; a seed URL with `//` in its
path is still accepted by `create_action`.

**Slice D: what it builds.** P2.1's application points in the agent, P2.2 "On the runner", P2.4's `agent login`,
and P2.8. `README.md` gains `agent login`, the update note (A53) and a "What leaves your machine" paragraph.
`tests/runner_fake.py` gains plan jobs, the two new endpoints and a log of every raw request body. Tests:
`tests/test_agent_plans.py` (offline, a fake browser): a plan job completes with a `PlanWire`; `invalid_plan` with no
browser call for a captcha plan, a bad `base_url`, input that fails `check_inputs` and `plan: null`; a
`RenderError` with a step reports that step; `runner_needs_login` prints the hint; `agent login` exits 0 (already
signed in, and signed in later), 4 (timeout), 1 (off-site descriptor, 404), 2 (401), 3 (browser unavailable), and
reports `ok` only on success. `tests/test_agent_redaction.py`: with token values planted in a render's HTML,
request URL, request body, response body, a non-cookie response header and the final URL; in a plan's output and
final URL with the same value returned by `cookie_secrets`; in a `RenderError` message and evidence URL; and in the
job URL: none of them appears in any raw body `runner_fake` received or in captured stderr, and `[redacted]` does.
`tests/test_agent.py`: the import-set test now forbids `scraper0.services`, `scraper0.core.llm_extract`,
`scraper0.core.crawler`, `scraper0.core.captcha`, `curl_cffi` and `bs4` as well (P2.8); every Phase 1 test passes.

**Slice L: what it builds.** P2.10's three plans and the fixture site. `tests/fake_linkedin.py` is a stdlib
`http.server` on 127.0.0.1 (a free port; also runnable as `python tests/fake_linkedin.py [--port N] [--autologin]`,
printing its base URL), written from scratch, never downloaded:
- sign-in: `GET /login` (a `form.login__form` with `input#username`, `input#password` and a hidden
  `loginCsrfParam`); its submit sets `li_at=AQEDA<40 random characters>` and `JSESSIONID="ajax:<19 digits>"` and
  redirects to `/feed/`; with `autologin` the page submits itself after 300 ms. Signed out, every other page
  redirects to `/authwall?sessionRedirect=…`, which shows the sign-in form. `expire_sessions()` (also
  `POST /__control/expire`) forgets every session; `challenge = True` (also `POST /__control/challenge`) sends
  every signed-in page to `/checkpoint/challenge/`.
- every signed-in page has `<header id="global-nav">` with `img.global-nav__me-photo`, a `<meta name="csrf-token">`
  holding the JSESSIONID value, a hidden `<code>` blob `{&quot;JSESSIONID&quot;:…,&quot;csrfToken&quot;:…}`, and a
  script that fetches `/voyager/api/me?csrfToken=<value>` with a `csrf-token` header; the token values are exposed
  as attributes for the tests.
- `/in/williamhgates/`: Bill Gates; headline "Chair, Gates Foundation and Founder, Breakthrough Energy"; location
  "Seattle, Washington, United States"; "39,000,000 followers"; "500+ connections"; an About and an Experience
  section in the DOM of P2.10. Any other handle: a 404 page "This page doesn't exist" (still signed in).
  `/in/redirect-away/`: a 302 to another host.
- `/company/microsoft/about/`: Microsoft; a tagline; Overview, Website `https://news.microsoft.com/`, Industry
  "Software Development", Company size "10,001+ employees", Headquarters "Redmond, Washington", Founded 1975,
  Specialties; followers.
- `/search/results/people/?keywords=…`: three results (with `?miniProfileUrn=…` on each profile link) when the
  keywords contain "product manager", "No results found" otherwise; the keywords are echoed in the search box.

Tests: `tests/test_linkedin_plans.py` (offline): each plan validates, passes `local_problem`, fails
`cloud_problem`, has the sign-in descriptor of P2.10 and the input/output schemas of P2.10; `normalize` maps
`https://www.linkedin.com/in/williamhgates/`, `https://linkedin.com/in/williamhgates`,
`http://in.linkedin.com/in/williamhgates/?trk=x` and `williamhgates` to `williamhgates` (and the company forms to
`microsoft`), and refuses `https://evil.org/in/x`, `../x`, `a/b`, `https://www.linkedin.com/company/x` for a
profile; `search_people`'s goto URL encodes `a&b #c` as `a%26b%20%23c`; `static_goto_urls` stay on the site for
`https://www.linkedin.com` and for a fixture base. `tests/test_local_plans_browser.py` (`browser` marker, headless
Chromium, `LocalBrowser` on a temporary profile with `allow_hosts` = the fixture): `sign_in` with autologin returns
true and the session persists in the profile; the three plans return exactly the fixture's values (search: three
results whose `profile_url` has no query; `a&b` echoed intact; other keywords → `results: []`); an unknown handle →
`plan_failed` with the plan's message; expired sessions and the challenge page → `runner_needs_login` at step
`session`; `/in/redirect-away/` → `off_site_redirect`; a plan whose goto leaves the site → `url_blocked`; none of
the fixture's token values appears in any `PlanWire` or failure report; and the full journey through the app
(`TestClient`, the real agent loop with `AgentClient(http=…)` and `LocalBrowser`): the three plans created from the
shipped JSON on a fixture-based site, locked, read through `/v2` with their outputs, the jobs with no `ai` block and
`stats.ai_calls` 0, `sessions` `ok`, then expired → 503 `runner_needs_login` and `logged_out`, and no token value
in any stored job.

**Slice U: what it builds.** P2.11. `lib/api.ts`: `run_on`, `has_sign_in` and `pacing` on `Site`, `run_on` on
`SiteSummary`, `sitesApi.patchSite` and `sitesApi.patchAction`, `Runner.sessions` as
`Record<string, {state: "ok" | "logged_out"; checked_at: string}>`, `calls?` on the lookup response, and friendly
messages for `runner_needs_login`, `runner_rate_limited` (with `retry_after_s`) and the reasons `plan_failed`,
`invalid_plan`, `plan_not_local`, `signed_in_site`. `components/sites.tsx` gains a `RunOnBadge`. No dependency is
added; the gate is lint, type-check and build (A19).

**Slice E: what it builds.**
- `tests/test_local_plans_e2e.py` (offline: `TestClient`, the real agent loop, a fake browser whose `run_plan`
  returns canned runs with a planted token also returned by `cookie_secrets`): sign in through the fake Zer0, lock
  the seeded `read_profile`, pair, read → 200 with the token redacted, no `ai` block, `stats.ai_calls` 0; a second
  read at once → 429 with `Retry-After`; with the pacing clock moved past the interval → 200; a needs-login run →
  503 and `logged_out` in `/v1/runners`; `report_session("ok")` → `ok`; removing the member → the runner is revoked.
- `tests/smoke_local_plans.py` (a plain script, like `tests/smoke_local_runner.py`): a temporary SQLite database;
  `scraper0 migrate`, `create-tenant`, `create-api-key`, `create-runner-pairing`; `tests/fake_linkedin.py
  --autologin` as a child process; a site at the fixture's base URL with the three plans created from the shipped
  JSON files (`run_on: local`), locked, and pacing set to a 3 s interval through the service functions;
  `scraper0 serve` on a free port; `scraper0 agent pair`, then `scraper0 agent login <site_id> --headless --browser
  chromium --allow-host 127.0.0.1:<fixture port>` (must exit 0), then `scraper0 agent run --headless --browser
  chromium --long-poll --allow-host …` in the background, all with a temporary `--home`. Over HTTP with the API key:
  `read_profile` → `output.name == "Bill Gates"`; `read_company` at once → 429 `runner_rate_limited` with a
  `Retry-After` header; after the wait → `output.industry == "Software Development"`; after the wait
  `search_people` → three results; `POST /__control/expire` on the fixture, then `read_profile` → 503
  `runner_needs_login`; the server log has a `runner_job_done` line per job; `GET /v1/jobs/{id}` of every job contains
  none of the fixture's token values. Prints `SMOKE OK` and exits 0, or exits 1 naming the step; always stops its
  child processes.

**Gate (all must pass, run from the repo root).** Phase 2 has no AI on any path, so no LLM key is needed.

```bash
# 1. migrations on a fresh database, both directions, and no drift
GATE_DIR="$(mktemp -d)"
DB="sqlite:///$GATE_DIR/gate.db"
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic upgrade head
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic check
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic downgrade 0005
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic upgrade head

# 2. lint and the offline suite: no new failures (the six known ones, A37, deselected, so this must exit 0;
#    all six fail the same way on main and are not caused by this work)
uv run ruff check src tests
uv run pytest -q \
  --deselect tests/test_api.py::test_api_keys_and_isolation \
  --deselect tests/test_api.py::test_refresh_items_and_change_feed \
  --deselect tests/test_api.py::test_ai_unavailable_is_reported_not_silent \
  --deselect tests/test_api.py::test_sse_stream_and_cancel \
  --deselect tests/test_api.py::test_sources_and_tick \
  --deselect tests/test_api.py::test_sse_accepts_tenant_query_param
uv run pytest -q tests/test_redact.py tests/test_agent_redaction.py tests/test_core_imports.py \
  tests/test_migrations_data.py tests/test_local_plans_e2e.py tests/test_base_url.py \
  tests/test_local_plans.py tests/test_pacing.py tests/test_runner_plans.py    # named: must pass

# 3. real Chromium: the new browser tests, then every browser test (Phase 1's included)
uv run playwright install chromium
uv run pytest -q -m browser tests/test_local_plans_browser.py tests/test_action_plans_local.py
uv run pytest -q -m browser

# 4. live servers, documented commands, content asserted
uv run python tests/smoke_local_runner.py          # must print SMOKE OK
uv run python tests/smoke_local_plans.py           # must print SMOKE OK

# 5. frontend
cd frontend && npm ci && npm run lint && npx tsc --noEmit && npm run build
```

Postgres, required whenever one can be started (either method of the Phase 1 gate; if neither is possible the
gate report says so): the Phase 1 Postgres commands, plus on `scraper0_mig` after `upgrade head` and `check`:

```bash
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0_mig \
  uv run alembic downgrade 0005
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0_mig \
  uv run alembic upgrade head
```

(the suite's Postgres pass runs `tests/test_pacing.py`'s concurrency tests on Postgres). No infrastructure
changes: no new cloud resource, nothing under `deploy/` or `.github/workflows/`; `0006` runs at start-up as every
migration does.

**How the user tests it.** The root session keeps the dev servers running: the API on `http://127.0.0.1:5001`
(restarted after the build, so migration `0006` and the LinkedIn seeds run) and the dashboard on
`http://localhost:3000`. Use your existing pairing (`~/.scraper0/agent/`); no new pairing is needed. Do not use
Ctrl-C on anything but the agent.

1. **Sign in to LinkedIn once, in the runner's own Chrome profile.** If `uv run scraper0 agent run` is running,
   stop it (Ctrl-C). Run `uv run scraper0 agent login linkedin-com`. A Chrome window opens on LinkedIn's sign-in
   page; sign in as you normally do (two-step check included). The terminal prints "signed in: this runner will
   read linkedin-com as you" and exits. In **Local runners** your runner's row shows **linkedin-com: signed in**.
   (Running it again prints "already signed in to linkedin-com".)
2. Start the runner again: `uv run scraper0 agent run`.
3. **Lock the drafts.** Open **Sites** → `linkedin-com`. The site and its three actions (`read_profile`,
   `read_company`, `search_people`) carry a **local** badge. Open each action and lock version 1.
4. **Read from the dashboard.** In **Local runners** → **Test your runner**, pick `read_profile`, enter
   `https://www.linkedin.com/in/williamhgates/`, run it. The runner's window opens the profile in a tab and closes
   it; the card shows the output: `name` "Bill Gates", a headline, a location. Wait 20 s, then `read_company` with
   `https://www.linkedin.com/company/microsoft/`: `name` "Microsoft", `industry`, `headquarters`. Wait 20 s, then
   `search_people` with `product manager bangalore`: a list of people with names, headlines and `profile_url`s.
5. **Pacing.** Run any read twice within 20 s: the second answers **runner_rate_limited**, "try again in N s", and no
   job is created.
6. **By curl** (an API key from **API keys**):
   ```bash
   curl -sS -i -X POST "http://127.0.0.1:5001/v2/sites/linkedin-com/actions/read_profile/read" \
     -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
     -d '{"input": {"profile": "williamhgates"}, "run_as": "<your sign-in email>"}'
   ```
   Expected: 200 with `data.output.name` "Bill Gates". Run it again at once: 429 `runner_rate_limited` with a
   `Retry-After` header.
7. **Nothing secret left the machine.** Take the `job_id` of step 6 and run
   `curl -sS "http://127.0.0.1:5001/v1/jobs/<job_id>" -H "X-API-Key: $KEY" | grep -Ei 'ajax:|li_at|jsessionid|csrf'`.
   Expected: no output. The job's result holds only `data` (the output), `plan_run` and `runner`: no HTML.
8. **Signed out.** In the runner's Chrome window open linkedin.com and sign out (Me → Sign Out). Read a profile
   again: it fails with **runner_needs_login** (503) and the message tells you to run
   `uv run scraper0 agent login linkedin-com`; the badge in **Local runners** turns to **linkedin-com: signed
   out**. Stop the runner, run `agent login` again, start the runner, and reads work again.
9. **Base URL bug.** As an admin, in **Set up a test action**, enter `https://example.comhttps://example.com`:
   refused with "base_url must be one address; it looks like two were pasted together", and no site is created.
   `https://example.comhttps/` is refused the same way ("the host example.comhttps ends in https"), and
   `https://example.com:` is refused too; `https://example.com` and `https://http.cat` still work. **Onboard a
   site** behaves the same.
10. **Watch for** (A47, A52): a LinkedIn security check that a normal Chrome window does not get, or a read that
    returns `null` where the page clearly shows a value. Either is a finding for the next draft version (an edited
    plan in `src/scraper0/site_plans/linkedin-com/` becomes a new draft on the next server start), not a reason
    to stop.

Labelled stubs, not bugs: the **Queue while offline** switch and the **Failures and repair** card ("Coming soon").
Revoking a removed member's runner (A49) needs a second member and is covered by the automated tests.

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
   screenshot and a DOM excerpt (redacted on the machine by `core/redact.py`, [local-runner.md](local-runner.md)
   P2.1; capped), stored with the job and shown on the job page.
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
- **DNS rebinding on the runner** (the guard resolves once per host per job, Chrome resolves again): needs the
  browser pinned to the resolved address.
- **A shared pair rate limit** (today in memory per instance and keyed on a client-supplied header, A32).
- **A redirect hop of a popup's first navigation** can pass before the CDP guard is attached to the popup
  ([local-runner.md](local-runner.md) "SSRF", accepted limits).
- Done in Phase 2 and no longer deferred: revoking a removed member's runners (A49) and a lazy
  `scraper0/core/__init__.py` (A51).

**Deferred follow-ups recorded by the Phase 2 spec:**
- **A CDP-level WebSocket guard**, only if the human gate shows that Playwright's WebSocket mock draws a security
  check on LinkedIn (A47).
- **Junk sites created before P2.9** (the `example.comhttps` row from the Phase 1 test) stay in the database; there
  is no delete-site endpoint, and adding one is not part of this capability.
- **`lock_version` does not copy a version's `run_on` or implementation onto the action** (pre-existing): only the
  lock check of P2.3 keeps a locked version and its action from disagreeing.
- **Redaction gaps:** double-encoded query values and secret-looking path segments are not covered by
  [P2.1](local-runner.md#p21-what-leaves-the-machine-redaction).
