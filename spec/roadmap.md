# Roadmap: local browser automation (SMA-187)

This roadmap covers one capability only: the **local runner** ([local-runner.md](local-runner.md)). The rest of
scraper0 is already built and is described by the other files in `spec/`.

## What and who

- **What:** scraper0 can run a browser job on a person's own machine, in a dedicated Chrome profile where that
  person is signed in, for sites that cannot be reached or acted on from GCP.
- **Who:** people at smallTech tenants who pair a runner (`/app/runners`, `scraper0 agent`); the backends that call
  scraper0 for them (first sales0: LinkedIn post discovery, watch and research,
  [sales0-integration.md](sales0-integration.md)); tenant admins who lock actions and watch failures.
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
- [ ] (Phase 3) One `search_posts` pass on the fixture returns its posts with author, text, a permalink copied
      through "Copy link to post" and `usage.page_loads` 1, with the OS clipboard untouched; a fixture rate limit,
      captcha, checkpoint and sign-out each stop the run at once with their own code, the posts read so far, and a
      cool-down that refuses the next call with 429 `limit: "cooldown"`; the 2001st page load of a person's day is
      refused with 429 `limit: "page_loads"`; on the real account one gentle pass, one activity read and one company
      page read return content, and the stored jobs hold no `ajax:`, `li_at`, `JSESSIONID` or `csrf` text.
- [ ] (Phase 4, sales0 repo) A sales0 discovery run on an account set to the scraper0 backend produces the same
      kind of posts as its worker, and reacts to every error row of [sales0-integration.md](sales0-integration.md).
- [ ] (Phase 5, **dropped** 2026-12-24, see "Out of scope"; proven on the fixture only, never live) For a LinkedIn
      company page the named person administers, `list_scheduled_posts` returns its
      scheduled posts, `schedule_post` schedules one for a given future time and returns its id, and
      `delete_scheduled_post` removes it by id; a page the person does not administer answers `not_page_admin` with
      nothing done; writes run only from an admin-locked write version; a dry run never clicks the commit control
      (the fixture counts zero commits); a failure names the step and carries a screenshot; nothing is ever
      submitted twice for one idempotency key; a failure after the commit click is 409 `outcome_unknown`, never
      retried. Proven on the fixture first; live once the account administers smallTech's page.
- [ ] (Phase 6) A failed local action can be repaired into a new draft version, which an admin locks.

## Out of scope

- **Posting to a LinkedIn company page, and its scheduled posts** (the user's decision, 2026-12-24). content0 does this
  itself through a posting service (Linear SMA-253). Phase 5's code stays in the repository, unused: its four actions
  (`list_admin_pages`, `list_scheduled_posts`, `schedule_post`, `delete_scheduled_post`) are drafts, which no caller
  can run until an admin locks them, and none has ever run on the real LinkedIn. Its live gate is cancelled.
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
| **A. runner-core** (backend) | `src/scraper0/db/models.py`, `migrations/versions/0009_local_runners.py`, `src/scraper0/config.py`, `.env.example`, `src/scraper0/services/runners.py` (new), `src/scraper0/api/routes_runner.py` (new), `src/scraper0/api/app.py`, `src/scraper0/jobs/runner.py`, `src/scraper0/jobs/scheduler.py`, `tests/test_runners.py` (new) | none |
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
| **A. runner server** | `src/scraper0/db/models.py`, `migrations/versions/0010_local_plans.py` (new), `src/scraper0/services/pacing.py` (new), `src/scraper0/services/runners.py`, `src/scraper0/api/routes_runner.py`, `src/scraper0/api/routes_tenant.py`, `migrations/env.py` (SQLite `PRAGMA foreign_keys=OFF`, P2.6), `tests/test_runner_plans.py` (new), `tests/test_pacing.py` (new), `tests/test_migrations_data.py` (new, added by the audit) | contracts of C (`sign_in_descriptor`) and R (`redact.GENERIC`); reads B's `sites.PLAN_ACTIONS` (5-tuples, below) |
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

### Phase 3: LinkedIn reads that sales0 needs

**Goal.** Everything sales0's worker reads on LinkedIn can be read through `/v2` from the named person's runner:
one keyword search pass with scrolling, "see more" and post permalinks; a person's or a company's recent posts; a
company page as text; plus the Phase 2 reads. Paced like sales0 inside each call, stopped at the first LinkedIn
safety page with a server-enforced cool-down, and fenced by a daily page-load budget per person, with a written
contract sales0 can adopt ([sales0-integration.md](sales0-integration.md)).

**Entry gate: decided** (the user, at the Phase 2 gate): LinkedIn only, X deferred; sales0 first, keeping its
worker and gaining scraper0 as a second backend; the runner serves keyword post search, recent-activity watch and
company page text and keeps `read_profile`, `read_company`, `search_people`; "the runner caps page loads" (2000 a
day, admins can only tighten); posting comes later and only as a company page.

**Capabilities (5), plus two leftovers.** Contract: [local-runner.md](local-runner.md) "Phase 3" (P3.1 to P3.14;
A56 to A74).
1. **Three new LinkedIn read plans** (`search_posts`, `recent_activity`, `company_page_text`), seeded as drafts,
   whose outputs map 1:1 onto sales0's `ScrapedPost`, `raw_card` and `KeywordScrapeResult` (P3.1, P3.2).
2. **The `feed_posts` collector and the engine services behind it:** scroll until no growth, bounded "see more",
   "Copy link to post" through an in-page clipboard hook (the OS clipboard untouched), randomised bounded pacing,
   partial output, long calls (P3.3, P3.4).
3. **Safety stops:** LinkedIn's rate limit, captcha, checkpoint, sign-out and missing session as their own codes,
   detected before and after every navigation and scroll, stopping at once with the posts read so far, and pausing
   that person's reads on the server for 5 or 15 minutes (P3.5).
4. **Page budget:** a page load is a navigation; 2000 a day per person on LinkedIn, reserved at submit, enforced
   mid-call by the runner, settled from the reported `usage`, plus 20 s between calls and an error-streak fence
   (P3.6).
5. **Long calls and the integration contract:** `timeout_s: 0` submits, the job API polls and streams, cancels
   reach the runner; `sales0-integration.md` (P3.7, P3.8).

Also: redaction of the new outputs including each card's capped HTML (P3.9), migration `0011_page_budget` (P3.10),
the dashboard bits (P3.12), and the leftovers: `search_people.current` collapses whitespace, X moved to "Deferred
(not planned)" (P3.13).

**Slices.** P, K, A, S, L and U start together and build against the interfaces written in
[local-runner.md](local-runner.md) P3.3, P3.4, P3.6, P3.8 and P3.11. What waits is running some tests: K's browser
tests need P; A's need P; S's tests that run seeded plans need L's files; L's browser tests need P, K and A (and S
for the journey through the app). E starts when P, K, A, S and L have landed.

| Slice | Owns (only these files) | Depends on |
|---|---|---|
| **P. plan engine: pace, safety, budget, collect step** | `src/scraper0/core/action_plans.py`, `src/scraper0/core/safety.py` (new), `src/scraper0/core/pace.py` (new), `src/scraper0/core/collectors/__init__.py` (new), `src/scraper0/core/redact.py`, `tests/test_plan_engine_p3.py` (new), `tests/test_plan_engine_p3_browser.py` (new, `browser` marker), `tests/test_safety_rules.py` (new), `tests/test_pace.py` (new), `tests/test_redact_output.py` (new) | none |
| **K. feed_posts collector** | `src/scraper0/core/collectors/feed_posts.py` (new), `tests/test_feed_posts.py` (new), `tests/test_feed_posts_browser.py` (new, `browser` marker) | P's `CollectEnv` and registry contract (P3.3, P3.4) |
| **A. agent** | `src/scraper0/agent/browser.py`, `src/scraper0/agent/plans.py`, `src/scraper0/agent/loop.py`, `src/scraper0/agent/client.py`, `src/scraper0/agent/cli.py`, `README.md`, `tests/runner_fake.py`, `tests/test_agent.py`, `tests/test_agent_plans.py`, `tests/test_agent_p3.py` (new) | P (`ActionRunner` keywords, `.usage`, `LocalStop.partial`, `Redactor.output`) |
| **S. server: budget, cool-downs, codes, long calls** | `src/scraper0/db/models.py`, `migrations/versions/0011_page_budget.py` (new), `src/scraper0/services/pacing.py`, `src/scraper0/services/runners.py`, `src/scraper0/services/site_calls.py`, `src/scraper0/services/sites.py`, `src/scraper0/api/routes_runner.py`, `src/scraper0/api/routes_v2.py`, `src/scraper0/api/routes_jobs.py`, `tests/test_pacing.py`, `tests/test_local_plans.py`, `tests/test_migrations_data.py`, `tests/test_page_budget.py` (new), `tests/test_safety_stops.py` (new), `tests/test_long_calls.py` (new) | P (`plan_level`, `nav_upper_bound`, `local_problem`, `cloud_problem`, `Redactor.output`); L's file names for seeding |
| **L. LinkedIn plans + fixture** | `src/scraper0/site_plans/linkedin-com/search_posts.json` (new), `src/scraper0/site_plans/linkedin-com/recent_activity.json` (new), `src/scraper0/site_plans/linkedin-com/company_page_text.json` (new), `src/scraper0/site_plans/linkedin-com/read_profile.json`, `src/scraper0/site_plans/linkedin-com/read_company.json`, `src/scraper0/site_plans/linkedin-com/search_people.json`, `tests/fake_linkedin.py`, `tests/test_linkedin_plans.py`, `tests/test_local_plans_browser.py`, `tests/test_linkedin_reads_browser.py` (new, `browser` marker) | P (plan language), K (selector keys, limits), A (`LocalBrowser`) and S for its journey tests |
| **U. dashboard** | `frontend/lib/api.ts`, `frontend/app/app/runners/page.tsx`, `frontend/app/app/sites/[site_id]/page.tsx` | the shapes of P3.5, P3.6 and P3.12 only |
| **E. end-to-end + smoke** | `tests/test_local_reads_e2e.py` (new), `tests/smoke_local_reads.py` (new), `tests/test_local_plans_e2e.py`, `tests/smoke_local_plans.py` | P, K, A, S, L |

No file appears in two slices. `spec/` and `NOTES.md` belong to the spec-writer. No slice adds a dependency:
`pyproject.toml`, `uv.lock`, `frontend/package.json`, `tests/conftest.py`, `src/scraper0/cli.py`,
`src/scraper0/config.py`, `src/scraper0/site_plans/__init__.py` and `src/scraper0/core/__init__.py` are not touched.
Every other existing test file is not edited and must keep passing. No test contacts LinkedIn: every browser test
builds its plans on the fixture's base URL and gives `LocalBrowser` `allow=lambda _url: False` with the fixture as
the only `allow_hosts` entry, so no public address is reachable at all.

**Slice P: what it builds.** P3.4 in `core/action_plans.py` (the language additions, `plan_level`,
`nav_upper_bound`, `CollectEnv`, the goto order, `usage`, `budget_page_loads`, `pace_scale`, `rng`,
`LocalStop.partial`, `cloud_problem` for `collect`); P3.5's detection in `core/safety.py` (`validate(spec)`,
`Guard(spec, base_url)` with `attach(context, page)`, `detach()`, `cookie_present(context)`, `classify_url(url)`,
`classify(page, status, context) -> (kind | "ok" | "http_error", reason)`, `check(page, context, status=None)`
raising `LocalStop`, and the code table); `core/pace.py` (`Pacer`); `core/collectors/__init__.py` (`register`,
`validate`, `run`); `Redactor.output` in `core/redact.py`. Tests: `tests/test_plan_engine_p3.py` (offline): each
addition validates and each malformed form is a `PlanError` (pace bounds 499/60001/min > max, a pace step without
bounds, an unknown safety key, a URL rule with two matchers, `minimum` > `maximum`, `inputs_one_of` naming an unknown
input, `whitespace: "x"`, `max_chars: 0`, `page: "body"`, output `type: "dict"`, an unknown collector, three collect
steps); `check_inputs` with `minimum`/`maximum` and `inputs_one_of` (both, neither, one); `plan_level` 1 for both
SmartOne BLR plans and for Phase 2 plans without the additions, 2 for each addition alone; `nav_upper_bound` (1 for
one goto, 1 for two `when` gotos with one input given, 2 with a `vars.*` goto); `cloud_problem` for a collect plan;
every Phase 2 plan test still passes. `tests/test_safety_rules.py` (offline): the classifier's order on synthetic
signals, row by row of sales0's `classify_page` table (429, 999, captcha marker, each URL rule, a query containing
`login` not matching, cookie missing, login form, authwall, 404 `http_error`, 200 ok); `same_site` `domain` versus
`origin`; the latches on fake response and navigation events (first wins; an off-site 429 ignored; 403 on
`/voyager/api/` latched, on `/static/` not). `tests/test_pace.py`: bounds, the quarter `short`, `pace_scale`
clamping, `scroll_steps` sums, injected `rng` gives repeatable values. `tests/test_redact_output.py`: `outer_html`
and `*_html` keys go through `html()` (a hidden CSRF input inside a card is redacted), other keys as `value()`, a
1 MB clean output is unchanged. `tests/test_plan_engine_p3_browser.py` (`browser`, headless Chromium, small pages
on `http.server`): pace waits are within bounds and before each page action (timed with `pace_scale` 0.01 and a
recording clock); `usage.page_loads` counts gotos including a failing one; a second goto past `budget_page_loads`
1 → `LocalStop("page_budget")` with `partial`; the session cookie check (absent before the first goto →
`runner_session_missing` with zero page loads; removed mid-run → `runner_needs_login`); a 429 on a background fetch
latches and stops at the next check; a redirect to `/checkpoint/x` → `site_checkpoint`; a captcha iframe →
`site_captcha`; a 403 document with `http_error: stop` → `site_http_error`, with `continue` the plan's own `expect`
decides; `scroll` steps scroll the page; `whitespace` and `max_chars` and `page` fields; a registered test collector
receives a working `CollectEnv` (`publish` then a stop gives `partial`); cancel during a pace stops within 300 ms.

**Slice K: what it builds.** P3.3: the port of sales0's card discovery, extraction, "see more" and permalink
capture into `core/collectors/feed_posts.py`, every selector from `env.selectors`. Tests: `tests/test_feed_posts.py`
(offline): `validate` (a missing or extra selector key, a bad regex, a limit neither an int nor a template);
`parse_cards` on raw dicts covering each strategy, dedupe, cap, `TextMissing` counted in `field_misses["text"]`,
`truncated`, `card_post_urn` (one URN named, two named, a reshare), the `url` order of P3.2, `posted_relative` and
`posted_date` against a fixed date, `raw_card` caps (20,000 characters of text and HTML, 25 links, 30 hashtags);
`canonical_post_url` for a same-site URN link, a `/posts/` slug link, an off-site link and an `lnkd.in` link; the
module's source contains none of the LinkedIn literals listed in P3.3. `tests/test_feed_posts_browser.py`
(`browser`; static pages written by the test, SDUI-, URN- and listitem-shaped, a lazy column that adds cards on
wheel events, "…more" toggles, a menu with "Save" and "Copy link to post" that calls `navigator.clipboard.writeText`
with a same-site link or a short link; `Clipboard.prototype.writeText` spied before the hook): the scroll loop ends
with `cap`, `no_growth` and `max_scrolls` on pages built for each; expands click only toggles and at most
`max_expands`; permalinks: hits for same-site and short links, a card gone skipped, 3 misses in a row end it,
"Save" never clicked, the original clipboard never called; `deadline` when `time_left` is under 60 s;
`drift_warning` on a page with list items and no parsable post; a stop raised by `checkpoint` mid-loop leaves the
last `publish`.

**Slice A: what it builds.** P3.8's agent half: `plan_level` in claims, `budget` and `pace_scale` into
`run_plan`, `usage` on every report, `partial` on failures, `to_plan_wire` with `Redactor.output` and the 6 MB
trimming of P3.9, `to_partial_wire`, `--pace-scale` (honoured only for `--allow-host` sites, a warning otherwise),
the stop hints, `page_loads` in `agent_job_done`; `README.md` gains the new actions, `--pace-scale` and "What a
LinkedIn read does in your window". `tests/runner_fake.py` gains `plan_level`, `usage`, `partial`, a 10 MB `fail`
cap, and `runner_outdated`. Tests: `tests/test_agent_p3.py` (offline, fake browser): a claim sends `plan_level: 2`;
`complete` and `fail` carry `usage`; a `RenderError` with `partial` sends it, redacted (a planted cookie value in a
post's text and in `raw_card.outer_html` never reaches the fake server's raw bodies); a 7 MB collector output is
trimmed (largest `outer_html` first, `trimmed: true`) and a 7 MB output of a non-collect plan is
`result_too_large`; `budget` from the job reaches `run_plan`; `--pace-scale 0.05` is used for an `--allow-host`
site and ignored (1.0) for another; each stop code prints its hint. `tests/test_agent.py`: the import-set test also
asserts that importing the agent modules does not load `scraper0.core.collectors.feed_posts` (loaded on a collect
step only) and still loads none of P2.8's forbidden modules.
`tests/test_agent_plans.py`: its fake browser accepts `budget`; every Phase 2 test passes.

**Slice S: what it builds.** P3.6 (`services/pacing.py`), P3.7, P3.10 (models and migration), P3.11 and the server
half of P3.8. Updates `tests/test_pacing.py` (the new built-ins: `Limits(20, 2000, 2000)`, `daily_page_loads`
checks) and `tests/test_local_plans.py` (the `pacing` shape, claims with `plan_level: 2` for the seeded plans, the
six seeded LinkedIn drafts). Tests: `tests/test_page_budget.py`: reserve with `n`, the `page_loads` refusal and its
message, `settle` (refund, overrun charged, no report keeps all, the reserved day only), never-claimed jobs
refunded, `daily_page_loads` `PATCH` rules (looser, 0, a boolean refused; `null` resets), concurrency (ten threads,
`daily_page_loads` 3, `n` 1 → exactly three), the Asia/Kolkata rollover. `tests/test_safety_stops.py` (plays the
runner over HTTP from a thread): each stop code → its `/v2` status, `safety`, `partial`, `usage`, `Retry-After`,
`sessions` change and cool-down; the next call → 429 `limit: "cooldown"` with `cooldown_kind`; `agent login` `ok`
clears `logout` and `session_missing` but not `captcha`; a second tenant's call for the same person is refused too;
the error streak (4 `site_http_error` then a success → no pause; 5 in a row → `error_streak`); a level-2 job claimed
without `plan_level` → `runner_outdated`, page loads refunded, the next job still claimed. `tests/test_long_calls.py`:
`timeout_s: 0` answers 202 at once after every check (a paced call still 429, an offline runner still 503, both with
no job); `GET /v1/jobs/{id}` turns an unclaimed job into `runner_offline` after the claim window with no tick; a
`run_timeout_s` 900 plan queues `options.timeout_s` 900 and `deadline_s` 945; a `fail` body of 9 MB with `partial`
lands, one of 11 MB is 413 and the token is checked before any of it is read; the contract curl of `search_posts`
shows `"timeout_s": 0`. `tests/test_migrations_data.py` gains `downgrade 0006` / `upgrade head` with rows kept.

**Slice L: what it builds.** P3.1's three plans and the safety, pace and leftover changes to the three Phase 2
plans (their next drafts). `tests/fake_linkedin.py` gains (written from scratch, shaped like sales0's own fixture
`sales0/linkedin_fixture/` and its selectors, never downloaded):
- `/search/results/content/?keywords=…&datePosted=…&sortBy=…`: SDUI post cards in a lazy column
  (`[data-testid="lazy-column"]`): each card a `[role="listitem"][componentkey="expanded<KEY>FeedType_FLAGSHIP_SEARCH"]`
  holding a `[data-view-name="feed-full-update"]` with an actor block (`/in/<handle>/` link, name in
  `[aria-hidden="true"]`, headline, "2d •"), a truncated `[data-testid="expandable-text-box"]` with a
  `[data-testid="expandable-text-button"]` "…more" that reveals the full text, reaction and comment counts, hashtag
  links, and a control menu `[data-view-name="feed-control-menu"]` whose `button[aria-label="Open control menu for
  post by <Name>"]` opens a `[role="menu"]` portal with "Save", "Copy link to post" and "Not interested". "Copy link"
  calls `navigator.clipboard.writeText(…)` with `<base>/feed/update/urn:li:activity:<N>/` for even cards and
  `https://lnkd.in/p/<code>` for odd ones; like today's LinkedIn, a card's HTML names no URN, so every card is
  eligible for a permalink. Keywords containing `ai trainer` give 12 posts: 4 at load, 4 more per
  wheel gesture via a same-site `fetch('/voyager/api/search/posts?start=…')`; anything else shows "No results
  found". `layout` `"sdui"` (default), `"urn"` (cards with `data-urn`) or `"listitem"` (no `data-view-name`).
- `/in/williamhgates/recent-activity/all/`: 5 posts (3 by him, 2 he reacted to); `/company/microsoft/posts/`: 4;
  `/company/microsoft/`: the company home page (about text with "Software Development", and a recent-posts section
  that renders after the first scroll).
- Controls, also as `POST /__control/…`: `safety("rate_limit", after=N)` (the Nth voyager call answers 429),
  `safety("doc_999")`, `safety("captcha")` (pages get `iframe[src*="captcha"]`), `safety("checkpoint")` (gotos and
  the next voyager call redirect to `/checkpoint/challenge/`), `safety("logout_after", N)` (after N voyager calls the
  session ends and the page goes to `/login`), `safety("doc_403")`, `drop_cookie()` (the next response deletes
  `li_at`), `clicks()` (every click the page saw, by element), `clipboard_calls()` (calls of the page's original
  `Clipboard.prototype.writeText`, spied before any hook), `reset()`.

Tests: `tests/test_linkedin_plans.py` (offline): the six plans validate, pass `local_problem`, fail
`cloud_problem`, have `plan_level` 2, the P2.10 sign-in descriptor, `pace == {"min_ms": 3000, "max_ms": 9000}`, the
exact `safety` block of P3.5, `http_error` per P3.1, inputs and bounds of P3.1 (80/20/40/15 and 15/20/40), the
search URL for `a&b #c`, `date_posted` and `sort` encoded; `static_goto_urls` and `nav_upper_bound` 1 for each;
`recent_activity` refuses both and neither input; the selectors of both collect steps equal sales0's values (a table
in the test, copied once); `search_people.current` has `whitespace: "collapse"`; no fixed wait over 2 s; every
Phase 2 assertion kept. `tests/test_local_plans_browser.py`: updated for the safety block (the challenge page is now
`site_checkpoint`, not `runner_needs_login`) and `pace_scale` 0.01; everything else as Phase 2.
`tests/test_linkedin_reads_browser.py` (`browser`, `LocalBrowser` with `pace_scale` 0.01 on a temporary profile,
`allow` denying everything and the fixture as `allow_hosts`): `search_posts` with `max_posts` 8, `max_permalinks`
4 → 8 posts with names, profile URLs, full texts after "see more", `link_kind`, 2 URN permalinks and 2
`raw_card.copied_url` short links, `stop_reason` `cap`, `usage.page_loads` 1, `clicks()` only on toggles, triggers,
"Copy link to post" (never "Save"), `clipboard_calls()` 0; `max_posts` 80 → 12 posts and `no_growth`; other
keywords → `no_results`; each layout; `recent_activity` for the profile (5 posts, `activity_url`) and the company (4);
`company_page_text` (text containing "Software Development", the lazy section's text included, ≤ 20,000
characters); `search_people.current` on one line; each control → its stop code with `partial` (rate limit after 2
calls → posts of the first wheel), `drop_cookie` → `runner_session_missing` with `usage.page_loads` 0; none of the
fixture's token values in any `PlanWire`, partial or failure report; and the full journey through the app
(`TestClient`, the real agent loop, `LocalBrowser`): the six plans locked on a fixture-based site, `search_posts`
with `timeout_s: 0` → 202 → the job's result; a captcha → 503 `site_captcha`, then 429 `cooldown`.

**Slice U: what it builds.** P3.12. No dependency is added; the gate is lint, type-check and build (A19).

**Slice E: what it builds.**
- `tests/test_local_reads_e2e.py` (offline: `TestClient`, the real agent loop, a fake browser returning canned
  feed runs with a planted cookie value in a post's text and in `raw_card.outer_html`): lock the seeded
  `search_posts`; `timeout_s: 0` → 202; poll `GET /v1/jobs/{id}` → `succeeded` with posts, `usage.page_loads` 1,
  the planted value redacted everywhere (`data`, `partial`, events); a canned `site_rate_limited` with partial
  posts → the job's `error_code`, `result.partial.output.posts`, `result.safety.cooldown_until`; the next submit →
  429 `cooldown` with `Retry-After`; `GET /v1/runners` shows `pacing.linkedin-com.cooldown`; with the clock moved
  past it → 202 again; page budget: `daily_page_loads` 2 through `PATCH`, two calls → the third 429 `page_loads`.
  `tests/test_local_plans_e2e.py`: its fake browser accepts `budget` and returns `usage`; every Phase 2 assertion
  kept.
- `tests/smoke_local_reads.py` (a plain script like `tests/smoke_local_plans.py`; a temporary SQLite database and
  free ports only, never the dev database or port 5001): `scraper0 migrate`, `create-tenant`, `create-api-key`,
  `create-runner-pairing`; `tests/fake_linkedin.py --autologin` as a child process; a site at the fixture's base
  URL with the six plans created from the shipped JSON (`run_on: local`), locked, and pacing set to a 3 s interval
  and 12 page loads a day through the service functions; `scraper0 serve`; `scraper0 agent pair`, `agent login …
  --headless --browser chromium --allow-host 127.0.0.1:<fixture port>` (exit 0), then `agent run --headless --browser
  chromium --long-poll --pace-scale 0.02 --allow-host …` in the background, all with a temporary `--home`. Over HTTP
  with the API key: `search_posts` (`keywords` "ai trainer", `max_posts` 6, `max_permalinks` 2, `timeout_s` 0) →
  202, polled to `succeeded`: 6 posts with author and text, one `/feed/update/urn:li:activity:` permalink, one
  `lnkd.in` `copied_url`, `usage.page_loads` 1, fixture `clipboard_calls` 0; after the interval `recent_activity`
  (`profile` williamhgates) → 5 posts; `company_page_text` (`microsoft`) → text with "Software Development";
  `control/safety rate_limit after=1` then `search_posts` → 503 `site_rate_limited` with partial posts; the next call
  → 429 `limit: "cooldown"` and a `Retry-After` header; the cool-down cleared through the service function;
  `captcha` → 503 `site_captcha`; cleared; `checkpoint` → 503 `site_checkpoint`; cleared; `drop_cookie` → 503
  `runner_session_missing`; `agent login` again; calls until the 12 page loads are spent → 429 `limit:
  "page_loads"`. The server log has a `runner_job_done` line per job; `GET /v1/jobs/{id}` of every job contains none
  of the fixture's token values. Prints `SMOKE OK` and exits 0, or exits 1 naming the step; always stops its child
  processes. `tests/smoke_local_plans.py`: its agent runs with `--pace-scale 0.01` (the Phase 2 plans now pace) and
  every Phase 2 assertion is kept.

**Gate (all must pass, run from the repo root).** No AI on any path, so no LLM key is needed. Every command uses a
scratch database and free ports; none touches the root session's API on port 5001 or its dev database.

```bash
# 1. migrations on a fresh database, both directions, and no drift
GATE_DIR="$(mktemp -d)"
DB="sqlite:///$GATE_DIR/gate.db"
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic upgrade head
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic check
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic downgrade 0006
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
uv run pytest -q tests/test_plan_engine_p3.py tests/test_safety_rules.py tests/test_pace.py \
  tests/test_redact_output.py tests/test_feed_posts.py tests/test_agent_p3.py tests/test_page_budget.py \
  tests/test_safety_stops.py tests/test_long_calls.py tests/test_linkedin_plans.py tests/test_local_reads_e2e.py \
  tests/test_pacing.py tests/test_local_plans.py tests/test_migrations_data.py      # named: must pass

# 3. real Chromium: the new browser tests, then every browser test (Phases 1 and 2 included)
uv run playwright install chromium
uv run pytest -q -m browser tests/test_plan_engine_p3_browser.py tests/test_feed_posts_browser.py \
  tests/test_linkedin_reads_browser.py tests/test_local_plans_browser.py
uv run pytest -q -m browser

# 4. live servers on scratch databases and free ports, documented commands, content asserted
uv run python tests/smoke_local_runner.py          # must print SMOKE OK
uv run python tests/smoke_local_plans.py           # must print SMOKE OK
uv run python tests/smoke_local_reads.py           # must print SMOKE OK

# 5. frontend
cd frontend && npm ci && npm run lint && npx tsc --noEmit && npm run build
```

Postgres, required whenever one can be started (either method of the Phase 1 gate; if neither is possible the
gate report says so): the Phase 1 Postgres commands (the suite with the six deselects), plus on `scraper0_mig`
after `upgrade head` and `check`:

```bash
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0_mig \
  uv run alembic downgrade 0006
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0_mig \
  uv run alembic upgrade head
```

(the suite's Postgres pass runs `tests/test_page_budget.py`'s concurrency test on Postgres). No infrastructure
changes: no new cloud resource, nothing under `deploy/` or `.github/workflows/`; `0007` runs at start-up as every
migration does.

**How the user tests it.** The root session runs this on the user's real, signed-in LinkedIn account, **gently**:
one keyword, small limits, one call at a time. Safety stops are shown only on the fake site, never provoked on
LinkedIn. The API stays on `http://127.0.0.1:5001` with the dev database (restarted after the build, so migration
`0007` runs and the new drafts are seeded), the dashboard on `http://localhost:3000`. Do not use Ctrl-C on anything
but the agent.

1. **Update the runner.** Stop `uv run scraper0 agent run` (Ctrl-C) and start it again from the updated checkout:
   `uv run scraper0 agent run`. **Local runners** shows it online and `linkedin-com: signed in` with "0 / 2000 page
   loads today". (If it says signed out: stop it, `uv run scraper0 agent login linkedin-com`, start it again.)
2. **Lock the drafts.** **Sites** → `linkedin-com`: the new `search_posts`, `recent_activity` and
   `company_page_text` (version 1) and the next drafts of `read_profile`, `read_company` and `search_people` (they
   gained pace and the safety rules). Lock each. The site page shows "20 s between reads, 2000 page loads per person
   per day".
3. **Copy something to your clipboard** (any text in a note), to check later that the runner never touches it.
4. **One gentle search pass.** **Local runners** → **Test your runner** → `search_posts`: `keywords` "hiring ai
   trainer", `date_posted` past-week, `max_posts` 5, `max_scrolls` 2, `max_expands` 5, `max_permalinks` 2. Watch the
   runner's Chrome window: one search page; two slow scrolls a few seconds apart; a few "…more" clicks; at most two
   "…" menus opened, "Copy link to post" pressed and each menu closed; nothing else clicked. It takes one to three
   minutes; the card keeps following the job. Expected: up to 5 posts with author names, headlines and full texts;
   `stop_reason`; `usage.page_loads` 1; `permalinks_found` up to 2 (an `lnkd.in` link in `raw_card.copied_url` is
   the expected form today). Paste your clipboard: it still holds your text.
5. **Your own recent activity.** Wait 20 s, then `recent_activity` with `profile` = your own profile URL,
   `max_posts` 5, `max_scrolls` 1: your recent posts (and posts you reacted to), no menu opened.
6. **One company page.** Wait 20 s, then `company_page_text` with `company` = `microsoft` (or your company): the
   page's text, a title, the URL.
7. **By curl, asynchronously** (an API key from **API keys**):
   ```bash
   curl -sS -X POST "http://127.0.0.1:5001/v2/sites/linkedin-com/actions/search_posts/read" \
     -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
     -d '{"input": {"keywords": "hiring ai trainer", "max_posts": 3, "max_scrolls": 1, "max_expands": 3,
          "max_permalinks": 0}, "run_as": "<your sign-in email>", "timeout_s": 0}'
   ```
   Expected: 202 with a `job_id` at once. `curl -sS "http://127.0.0.1:5001/v1/jobs/<job_id>" -H "X-API-Key: $KEY"`
   every few seconds shows `progress` (`scrolls`, `cards`) and then `succeeded` with `result.data.posts` and
   `result.usage`. Running the same call again at once answers 429 `runner_rate_limited` with a `Retry-After`.
8. **Nothing secret left the machine.** For each job above,
   `curl -sS "http://127.0.0.1:5001/v1/jobs/<job_id>" -H "X-API-Key: $KEY" | grep -Ei 'ajax:|li_at|jsessionid|csrf'`
   prints nothing.
9. **The budget moved.** **Local runners** shows the page loads today grown by exactly one per call that ran
   (four from steps 4 to 7; the refused repeat in step 7 counted nothing).
10. **Safety stops, on the fake site only.** `uv run python tests/smoke_local_reads.py` prints each step: a rate
    limit, a captcha, a checkpoint and a missing session each stopping the pass with its own code and the posts read
    so far, the cool-down refusing the next call, and the page budget running out; ends with `SMOKE OK`.
11. **Watch for** (A52, A62): a LinkedIn security check, a captcha or anything a normal window would not get: stop
    the agent at once (Ctrl-C); the run itself should already have stopped with `site_checkpoint` or `site_captcha`
    and **Local runners** shows "paused until …". A pass that returns posts with empty authors or texts, or
    `drift_warning: true`, is a selector finding: the selectors are in
    `src/scraper0/site_plans/linkedin-com/search_posts.json` (`selectors`), an edited file becomes the next draft
    on the next server start, and an admin locks it.

Labelled stubs, not bugs: the **Queue while offline** switch and the **Failures and repair** card ("Coming soon").

---

### Phase 4: sales0 adopts scraper0 as a second LinkedIn backend (sales0 repo)

**Goal.** A sales0 LinkedIn account can be set to the `scraper0` backend; its discovery, watch and company research
then run through scraper0 on the account owner's runner, with sales0's caps, triage and review flow unchanged. The
laptop worker keeps working for every other account; it is deprecated once the scraper0 backend has carried real
runs.

**Built in the sales0 repo, not here.** The PR and its tests are described in
[sales0-integration.md](sales0-integration.md) "Phase 4". scraper0 changes only if the PR finds a contract gap,
which then becomes a scraper0 change with its own spec entry.

**Gate (in sales0).** Its suite with a fake scraper0 covering every row of the reaction table; one live keyword on
a real account through the scraper0 backend, gently, as in Phase 3's human test.

**How the user tests it.** In sales0's Setup, switch one LinkedIn account to scraper0 (`run_as` = the owner's
scraper0 email), press Run now with one keyword, and see the posts in the review inbox; scraper0's **Local runners**
shows the page loads it spent.

---

### Phase 5: Scheduled posts on a LinkedIn company page for content0, with evidence

> **Dropped from scope on 2026-12-24**, after it was built and before any live run. content0 posts through a posting
> service instead (Linear SMA-253). The text below describes the code that is still here, unused.

**Goal.** content0 sees and manages the **scheduled posts** of a LinkedIn **company page**, acting as the page, from
the runner of a person who administers it: it lists them, schedules a new one for a given future time, and deletes
one by id. Writes run only from an admin-locked write version, with the existing idempotency and outcome rules.
The page is configurable per call; smallTech's company page is the first user. Personal posts are not planned
("Deferred (not planned)").

The user's decision (2026-12-23) fixes the order and the scope: (1) `list_scheduled_posts`, (2) `schedule_post`
(the main write content0 needs; publishing immediately is secondary), (3) `delete_scheduled_post` (needed to clean
up test posts). It replaces the earlier `create_company_post`/page-admin outline. Rescheduling or editing a
scheduled post is not planned until content0 asks for it.

**Capabilities (6).** Contract: [local-runner.md](local-runner.md) "Phase 5" (P5.1 to P5.16; A75 to A96).
**No migration** (P5.12). Publishing now is deferred out of the phase (A89).
1. **The page check and `list_admin_pages`:** every plan opens the page's admin view and stops with
   `not_page_admin` (422, nothing done) unless the person administers it with posting rights; slug and numeric id
   name the same page (P5.1, P5.11).
2. **`list_scheduled_posts`:** `{post_id, text, scheduled_at, scheduled_text, author, media, edit_url}` per post,
   times converted on the machine (P5.1, P5.2).
3. **`schedule_post` and `delete_scheduled_post`:** the first local writes, with the scheduler window checked on the
   server, typed text from the input only, one image downloaded on the runner, a verify re-read in the same run, and
   an idempotent delete (P5.1, P5.3, P5.4, P5.11).
4. **Local writes over the wire:** `site_write` local jobs, the commit handshake, the outcome table, 202 for long
   calls, replays by `Idempotency-Key` (P5.5, P5.6).
5. **Dry runs and the daily write cap:** `POST …/versions/{n}/dry-run`, the version's dry-run preview (per tenant), 10
   writes a day per person on LinkedIn on top of the shared read limits (P5.7, P5.8).
6. **Error evidence and the dashboard:** a viewport screenshot, a redacted DOM excerpt and the quoted page text for
   write failures and dry runs, kept 14 days and shown on the job page; the lock dialog and the Dry run button
   (P5.9, P5.13).

**Slices.** W and F start at once and have no dependency. A, S, L, U and E start together and build against the
interfaces written in [local-runner.md](local-runner.md) P5.3 to P5.10 and P5.12 to P5.14; what waits is running
some tests: A's browser test needs W; S's tests that seed or run the shipped plans need L's files; L's offline tests
need W, its browser tests need W, F and A, and its journey test S; E runs when W, A, S, F and L have landed.

| Slice | Owns (only these files) | Depends on |
|---|---|---|
| **W. plan engine for writes** | `src/scraper0/core/action_plans.py`, `src/scraper0/core/when.py` (new), `tests/test_plan_engine_p5.py` (new), `tests/test_when.py` (new), `tests/test_plan_engine_p5_browser.py` (new, `browser` marker) | none |
| **F. fake company-admin site** | `tests/fake_linkedin.py`, `tests/fake_linkedin_admin.py` (new), `tests/test_fake_linkedin_admin.py` (new) | none |
| **A. agent** | `src/scraper0/agent/browser.py`, `src/scraper0/agent/plans.py`, `src/scraper0/agent/loop.py`, `src/scraper0/agent/client.py`, `src/scraper0/agent/evidence.py` (new), `README.md`, `tests/runner_fake.py`, `tests/test_agent.py`, `tests/test_agent_p3.py`, `tests/test_agent_p5.py` (new), `tests/test_agent_evidence_browser.py` (new, `browser` marker) | W (`ActionRunner(dry_run, local_tz, on_failure)`, the `on_commit` order, `committed_click`, `capture`, `local_write_problem`, `check_inputs(grace_s)`) |
| **S. server: local writes, handshake, dry runs, cap, evidence** | `src/scraper0/services/site_calls.py`, `src/scraper0/services/runners.py`, `src/scraper0/services/pacing.py`, `src/scraper0/services/sites.py`, `src/scraper0/api/routes_v2.py`, `src/scraper0/api/routes_runner.py`, `src/scraper0/api/routes_jobs.py`, `tests/test_local_plans.py`, `tests/test_local_writes.py` (new), `tests/test_write_handshake.py` (new), `tests/test_dry_run.py` (new), `tests/test_write_cap.py` (new), `tests/test_evidence_store.py` (new) | W (`local_write_problem`, `check_inputs(now=)`, `plan_level` 3, `write_summary`); L's file names for seeding |
| **L. LinkedIn page plans** | `src/scraper0/site_plans/linkedin-com/list_admin_pages.json` (new), `src/scraper0/site_plans/linkedin-com/list_scheduled_posts.json` (new), `src/scraper0/site_plans/linkedin-com/schedule_post.json` (new), `src/scraper0/site_plans/linkedin-com/delete_scheduled_post.json` (new), `tests/test_linkedin_page_plans.py` (new), `tests/test_linkedin_pages_browser.py` (new, `browser` marker) | W (the language), F (the fixture), A (`LocalBrowser.run_plan(write=…)`), S for its journey test |
| **U. dashboard** | `frontend/lib/api.ts`, `frontend/app/app/sites/[site_id]/action-panel.tsx`, `frontend/app/app/jobs/[id]/page.tsx`, `frontend/app/app/runners/page.tsx` | the shapes of P5.5, P5.7, P5.9 and P5.13 only |
| **E. end-to-end + smoke** | `tests/test_local_writes_e2e.py` (new), `tests/smoke_local_writes.py` (new) | W, F, A, S, L |

No file appears in two slices. `spec/` and `NOTES.md` belong to the spec-writer. No slice adds a dependency or a
migration: `pyproject.toml`, `uv.lock`, `frontend/package.json`, `migrations/`, `src/scraper0/db/models.py`,
`tests/conftest.py`, `src/scraper0/cli.py`, `src/scraper0/agent/cli.py`, `src/scraper0/config.py`,
`src/scraper0/jobs/`, `src/scraper0/site_plans/__init__.py` and `src/scraper0/core/__init__.py` are not touched.
Every other existing test file is not edited and must keep passing (in particular `tests/test_action_plans_local.py`:
`local_problem` keeps its "write" message and SmartOne BLR's `track_issue` still passes it; every shipped
`linkedin-com` file has a session `sign_in` descriptor). One exception was allowed during the build: a
one-assertion update in `tests/test_action_plans_local.py`, whose stale message check predated Phase 3's
login hint naming the site id with its port; nothing else in that file changed. No test contacts LinkedIn: every
browser test builds its plans on the fixture's base URL and gives `LocalBrowser` `allow=lambda _url: False` with the
fixture as the only `allow_hosts` entry (the image download included).

**Slice W: what it builds.** P5.3 and P5.4 in `core/action_plans.py` (the additions, `PLAN_STOP_CODES`,
`plan_level` 3, `local_write_problem`, `local_problem` refusing `type`/`verify`/`dry_run`, `cloud_problem` refusing
the local-only steps, `_walk` into `verify.steps`, `nav_upper_bound` counting verify gotos, `write_summary` and
`commit_words`,
`check_inputs(…, now, grace_s)`, `ActionRunner(dry_run, local_tz, on_failure)`, the local commit order of P5.6,
`committed_click`, `capture`, the image `download` hook with the content-type and magic-byte checks) and
`core/when.py`. Tests: `tests/test_when.py` (offline): every token both ways, `[literal]`, English names under a
non-English locale, the year rule across New Year, `check_window` (59 min refused, 60 accepted, 90 days + 1 minute
refused, :07 refused, a naive time refused, `+05:30` input → canonical `Z`, `grace_s` 900 accepts 46 min).
`tests/test_plan_engine_p5.py` (offline): each addition validates and each malformed form is a `PlanError` (a `type`
value with `{vars.x}` of a non-datetime step, of a datetime step whose `from` is not exactly one `{input.<name>}`,
or with more than 20 literal characters counting a typed datetime format's literals, `delay_ms` [5, 50], a `pick`
`code` of `site_captcha`, a `verify` before the commit step, a step other than `pace` between commit and `verify`, a
`fill` inside `verify`); the forms that still validate but are reported by `local_write_problem` (P5.4), not as a
`PlanError`: two uploads, an upload without `kind: "image"`, a plan-level `verify` on a local write, a commit on a
`press`; `local_write_problem` row by row of P5.4; a `regex` beside `css` or `page` alone not making a plan level
3; `commit_words` of a commit step (P5.13); `local_problem` refuses `type` and still passes `track_issue`;
`plan_level` 3 for each addition alone and 2 for every Phase 3 plan; `nav_upper_bound` 2/2/3 for the shapes of
P5.1; `check_inputs` for `datetime_window`, `http_url` and `text_rules` (`\r\n`, U+202E, a lone `\x07`, 3001
characters); `write_summary` of a small write plan. `tests/test_plan_engine_p5_browser.py` (`browser`, small pages on
`http.server`): `type` into a contenteditable with newlines, `clear`, `check_text` failing on an editor that drops a
character, `dismiss` (a page whose listbox picks a suggestion on Enter: nothing picked); the commit order (`on_commit`
called after the target is found and before the click; `on_commit` raising → no click, `committed_click` false; a
latch set before the commit step → stop, no `on_commit`); `dry_run` (no `on_commit`, no click, `show` read, `discard`
run, the dry-run output); `verify` failing after a click → a `PlanError` the caller sees as `verify_failed` with
`committed_click` true; a plan stop code (`not_page_admin`, `identity_mismatch`) inside `verify` → `verify_failed`;
a commit step skipped by its `when` → the verify skipped; `regex` beside `css` keeping its old meaning below level 3
and applying to what was read at level 3; `on_failure` called once with the page before the tab closes; `click`
`all` with `max`; `pick` `prefix`/`same_minute`/`absent`/`max_rows`; `datetime` step and field with `local_tz` Asia/Kolkata and
America/New_York; `upload` of a PNG through an injected download hook, a `text/plain` and a fake PNG refused.

**Slice F: what it builds.** P5.14. `tests/test_fake_linkedin_admin.py` (offline, plain HTTP with the fixture's
cookie): the admin redirect for an admin, an analyst and a non-admin; the scheduled list's seeded rows and the empty
marker; every row starts with the author block carrying `urn:li:organization:<id>` (`data-urn` in layout a,
`componentkey` in layout b) ahead of the post's block, and layout b's row menu button reads "Open control menu for
post by {page name}"; `row_key` (global, and a post's own) puts the layout key in place of the post URN in that
row's holder attribute only (other rows unchanged); `urn_on_row` puts the post URN on the row's own `li` (`data-urn`
layout a, `componentkey` layout b) and none on the inner holder; `row_key` and `urn_on_row` set through `POST
/__control/pages` (a non-bool `urn_on_row` and an empty `row_key` refused) and reported by `GET /__control/admin`; a
post whose link is a LinkedIn `/feed/update/<URN>/` URL shows it in its link card;
`POST`/`DELETE` of `/voyager/api/scheduled-posts` change `scheduled_posts()` and `commits()`;
each `fail` knob changes the answer as P5.14 says (`restored_draft`: the editor holds "Draft: news from {page
name}"); the assets' content types and sizes; `reset()`.

**Slice A: what it builds.** P5.10's agent half and P5.9's capture: `claim` with `plan_level: 3`, `commit`,
`complete(capture)`, `fail(committed, capture)`, `_handle_write`, `check_plan_job` for `site_write`,
`LocalBrowser.run_plan(write=…)` and `tz`, the guarded image download into `<home>/tmp/`, `agent/evidence.py`;
`README.md` gains "What a LinkedIn page write does in your window". `tests/runner_fake.py` gains the `commit` answer
(with knobs: refuse, cancel, drop the first two answers, never answer), `committed` and `capture`. Tests:
`tests/test_agent_p5.py` (offline, fake browser that calls `on_commit` and then "clicks"): the handshake happens
before the click; `commit: false` with cancel → `cancelled`, `committed: false`, no click; three dropped answers →
`commit_unconfirmed`, no click; two dropped then `commit: true` → click; a failure after the click reports
`committed: true`; a cancel after the click still reports the real end; a dry run never calls `commit`; `capture`
is sent and a planted cookie value in its `dom_excerpt` and `page_text` never reaches the fake server's raw bodies;
a capture over 1 MB is dropped and the failure still lands; `check_plan_job` refuses a write plan that fails
`local_write_problem` and a `scheduled_at` 40 minutes ahead. `tests/test_agent.py`: the import-set test also covers
`scraper0.agent.evidence`. `tests/test_agent_p3.py`: the claim now sends `plan_level: 3`; every other assertion
kept. `tests/test_agent_evidence_browser.py` (`browser`): `capture` on a static page with a dialog (scope), a
hidden overlay (`hide`), a hidden CSRF input and a planted cookie value (redacted in `dom_excerpt`), a `<script>`
removed, a page whose JPEG exceeds 400 KB at quality 60 (re-encoded or omitted), the 5 s bound.

**Slice S: what it builds.** P5.5 to P5.9's server half and P5.12. Updates `tests/test_local_plans.py` (the
seeded actions now include the four Phase 5 plans; lookups pass `local_problem` at level 2 or 3, writes pass
`local_write_problem` at level 3). Tests (each plays the runner over HTTP from a thread, as the Phase 3 tests):
`tests/test_local_writes.py`: the check order of P5.5 (auth, a bad key, `timeout_s` 601, a naive or 59-minute
`scheduled_at`, `plan_not_local` for a write version with a captcha step), replay before the runner check (a stored
success answers 200 `replayed: true` with the runner offline), replay before the window check (a stored outcome
answered when its `scheduled_at` is now under 60 minutes ahead or past, A96), a same-key call refused by the
interval answering the other call's record, `run_as` and pacing refusals with no job, 200 on
success with the record `succeeded`, 202 at `timeout_s: 0` then the job and a replay, `force: true` runs again, two
concurrent calls with one key → one job, `runner_outdated` for a claim at level 2 (record `failed`, page loads
refunded), the contract curl of `schedule_post` (`run_as`, `timeout_s: 0`, the key header, the job poll).
`tests/test_write_handshake.py`: every row of P5.6's table, including the cancel flag refusing the handshake and a
cancel landing between the handshake's read and its conditional update winning (nothing committed),
`committed: false` after a stored `submit_started` → `failed`, `committed` missing after it → `outcome_unknown`,
`runner_lost` before and after the handshake, a safety stop after the click → 409 with `safety` and the cool-down
set, `verify_failed` → 409, and a dry-run job's `submit_started` answered `commit: false`. `tests/test_dry_run.py`:
who may (a tenant admin for themself; another person's `run_as` → 403; an API key with and without `run_as`; a
member who is not an admin → 403), a draft and a locked version, no write record, the cap untouched, the version's
`preview.dry_run` after a success and after a failure, the preview seen only by its own tenant (another tenant's
dry run neither shows nor overwrites it; an old shared `preview.dry_run` is shown to no tenant, A95),
`invalid_result` for a dry run whose output lacks `dry_run: true`. `tests/test_write_cap.py`: 10 writes then the 11th 429 `limit: "writes"` with `Retry-After` and
the page loads refunded, dry runs not counted, the Asia/Kolkata rollover, ten threads racing for the last slot on a
cap set to 3 → exactly three (run on Postgres by the suite's Postgres pass). `tests/test_evidence_store.py`: a
`fail` with a capture stores one `evidence` event and the summary, `GET …/evidence` and `…/screenshot` (content
type, headers), a non-JPEG screenshot dropped, a 70 KB `dom_excerpt` cut, a planted CSRF hidden input redacted by
the server's pass, `GET …/events` without the evidence row, another tenant's job 404, the 404 after
`purge_old_events` with a clock 15 days on.

**Slice L: what it builds.** P5.1 and P5.11: the four plan files. Tests: `tests/test_linkedin_page_plans.py`
(offline): the four validate; the two lookups pass `local_problem`, the two writes `local_write_problem`, all fail
`cloud_problem`, `plan_level` 3; the P2.10 sign-in descriptor, `pace == {"min_ms": 3000, "max_ms": 9000}`, the
P3.5 `safety` block with `http_error: "continue"`; inputs, bounds, `datetime_window` and `run_timeout_s` of P5.1;
`nav_upper_bound` 1/2/2/3; the `page` input accepts a slug, a numeric id and an admin URL and refuses
`company/../feed`; the page-check steps are the same four in the three plans that have them; every `type` value
comes from the input; no fixed wait over 2 s; the contract example of each is a valid call; the `post_id` regex
(the same in every list extract of the three plans) on row HTML: only a post URN from a `data-urn`/`componentkey`
attribute is an id, taken in P5.11's order, after the organization URN of the author block: the row's own-tag id
wins over a link card or reshare of another post; a lone nested id is accepted; a nested id plus a foreign
`/feed/update/` link, a reshare, a link in the text, a longer id starting with it (prefix) or a URL-encoded foreign
URN gives no id; a row with only a link gives no id; a `data-urn="urn:li:…"` inside another attribute's value or
in the text gives no id; an organization or member URN or a layout key gives no id; a 1 MB row is read within a
time bound (no catastrophic backtracking); every id it can give matches delete's input pattern (P5.11, A92); the
`unidentified` `no_id` regex is the exact complement (`<` exactly when `post_id` gives nothing); every `each` and the `loaded`/`reloaded` waits use the two top-level row selectors;
`schedule_post` has one `identity` expect (`identity_mismatch`, 15 s, no `when`) and `unidentified` + `mine_no_id`
before `mine`; `delete_scheduled_post` has `unidentified` + `no_id` (no `when`) after `posts`, `one_row` between
`target` and `menu` (no `href` forms), the four `menu` alternatives each tied to the row carrying the id (no `href`
forms), and `unidentified_after` + `no_id_after` before `gone`; `list_scheduled_posts` has `unidentified` + `no_id`
after `posts`.
`tests/test_linkedin_pages_browser.py` (`browser`, `LocalBrowser` with `pace_scale` 0.01, `tz` = the fixture's
zone, a temporary profile, `allow` denying everything and the fixture as `allow_hosts`): `list_admin_pages` (the
rail, then the Me menu with `admin_rail` false); `list_scheduled_posts` by slug and by id (the same page object;
each media kind, the row without an author, the long text whole, `scheduled_at` with the offset, every row's
`edit_url` distinct with its query kept, A94; each row's `post_id` is that post's own URN, never the page's
organization URN, in both layouts; every listed id is one `delete_scheduled_post` accepts) and on an empty
page; `admin_layout` "b" gives the same outputs; `not_page_admin` for the non-admin and the analyst page (no click);
`schedule_post` with text containing `@mention` and a newline (`mention_picked` never), with a link, with the PNG
(and refused for `not-image.txt`, `fake.png`, `big.png`), then `scheduled_posts()` holds it and the output's
`post_id` matches; `identity_personal` → `identity_mismatch`; `restored_draft` with `identity_personal` (a draft
naming the page, the author line the person's) → `identity_mismatch` at step `identity`, nothing committed;
`restored_draft` alone → the post still schedules with only the typed text; `time_rejected` → `plan_failed`, `commits()` 0;
`no_schedule_button` → `plan_failed`, `commits()` 0; `captcha_on_composer` → `site_captcha`, `commits()` 0; each
after-commit knob → a failure with `committed_click` true; a dry run of each write (`commits()` 0, `discards()` 1,
no `commit_*` click; for `schedule_post` `shown` holds the page name and the text, for `delete_scheduled_post` the
confirm dialog's words, with the page name in `output_so_far.page`, P5.7); `server_500` and `hang` after the click →
`verify_failed` (the composer did not close) with `committed_click` true; `delete_scheduled_post` (deleted, then
`already_absent` with no click); `schedule_post` then `delete_scheduled_post` with its `post_id` removes only that
post (every other seeded post still in `scheduled_posts()`), in both layouts; two rows carrying the id →
`plan_failed` "more than one scheduled post shows that post_id: nothing was clicked", no click, `commits()` 0;
rows without a post URN (`row_key`) fail `list_scheduled_posts` at `no_id` "the scheduled post shows no id", in
both layouts, the layout key never in the message; two single-row lists whose row shows the same layout key: each
list fails, and deleting the row's real URN or the layout key stops at `no_id` before any click (never
`already_absent`), the post still stored; one id-less row (a post's own `row_key`) stops the delete of another
listed post at `no_id`, nothing clicked, all six posts kept; a scheduled post whose row shows no id →
`verify_failed` at `mine_no_id` with `committed_click` true and one commit; a scheduled post linking a LinkedIn
post (`/feed/update/…` in its text) with `urn_on_row`, in both layouts: the list reads the row's own id, and each
such post deletes by its own id; the same with only a nested URN: the row shows no id (`schedule_post`
`verify_failed` at `mine_no_id`, `list_scheduled_posts` `plan_failed`, `delete_scheduled_post` `plan_failed` with
no click); the plans' selectors checked in Chromium on hand-written markup: 15 identity cases (pass: the author
element holding the name as its own span, the author element being the name, a switcher button with the name
inside the author element, no author element and a header naming the page; fail: the author element showing
"Founder at <page>", the name in another case, the member with a draft naming the page; with no author element, a
headline "Founder at <page>", a button naming it, a "Post as <page>" switcher, a menu item naming it, a listbox
option naming it, only the draft naming it; an author element wrapping the editor; a hidden author element with
the name in a header), the top-level rows (a nested list item is not a
row), `one_row` (a row embedding the id in a nested attribute is a second match; a row only linking to the id never
matches; no prefix match) and the `menu` alternatives (own-attribute row versus `one_row` row); no fixture token value in any wire,
partial, failure or capture. And the journey
through the app (`TestClient`, the real agent loop, `LocalBrowser`): the four plans locked on a fixture-based site;
`schedule_post` with `timeout_s: 0` → 202 → the job `succeeded`; the same key → `replayed: true` and `commits()`
still 1; `fail("after_commit", "hidden")` with a new key → 409 `outcome_unknown` with `reason: "verify_failed"`
and a capture whose screenshot endpoint answers `image/jpeg`.

**Slice U: what it builds.** P5.13. No dependency is added; the gate is lint, type-check and build (A19).

**Slice E: what it builds.**
- `tests/test_local_writes_e2e.py` (offline: `TestClient`, the real agent loop, a fake browser that runs the
  handshake through `on_commit` and returns canned write runs with a planted cookie value in the output and in the
  capture): lock the seeded `schedule_post`; a dry run → the version's `preview.dry_run.ok` and no record; a write
  with a key → 200, `write.committed` true, the record `succeeded`; the same key → `replayed: true`, no job; a canned
  failure before the handshake → 422 and the record `failed`, then the same key runs again; a canned failure after
  it → 409, the record `outcome_unknown`, the replay 409; the 11th write of the day → 429 `writes`; `GET
  /v1/jobs/{id}`, `…/events` and `…/evidence` of every job hold none of the planted value.
- `tests/smoke_local_writes.py` (a plain script like `tests/smoke_local_reads.py`; a temporary SQLite database and
  free ports only): `scraper0 migrate`, `create-tenant`, `create-api-key`, `create-runner-pairing`;
  `tests/fake_linkedin.py --autologin` as a child process; a site at the fixture's base URL with the four Phase 5
  plans created from the shipped JSON (`run_on: local`), locked, pacing 3 s; `scraper0 serve`; `agent pair`, `agent
  login … --headless --browser chromium --allow-host …`, then `agent run --headless --browser chromium --long-poll
  --pace-scale 0.02 --allow-host …` in the background, all with a temporary `--home`. Over HTTP with the API key:
  `list_admin_pages` → SmallTech Test; `list_scheduled_posts` (`page` `smalltech-test`) → the seeded posts with
  `scheduled_at`; a dry run of `schedule_post` → `stopped_at: "commit"` and the fixture's `commits()` 0; `schedule_post`
  (a time 10 days ahead on a quarter hour, `Idempotency-Key` `smoke-1`, `timeout_s: 0`) → 202, polled to
  `succeeded` with a `post_id`; the same key → `replayed: true`; `list_scheduled_posts` shows it;
  `delete_scheduled_post` → `deleted: true`, again → `already_absent: true`; `page` `othercorp` → 422
  `not_page_admin` with a capture whose screenshot endpoint answers `image/jpeg`; `fail after_commit hidden` and a new
  key → 409 `outcome_unknown`; a `scheduled_at` 30 minutes ahead → 422 `invalid_input` with no job. The server log
  has a `runner_job_done` line per job; no job, event or evidence holds a fixture token value. Prints `SMOKE OK` and
  exits 0, or exits 1 naming the step; always stops its child processes.

**Gate (all must pass, run from the repo root).** No AI on any path, so no LLM key is needed. Every command uses a
scratch database and free ports; none touches the root session's API on port 5001 or its dev database.

```bash
# 1. no migration: the head is still 0007, a fresh database upgrades, and there is no drift
GATE_DIR="$(mktemp -d)"
DB="sqlite:///$GATE_DIR/gate.db"
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic heads | grep -q '^0007 (head)'
test "$(ls migrations/versions/0*.py | wc -l | tr -d ' ')" = 7              # 0001 … 0007, nothing added
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic upgrade head
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL="$DB" uv run alembic check

# 2. lint and the offline suite: no new failures (the six known ones, A37, deselected, so this must exit 0)
uv run ruff check src tests
uv run pytest -q \
  --deselect tests/test_api.py::test_api_keys_and_isolation \
  --deselect tests/test_api.py::test_refresh_items_and_change_feed \
  --deselect tests/test_api.py::test_ai_unavailable_is_reported_not_silent \
  --deselect tests/test_api.py::test_sse_stream_and_cancel \
  --deselect tests/test_api.py::test_sources_and_tick \
  --deselect tests/test_api.py::test_sse_accepts_tenant_query_param
uv run pytest -q tests/test_when.py tests/test_plan_engine_p5.py tests/test_fake_linkedin_admin.py \
  tests/test_agent_p5.py tests/test_agent_p3.py tests/test_agent.py tests/test_local_writes.py \
  tests/test_write_handshake.py tests/test_dry_run.py tests/test_write_cap.py tests/test_evidence_store.py \
  tests/test_linkedin_page_plans.py tests/test_local_writes_e2e.py tests/test_local_plans.py \
  tests/test_action_plans_local.py tests/test_linkedin_plans.py              # named: must pass

# 3. real Chromium: the new browser tests, then every browser test (Phases 1 to 3 included)
uv run playwright install chromium
uv run pytest -q -m browser tests/test_plan_engine_p5_browser.py tests/test_agent_evidence_browser.py \
  tests/test_linkedin_pages_browser.py tests/test_linkedin_reads_browser.py
uv run pytest -q -m browser

# 4. live servers on scratch databases and free ports, documented commands, content asserted
uv run python tests/smoke_local_runner.py          # must print SMOKE OK
uv run python tests/smoke_local_plans.py           # must print SMOKE OK
uv run python tests/smoke_local_reads.py           # must print SMOKE OK
uv run python tests/smoke_local_writes.py          # must print SMOKE OK

# 5. frontend
cd frontend && npm ci && npm run lint && npx tsc --noEmit && npm run build
```

Postgres, required whenever one can be started (either method of the Phase 1 gate; if neither is possible the
gate report says so): the Phase 1 Postgres commands (the suite with the six deselects, which runs
`tests/test_write_cap.py`'s race and `tests/test_page_budget.py`'s on Postgres), plus on `scraper0_mig` after
`upgrade head` and `check`:

```bash
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0_mig \
  uv run alembic downgrade 0006
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0_mig \
  uv run alembic upgrade head
SCRAPER0_ENV=test SCRAPER0_DATABASE_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0_mig \
  uv run alembic check
```

No infrastructure changes: no new cloud resource, nothing under `deploy/` or `.github/workflows/`, no bucket (A85).

**How the user tests it.**
- *Now (fixture only; the account is not a page admin yet):* `uv run python tests/smoke_local_writes.py` prints each
  step (list pages, list scheduled posts, dry run, schedule, replay, delete twice, `not_page_admin` with a
  screenshot, `outcome_unknown`, an out-of-window time) and ends with `SMOKE OK`. In the dashboard (API on
  `http://127.0.0.1:5001` restarted after the build so the four drafts are seeded, dashboard on
  `http://localhost:3000`): **Sites** → `linkedin-com` shows `list_admin_pages`, `list_scheduled_posts`,
  `schedule_post` and `delete_scheduled_post` as drafts; opening `schedule_post`'s lock dialog shows "writes on
  LinkedIn as a company page", "clicks **Schedule**", what it types, and "never dry-run". Do not lock or call the
  writes on the real account yet.
- *Precondition (blocks the live part):* the user's LinkedIn account, signed in on their runner, is an admin of
  smallTech's company page with the right to create and manage posts (as of 2026-12-23 not granted yet).
- *Live (human-run, after the precondition):* the nine steps of [local-runner.md](local-runner.md) P5.16, in order:
  list pages; list scheduled posts by slug and by id; lock `schedule_post` and dry-run it (stops before "Schedule",
  no draft left); schedule one clearly marked test post 10 days ahead by curl with an `Idempotency-Key` (and see
  `replayed: true` on a repeat); see it in the list and on LinkedIn; delete it (`deleted: true`, then
  `already_absent: true`); list again; `not_page_admin` on a page you do not administer, with its screenshot on the
  job page; no token in any job or evidence. No post is published. A selector that does not match live is fixed in
  the plan's JSON (the next draft on the next server start), which an admin locks, as in Phase 3.

Labelled stubs, not bugs: the **Queue while offline** switch and the **Failures and repair** card ("Coming soon").

---

### Phase 6: Learn from failures, repair, and judicious queuing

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

**Gate.** The Phase 5 gate, plus `uv run pytest -q -m llm tests/test_local_repair.py` against router0 with the key
from `.env` (a plan with a deliberately broken target is repaired into a draft whose dry run passes on the fake
site), plus queue tests (a queued refresh is claimed when the runner returns, and fails at its deadline).

**How the user tests it.** Break a locked plan's selector, run it, open the failure, click **Repair**, review the
proposed draft and its dry-run preview, lock it, and run again. Schedule a local refresh, stop the agent, start it
an hour later and see the refresh run.

---

## Deferred (not planned)

- **X (`x-com`), reads and writes** (the user, 2026-12-23: "we don't need X right now, we should focus on
  LinkedIn"). Nothing in Phases 3 to 6 builds for X; the plan language, pacing, safety rules and runner are
  site-generic, so X would be new plan files, a fixture and its own safety block, specified when it is decided.
- **Posting to LinkedIn as a person** (the user: "we don't really need a way to post as person").
- **Posting to LinkedIn as a company page**, in any form: dropped 2026-12-24, see [Out of scope](#out-of-scope).
- **sales0's `layout_sample`** (a cleaned copy of the result page when a pass drifts): not returned by
  `search_posts` in Phase 3 (A70).
- **Infrastructure or a separate decision:** a bucket for screenshots; push transport (websocket or Pub/Sub) if
  polling latency ever matters; a packaged desktop app; Windows support.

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

**Deferred follow-ups recorded by the Phase 3 spec:**
- **Counting scrolls as page loads** (stricter than sales0's unit, A57), only if LinkedIn shows strain at sales0's
  volume; a change in `services/pacing.py` and `usage`, not in the wire.
- **The clipboard hook is detectable** by a page script that inspects `navigator.clipboard` (as in sales0); a
  CDP-level copy interception would hide it, if the human gate or later runs show a reason.
- **Fail fast on a busy runner** (refuse a submit at once when the person's runner already runs a job, instead of
  a 20 s claim wait): useful with ten-minute calls, but it changes Phase 2 behaviour; callers keep one call in
  flight per person meanwhile (A64).
- **`captcha` matches any path segment** (accepted limit): the safety rule
  `{"kind": "captcha", "segment_contains": "captcha"}` stops on any same-site path segment containing `captcha`,
  so a real page such as `/company/2captcha/` stops as `site_captcha` (15 min cool-down). Kept as sales0 does it:
  conservative, it fails safe. Narrow it (e.g. to the first segment or known captcha paths) only if a real target
  trips it.
- **Unicode in echoed URLs** (accepted limit): for a decoded Unicode profile or company input, the output URLs
  built from the goto string (`search_url`/`activity_url`, `company_url`, `profile_url`) show the Unicode form,
  not the percent-encoded one Chromium sends. A path-safe goto `encode: "path"` mode, or taking the URL from
  `page.url`, would fix it.
