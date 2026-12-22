# Local runner: browser jobs on a person's own machine

Some sites cannot be scraped or acted on from GCP: datacenter IPs are blocked, or the action needs a real person's
logged-in session (LinkedIn for sales0, posting to LinkedIn and X for content0). The **local runner** is a program on
a person's machine that pairs with scraper0, takes browser jobs from it, runs them in a local Chrome, and returns the
results. Callers (sales0, content0, hashtaglocal) keep calling `/v2/sites/…` ([api-v2.md](api-v2.md)); they never talk
to the machine.

Phases and build slices: [roadmap.md](roadmap.md). AI use (none on the run path): [agent.md](agent.md).
This file is the contract for **Phase 1** (transport + local render) and the design the later phases extend. Every
choice the intake did not make is listed once under [Assumptions](#assumptions) and referred to as (A1), (A2) ….

## The rules

1. **Same structure.** A local action is an ordinary site → action → version (draft → admin-locked) → job. Only
   *where the browser runs* differs. An action runs locally only when it cannot run from the cloud; everything else
   stays on Cloud Run.
2. **Zero tokens on the run path.** A locked local action runs on the runner with no LLM call, and the agent has no
   AI client and no AI key. AI appears only in learn/repair (Phase 4), on the server, through router0.
3. **The session never leaves the machine.** The runner owns a dedicated Chrome profile. Cookies, passwords and
   storage state are never sent to scraper0. Credential headers of captured calls are dropped on the runner
   (`core/render.py` `clean_headers`), and `Set-Cookie` is dropped from captured response headers.
4. **Runner-initiated transport.** The runner calls scraper0 over HTTPS; scraper0 never calls the runner. Nothing
   runs on Cloud Run between requests, and no request holds a DB connection while it waits.
5. **One tenant, one person.** A runner token is scoped to one tenant and the person who paired it. A caller names
   the person (`run_as`), and only that person's runner can claim the job.
6. **Fail fast.** No runner, runner offline, runner busy or (Phase 2) logged out → a machine-readable error at once.
   Nothing queues past the claim window except what [Queuing](#queuing) names.

## Concepts added

| Concept | Meaning |
|---|---|
| **Runner** | One installed agent: a row in `runners`, owned by (tenant, person). At most one live (pending or paired, not revoked) runner per person per tenant (A3). |
| **Pairing code** | A one-time code shown in `/app/runners`; `scraper0 agent pair <code>` trades it for the runner token. |
| **Runner token** | `s0r_…` bearer secret held by the agent; scraper0 stores only its SHA-256 (`runners.token_hash`), like API keys (A11). Revocable. Never logged. |
| **`run_on`** | Where an action's browser work happens: `cloud` (default) or `local`. A column on `site_actions`. |
| **`run_as`** | The person a local call acts as: their sign-in email. A top-level field of a `/v2` read or write body. |
| **Local job** | A job (`jobs` row, existing kinds) with `runner_user_id` set. It is never dispatched to a Cloud Run worker or Cloud Tasks; the named person's runner claims it (A2). |
| **Render action** | `implementation: "render"`: a lookup that renders one URL of its site on the runner and returns the page and the calls it made. The Phase 1 job type; no site-specific logic. |

## How a local call runs

```
caller ── POST /v2/sites/{site}/actions/{name}/read {"input", "run_as"} ──▶ scraper0-api
   1. the action is locked and run_on = local; the input is valid          (else 404 / 422, nothing queued)
   2. run_as → a paired runner of that person in the caller's tenant       (else 404 runner_not_found)
   3. the runner was seen within the online window                         (else 503 runner_offline; no job)
   4. a job is queued with runner_user_id + claim_deadline_at (now + 20 s); the request waits (short DB polls)
runner ── POST /v1/runner/claim (every 3 s) ──▶ atomic claim → the job payload
   5. the runner renders in its Chrome profile, POSTs progress/heartbeat every ≤ 10 s
   6. POST /v1/runner/jobs/{id}/complete {result}  or  …/fail {error}
caller ◀── 200 {"output": …}  |  202 {"job_id"} (timeout_s passed; GET /v1/jobs/{id})  |  503 / 422 with a code
```

Timing (settings, `SCRAPER0_RUNNER_*`, owned by `config.py`):

| Setting | Default | Meaning |
|---|---|---|
| `runner_online_window_s` | 45 | A paired, unrevoked runner is **online** when `last_seen_at` is within this window. |
| `runner_claim_timeout_s` | 20 | A queued local job not claimed within this time fails (`runner_offline` or `runner_busy`). |
| `runner_lost_s` | 60 | A running local job with no heartbeat for this long fails (`runner_lost`). |
| `runner_pairing_ttl_s` | 600 | Lifetime of a pairing code. |

`last_seen_at` is written by every authenticated runner call except `GET /v1/runner/me`, at most once per 10 s.

Who enforces the deadlines, given that Cloud Run has CPU only inside a request:
- the waiting `/v2` request (`runners.wait_local`), on each of its polls;
- the claim query, which never hands out a job past its `claim_deadline_at`;
- `/internal/tick` (`runners.sweep()`), for jobs whose caller went away.

Each is one conditional `UPDATE … WHERE status = …`, so a job reaches exactly one final state.

## Data model (migration `0005_local_runners`, revises `0004`)

New table `runners`:

| Column | Type | Notes |
|---|---|---|
| `id` | String(32) PK | `new_id()` |
| `tenant_id` | String(32) FK `tenants.id` ON DELETE CASCADE, indexed | |
| `user_id` | String(32) FK `users.id` ON DELETE CASCADE, indexed | the person who paired it; the `run_as` account |
| `name` | String(100) | machine label, e.g. "Sai's MacBook"; default "Local runner" |
| `pairing_code_hash` | String(64), nullable, unique | SHA-256 of the normalised code; set to NULL when used |
| `pairing_expires_at` | TS, nullable | |
| `token_hash` | String(64), nullable, unique | SHA-256 of the runner token; NULL until paired |
| `token_prefix` | String(16), nullable | first 10 characters, shown in the UI |
| `platform` | String(64), default `""` | e.g. `macOS-15.5-arm64`, sent by the agent |
| `agent_version` | String(32), default `""` | |
| `sessions` | JSON, default `{}` | Phase 2: per-site sign-in state. Always `{}` in Phase 1. |
| `created_at` | TS | |
| `paired_at`, `last_seen_at`, `revoked_at` | TS, nullable | |

"One live runner per person per tenant" is enforced in `services/runners.py` inside the creating transaction, not by
a constraint (a partial unique index would differ between SQLite and Postgres).

Derived `status`: `revoked` (`revoked_at` set) → `pending` (no token, code not expired) → `expired` (no token, code
expired) → `online` (`last_seen_at` within the window) → `offline`.

New columns on `jobs` (all nullable; existing rows and cloud jobs keep NULL):

| Column | Type | Notes |
|---|---|---|
| `runner_user_id` | String(32) | set = a local job for this person's runner |
| `runner_id` | String(32) | the runner that claimed it |
| `claim_deadline_at` | TS | |
| `error_code` | String(64) | machine-readable failure reason (below) |

Index `ix_jobs_runner_queue` on (`runner_user_id`, `status`).

New column on `site_actions`: `run_on` String(8) NOT NULL, default and server default `cloud` (`cloud` | `local`).

`site_actions.implementation` gains the value `render` (the column already fits it). No change to `action_versions`,
`write_records`, `items` or `sites` in Phase 1.

The migration uses `op.batch_alter_table` for the added columns (SQLite), has a working `downgrade`, and
`uv run alembic check` reports no drift against `db/models.py`.

## Marking an action local, and the render action (Phase 1)

In Phase 1 the only local action is a **render action**, and creating one is what marks it local (A8, A9):

```
POST /v2/sites/{site_id}/actions  (tenant admin)
     {"name": "render_page", "implementation": "render"}
     → 201 {"data": Action}     kind "read", mode "lookup", entity "page", implementation "render",
                                run_on "local", status "draft"; version 1 (draft) is created with it
     | 409 action_exists | 422 invalid_input ("kind", if sent, must be "read"; "run_on", if sent, must be "local")
```

- Version 1's `implementation_snapshot` is
  `{"implementation": "render", "render": {"timeout_s": 75, "block_resources": true}}`; its `preview` is `null`.
- It is locked with the existing `POST …/versions/1/lock` (a render version needs no preview). Until then calls
  answer 404 `action_not_available`, as for any action.
- `input_schema` = `{"type": "object", "properties": {"url": {"type": "string", "format": "uri",
  "description": "a page on this site"}}, "required": ["url"]}`; `output_schema` describes `RenderWire` (below).
- Learn, repair, refresh, `POST …/versions` and schedules answer 422 for it through the existing mode and
  implementation checks.
- Recipe export/import (`services/recipe_export.py`) carries it as
  `{"implementation": "render", "render": {…}}` and restores `run_on: "local"`.

`Action`, the action entries of `SiteSummary`, and `Contract` gain `"run_on": "cloud" | "local"`. A local action's
contract `curl` body includes `"run_as": "<member email>"`.

## Calling a local action (`/v2`, backward compatible)

```
POST /v2/sites/{site_id}/actions/{name}/read
{"input": {"url": "https://example.com/"}, "run_as": "asha@smalltech.in", "timeout_s": 60}
→ 200 {"data": {"site_id", "action", "version", "output": RenderWire, "job_id", "run_as"}}
→ 202 {"data": {"job_id"}}                      // timeout_s passed while the runner works; GET /v1/jobs/{id}
→ 404 {"error": {"code": "runner_not_found", "message"}}
→ 503 {"error": {"code": "runner_offline" | "runner_busy" | "runner_lost", "message", "job_id"?}}
→ 422 {"error": {"code": "action_failed", "message", "reason": "<runner error code>", "job_id"}}
→ 422 invalid_input | 404 site_not_onboarded | 404 action_not_available     (as today)
```

- **`run_as`** (string, an email; compared lower-cased) names the person whose runner runs the job (A3, A4):
  - on a `cloud` action it is ignored (only its type is checked), so existing calls and callers are unchanged;
  - on a `local` action called with an API key it is required: missing → 422 `invalid_input`;
  - on a `local` action called from the dashboard (session) it defaults to the signed-in person.
- **`input.url`** must be an `http(s)` URL whose `site_id` (`sites.site_id_of`) equals the action's site; otherwise
  422 `invalid_input`, before anything is queued. The server does no DNS check here: see [SSRF](#ssrf).
- **`timeout_s`**: default 60, max 300, as for lookups.
- The job is a `site_lookup` job of the caller's tenant with input
  `{"site_id", "action", "version", "data": {"url"}, "run_as": "<email>", "local": {"type": "render",
  "options": {"timeout_s": 75, "block_resources": true}}}`, `runner_user_id` set, and
  `claim_deadline_at = now + runner_claim_timeout_s`. It is **not** dispatched.
- Result: `job.result = {"data": RenderWire, "runner": {"runner_id", "agent_version", "duration_ms"}}`; the read
  returns `data` as `output`.
- Writes (`…/write`) on a local action: Phase 3. In Phase 1 no write action can be local.

```
RenderWire = {
  "html": str,                       // the rendered DOM (page.content())
  "final_url": str,
  "requests": [CapturedWire],        // every xhr/fetch the page made, any method or host; at most 60
  "opened": [],                      // always empty on the runner (click probing is learning-only)
  "dropped_responses": int           // response bodies left out for size (their "response" is null)
}
CapturedWire = {"method", "url", "headers": {…filtered…}, "body": str|null, "status": int, "content_type": str,
                "response": str|null, "secret_headers": [names dropped], "response_headers": {…filtered…}}
```

`RenderWire` is `core.render.RenderResult` on the wire: same fields and capture rules, minus `json_responses`
(rebuilt from `requests` by `agent.wire.from_wire` with `render.py`'s rule: GET, 200, JSON, same site, at most 40)
and minus `raw_secret_values` (never leaves the runner). Size caps (A16): `html` over 3 MB fails the job
(`result_too_large`); a captured body over 500 KB is sent as `null`; if the encoded result still exceeds 8 MB, the
largest bodies are set to `null` until it fits. The server refuses a `complete` body over 10 MB (413).

### Failure reasons

Every failed local job has `jobs.error_code` and a human `jobs.error`; `GET /v1/jobs/{id}` returns both
(`error_code` is `null` for other jobs). A failure reported by the runner also stores
`job.result = {"error": {"code", "message", "step", "evidence"}, "runner": {…}}`.

| `error_code` | Set by | When | `/v2` answer |
|---|---|---|---|
| `runner_not_found` | server, before queueing | `run_as` is not a member with a paired, unrevoked runner in this tenant | 404, no job |
| `runner_offline` | server | not seen within the online window at submit (no job); or queued and unclaimed at the deadline while offline | 503 |
| `runner_busy` | server | unclaimed at the deadline while the runner is online (it is running another job) | 503 |
| `runner_lost` | server | claimed, then no heartbeat for `runner_lost_s` | 503 |
| `runner_needs_login` | runner (Phase 2) | the site's session in the profile is logged out | 503 |
| `url_blocked` | runner | the URL (or the page it redirected to) failed the runner's SSRF guard | 422 `action_failed`, `reason` |
| `render_failed` | runner | navigation failed (DNS, TLS, `chrome-error://`), or the page closed | 422 |
| `job_timeout` | runner | the job passed its `deadline_s` | 422 |
| `browser_unavailable` | runner | Chrome could not start or the profile is locked by another process | 422 |
| `result_too_large` | runner | over the size caps | 422 |
| `unsupported_job` | runner | this agent version does not know the job `type` | 422 |
| `invalid_result` | server | `complete` sent a result of the wrong shape | 422 |
| `cancelled` | runner | the job's cancel flag was seen; the job ends `cancelled`, not `failed` | 422 |

## Runner protocol v1 (agent ⇄ scraper0)

All under `/v1/runner/`, so the dashboard origin (`https://scraper0.smalltech.in`) already proxies them and no
infrastructure changes (A25). JSON bodies; errors in the usual `{"error": {"code", "message"}}` shape. Except
`pair`, every call sends `Authorization: Bearer s0r_…`. These endpoints never read the session cookie and need no
CSRF header.

Auth failures: 401 `invalid_runner_token` (unknown token); 401 `runner_revoked` (revoked, or the person is no
longer a member of the tenant); 403 `tenant_suspended`; 426 `agent_upgrade_required` when the body's `protocol` is
lower than the server's minimum (1). On 401 or 426 the agent stops and says why.

```
POST /v1/runner/pair                    (no auth; rate-limited 10 attempts / 10 min per client IP → 429 rate_limited)
     {"code": "K7M2Q-9XPTD", "name": "Asha's MacBook", "platform": "macOS-15.5-arm64",
      "agent_version": "0.1.0", "protocol": 1}
     → 201 {"data": {"runner_id", "token": "s0r_…", "name",
                     "tenant": {"id", "slug", "name"}, "account": {"email", "name"},
                     "settings": Settings}}
     | 404 pairing_code_invalid        (unknown, already used, expired or revoked: one answer for all)
     The token is returned once. The code is cleared; the runner is paired (offline until its first claim).

GET  /v1/runner/me                      → {"data": {"runner_id", "name", "status", "tenant", "account",
                                                    "settings": Settings, "server_time"}}
     Does not count as "seen".

DELETE /v1/runner/me                    → 204   the runner revokes itself (`scraper0 agent unpair`)

POST /v1/runner/claim
     {"wait_s": 0, "agent_version": "0.1.0", "protocol": 1}
     → 200 {"data": {"job": RunnerJob | null}}
     Marks the runner seen. Claims the oldest job with tenant_id = the runner's tenant, runner_user_id = its
     person, status = queued and claim_deadline_at > now, by one atomic UPDATE (status → running, runner_id,
     started_at, heartbeat_at, attempts + 1), only if this runner has no running job (one job at a time).
     wait_s (0–25, default 0): with nothing to claim, the handler re-checks about once a second for up to
     wait_s. Each check is its own short DB session; none is held while sleeping.

POST /v1/runner/jobs/{job_id}/progress
     {"message": "rendering https://example.com/", "data": {"pages": 1}}       // both optional
     → 200 {"data": {"cancel": bool}}
     Always sets jobs.heartbeat_at. With a message it also writes a `progress` job event and jobs.progress
     (the same data GET /v1/jobs/{id}/events streams). `cancel` is jobs.cancel_requested.

POST /v1/runner/jobs/{job_id}/complete
     {"result": {…}, "duration_ms": 4210}
     → 200 {"data": {"status": "succeeded"}}   | 422 invalid_result (the job is failed with that code) | 413

POST /v1/runner/jobs/{job_id}/fail
     {"error": {"code": "render_failed", "message": "…", "step": "goto"|null,
                "evidence": {"url": "…", "title": "…"}|null}, "duration_ms": 30100}
     → 200 {"data": {"status": "failed" | "cancelled"}}

The three job calls answer 404 not_found when the job is not this runner's, and 409 job_not_running when it
already ended (the agent drops its result and goes back to polling).

Settings  = {"poll_interval_s": 3, "heartbeat_interval_s": 10, "online_window_s": 45, "protocol": 1}
RunnerJob = {"id", "kind": "site_lookup", "type": "render", "site_id", "action", "version",
             "input": {"url": "…"}, "options": {"timeout_s": 75, "block_resources": true}, "deadline_s": 120}
            // type/options = job.input.local; input = job.input.data. No credentials are ever in a RunnerJob.
```

- `complete` and `fail` finish the job with `UPDATE … WHERE id AND runner_id AND status = 'running'`, add the
  `done` job event, and set `finished_at` and the final `progress.message`, as `jobs/runner.py` does for cloud jobs.
- `fail` with code `cancelled` on a job whose cancel flag is set ends it `cancelled`.
- `error.message` ≤ 500 characters, `error.code` ≤ 64 (`[a-z0-9_]`), `evidence` ≤ 256 KB of JSON; longer values
  are cut, never rejected: a failure report must always land.
- `jobs/runner.py` `run_job` adds `runner_user_id IS NULL` to its claim, so a Cloud Run worker can never run a
  local job; `job_public` adds `error_code`.
- **Transport choice (A1).** By default the agent polls `claim` with `wait_s: 0` every `poll_interval_s` (3 s).
  A held long-poll would keep one request in flight for as long as any runner is online, which bills the Cloud Run
  instance continuously and keeps it from scaling to zero; short polls cost a few milliseconds each. `wait_s` up to
  25 exists for `scraper0 agent run --long-poll` and for tests; it stays under the dashboard proxy's 30 s limit.
- **Logging.** The access log skips `POST /v1/runner/claim` (one line every 3 s per runner otherwise). The handlers
  log `runner_paired`, `runner_revoked`, `runner_claimed` (job, runner, queued_ms), `runner_job_done` (job, runner,
  status, error_code, duration_ms, result_bytes) and `local_call_refused` (site, action, code). A token, a pairing
  code or page content is never logged.

## Dashboard API (session; tenant from `X-Tenant`)

```
GET    /v1/runners                      → {"data": [Runner]}      every unrevoked runner of the tenant; any member
POST   /v1/runners                      {"name"?: "Asha's MacBook"}
       → 201 {"data": {"runner": Runner, "pairing_code": "K7M2Q-9XPTD", "expires_at": "…"}}
       The signed-in person's own runner. If they have a pending or expired one, it is reused with a new code.
       | 409 runner_exists (they already have a paired runner here: revoke it first)
       | 403 forbidden (API keys cannot pair: a runner belongs to a person) | 403 read_only (Zer0 viewer)
DELETE /v1/runners/{id}                 → 204   revoke: the owner, a tenant admin or a platform admin
       | 404 not_found (another tenant's, or unknown) | 403 forbidden

Runner = {id, name, account: {user_id, email, name}, mine: bool,
          status: "pending" | "expired" | "online" | "offline", busy: bool,
          platform, agent_version, token_prefix, created_at, paired_at, last_seen_at,
          sessions: {}}        // Phase 2 fills sessions; {} in Phase 1
```

- Pairing code: 10 characters from `ABCDEFGHJKLMNPQRSTUVWXYZ23456789`, shown as `XXXXX-XXXXX`; the server
  compares it upper-cased with the dash removed; single use; valid `runner_pairing_ttl_s` (A12).
- Revoking takes effect on the runner's next call (401 `runner_revoked`); a job it was running fails as
  `runner_lost`.
- `busy` = the runner has a job in status `running`.
- Operators and the smoke test can create a pairing without the dashboard (sign-in needs Zer0):
  `scraper0 create-runner-pairing <tenant_slug> <email> [--name NAME]` prints the code; it adds the person as a
  `member` only when they have no membership in that tenant (A18).

## The agent (`scraper0 agent …`)

The agent is part of this package (`src/scraper0/agent/`), started from the existing entry point (A14). The `agent`
commands return before `cli.py` reaches `migrate()`: they never open a database, and need no `SCRAPER0_*` server
settings.

```
scraper0 agent pair <code> [--server URL] [--name NAME]
scraper0 agent run [--browser auto|chrome|chromium] [--headless] [--allow-host HOST:PORT]… [--long-poll] [--once]
scraper0 agent status
scraper0 agent unpair
scraper0 agent demo-page [--port 8765]
(every agent command also takes --home DIR)
```

| Command | Behaviour |
|---|---|
| `pair` | Calls `POST /v1/runner/pair`, writes `config.json`, prints the tenant and account it is paired as. `--server` defaults to `$SCRAPER0_AGENT_SERVER`, else `https://scraper0.smalltech.in`. `--name` defaults to the host name. A plain-`http` server is refused unless its host is `localhost` or `127.0.0.1`. Refuses to overwrite an existing pairing (`unpair` first). Exit 0, or 1 with the server's message. |
| `run` | Starts the browser on the dedicated profile, then loops: claim → run → complete/fail. Prints one line per event to stderr (`agent_started`, `agent_claimed`, `agent_job_done` with url, html_chars, calls, ms, error_code). Ctrl-C finishes cleanly. `--once` exits after one job. Exit 1 not paired; 2 token rejected (401/426); 3 browser unavailable. Network errors are retried with backoff (1 s → 30 s), never fatal. |
| `status` | Prints server, runner name, tenant, account, and the server's view (`GET /v1/runner/me`). Exit 0 paired and accepted; 1 not paired; 2 rejected or unreachable. |
| `unpair` | `DELETE /v1/runner/me` (best effort), then deletes `config.json`. The Chrome profile is kept. |
| `demo-page` | Serves a harmless test page on `127.0.0.1:<port>`: an HTML page containing the text `scraper0 local runner demo` whose script fetches `/data.json` (`{"hello": "runner"}`) and writes it into the DOM. For testing only. |

On disk, under `~/.scraper0/agent/` (override: `--home` or `$SCRAPER0_AGENT_HOME`):

| Path | Mode | Content |
|---|---|---|
| the directory | `0700` | |
| `config.json` | `0600` | `{"server_url", "runner_id", "token", "name", "tenant": {"id", "slug", "name"}, "account": {"email", "name"}, "paired_at"}`; written to a temp file and renamed |
| `chrome-profile/` | `0700` | the dedicated Chrome user-data directory |

The agent refuses to start when `config.json` is readable by group or others (it says how to `chmod 600`). The token
is in this file in clear, like `~/.aws/credentials`; an OS keychain is a later option (A11).

**Browser (A15).** Playwright `launch_persistent_context(chrome-profile, channel="chrome", headless=False)`:
the person's installed Google Chrome, with a visible window, and the machine's own locale and timezone. `auto` falls
back to Playwright's Chromium when Chrome is not installed (`uv run playwright install chromium`). `--headless` is
for tests and servers. The profile is used only by the runner: it is not the person's everyday Chrome profile. One
job runs at a time. If the person closes the window, the next job reopens it.

**Rendering.** The agent calls `core.render.render_in_context(ctx, url, allowed, block_resources)`, the body of
`Renderer._render_one` extracted so that cloud and local renders share one implementation (the cloud path's
behaviour is unchanged). It opens a new tab in the persistent context, blocks images, media and fonts when
`block_resources`, records every xhr/fetch with filtered headers, waits for network idle (30 s) then scrolls once,
returns `RenderResult`, and closes the tab. A heartbeat thread posts `progress` every `heartbeat_interval_s`; when
it reads `cancel: true` the main loop stops at its next checkpoint and reports `cancelled`.

**Agent modules** (the interface the end-to-end test builds on):

```python
# scraper0/agent/client.py
class AgentClient:
    def __init__(self, server_url: str, token: str | None = None, http: httpx.Client | None = None): ...
        # with `http` given (tests: a Starlette TestClient), requests use path-only URLs on that client
    def pair(self, code: str, name: str, platform: str, agent_version: str) -> dict      # → data
    def me(self) -> dict
    def claim(self, wait_s: float = 0) -> dict | None                                     # → RunnerJob | None
    def progress(self, job_id: str, message: str | None = None, data: dict | None = None) -> bool   # → cancel
    def complete(self, job_id: str, result: dict, duration_ms: int) -> None
    def fail(self, job_id: str, code: str, message: str, step: str | None = None,
             evidence: dict | None = None, duration_ms: int = 0) -> None
    def unpair(self) -> None
class AgentAuthError(Exception): ...     # 401 / 426: stop
class JobGone(Exception): ...            # 404 / 409 on a job call: drop the job

# scraper0/agent/browser.py
class RenderError(Exception):            # .code (a runner error code above), .message, .evidence
class LocalBrowser:
    def __init__(self, profile_dir, browser: str = "auto", headless: bool = False, allow_hosts: tuple[str, ...] = (),
                 allow=None): ...        # allow: the SSRF predicate, default core.fetch.is_public_url
    def start(self) -> None
    def render(self, url: str, timeout_s: float = 75, block_resources: bool = True) -> RenderResult
    def close(self) -> None

# scraper0/agent/wire.py
def to_wire(r: RenderResult) -> dict         # RenderWire, caps applied; raises RenderError("result_too_large")
def from_wire(d: dict) -> RenderResult

# scraper0/agent/loop.py
def run_once(client: AgentClient, browser, wait_s: float = 0) -> str | None    # the job id handled, or None
def run_forever(client, browser, poll_s: float = 3.0, long_poll: bool = False, once: bool = False,
                stop: threading.Event | None = None) -> None
```

`run_once` accepts any object with `render(url, timeout_s, block_resources) -> RenderResult` as the browser, so tests
pass a fake.

## SSRF

A URL rendered on a person's machine runs inside their network: their router, printers, `localhost` services and
VPN-only hosts are reachable from there. The guard therefore moves to the runner (A10):

- **Server, at call time:** the URL must be `http(s)` and on the action's own site (same `site_id`). No DNS lookup:
  the server's view of a name is not the runner's.
- **Runner, authoritative:** `core.fetch.is_public_url` is applied, with DNS resolved on the person's machine, to the
  top-level URL and, through the route handler, to every request the page makes, including redirects. A blocked
  top-level URL fails the job with `url_blocked`; blocked sub-requests are aborted, as in `core/render.py`.
- **Development exemption:** `scraper0 agent run --allow-host 127.0.0.1:8765` (repeatable, exact `host:port`)
  lets that origin through, and prints a warning at start. It exists only on the runner's command line: nothing a
  server, a tenant admin or a job payload sends can widen the guard.

## `/app/runners` (dashboard)

A new "Local runners" page under the **Workspace** nav group.

Real in Phase 1:
- **Runner list** (refreshes every 5 s): name, account (email), status badge (`online` green, `offline` grey,
  `pending` amber "waiting for pairing", `expired`), `busy` badge, last seen, agent version, and **Revoke** (own
  runner, or any for a tenant admin) behind the existing confirm dialog. Rows of the signed-in person are marked
  "you".
- **Add local runner** (hidden when the person already has a paired runner here; read-only viewers do not see it):
  a modal with an optional name, then the pairing code in a copy field, the two commands
  (`scraper0 agent pair <code> --server <this origin>` and `scraper0 agent run`), a countdown to expiry, and a live
  state that polls the list every 2 s: "Waiting for pairing…" → "Paired" → "Online".
- **Test your runner** card: pick a locked local action (from `GET /v2/sites`, entries with `run_on: "local"` and
  status `locked`), a URL field pre-filled with the site's base URL, and **Render on my runner**. It calls the read
  with no `run_as` (the server defaults to the signed-in person) and shows the final URL, the page title, the HTML
  size, the number of captured calls with each call's method, URL and status, and the first 2,000 characters of the
  HTML. A failure shows the error code and message (`runner_offline`: "Start it with `scraper0 agent run`").
  When there is no local action yet, a tenant admin sees **Set up a test action**: a base-URL field (default
  `https://example.com`) that onboards the site, creates `render_page` (`implementation: "render"`) and locks
  version 1; an existing site or action is reused.

Labelled, non-functional stubs (each carries a "Coming soon" badge and is disabled):
- a **Site sign-ins** column: "Sign-in status per site (LinkedIn, X) will show here";
- a **Queue while offline** switch on the page header: "Scheduled refreshes will be able to wait for a runner";
- a **Failures and repair** card: "Failed runs with the step, the reason and a screenshot, and one-click repair".

The existing Sites pages are not changed in Phase 1: a render action appears there through the generic action view.

## Queuing

Default: nothing queues. A local job waits at most `runner_claim_timeout_s` (20 s) to be claimed.

Phase 4 adds queuing for exactly one case (A7): a `site_refresh` of a local **list** action started by a schedule
(`/v1/sources`) or by "Refresh now". Such a job may wait for the named runner until
`min(the schedule's interval, 6 hours)` (6 hours for "Refresh now"), then fails `runner_offline`. Reads of that list
action keep answering from the stored items meanwhile. Interactive reads, lookups and every write never queue: a
write that runs hours after it was asked for is a different action from the one the caller meant.

## Later phases (outline; details land in this file when each phase is specified)

- **Local action plans (Phase 2).** `core/action_plans.py` plans with `run_on: local` are sent in the `RunnerJob`
  (`type: "plan"`) and run by the same generic runner against the persistent profile, with no AI: a plan containing
  a `captcha` step cannot be local. A `session` step's `logged_in` check that fails reports `runner_needs_login`
  instead of logging in; `runners.sessions[site_id]` records it and `/app/runners` shows "needs login".
  `sites.run_on` (a default for a site's actions) and `PATCH` for both arrive here.
- **Writes (Phase 3).** Only an admin-locked write version runs. The commit rule crosses the wire: the runner posts
  `progress {"data": {"submit_started": true}}` and waits for its 200 before the commit click, so a crash or silence
  after it is `outcome_unknown` (existing `write_records` semantics). Failures carry the failed step, the reason,
  the page text the plan runner already quotes, a screenshot and a DOM excerpt.
- **Learn and repair (Phase 4).** [agent.md](agent.md).

## Security notes

- A runner token grants: claim that person's jobs in that tenant, and report on them. Nothing else in the API
  accepts it.
- What a runner returns is tenant data, like any job result: it is visible to the tenant's members through
  `GET /v1/jobs/{id}` and to the caller of the `/v2` read. A person pairing a runner lets their workspace read pages
  as them; the pairing modal says so.
- A tenant admin can make a person's Chrome open pages of onboarded sites only (same-site rule), and only public
  addresses (runner guard).
- Tokens and pairing codes are generated with `core.crypto.token`, compared by hash, and never written to logs,
  job input, job events or error text.

## Assumptions

> **Assumed (A1):** The agent short-polls `POST /v1/runner/claim` every 3 s by default; long-poll (`wait_s` ≤ 25) is optional. A held long-poll would keep a Cloud Run request in flight (and billed) whenever any runner is online, and the dashboard proxy cuts requests at 30 s.

> **Assumed (A2):** A local job is claimed directly by the runner and never runs in a Cloud Run worker or Cloud Tasks; any server-side post-processing happens inside the runner's `complete` request.

> **Assumed (A3):** At most one live runner per person per tenant, and the "account" a caller names is that person's sign-in email (`run_as`). A person who needs a second LinkedIn/X identity is out of scope.

> **Assumed (A4):** `run_as` is ignored on cloud actions, defaults to the signed-in person for dashboard calls, and is required (422 `invalid_input`) for API-key calls to a local action.

> **Assumed (A5):** HTTP statuses: `runner_not_found` is 404; `runner_offline`, `runner_busy`, `runner_lost` (and later `runner_needs_login`) are 503; any other runner-side failure is the existing 422 `action_failed` with an added `reason`.

> **Assumed (A6):** Fail-fast numbers: online = seen within 45 s; a call to an offline runner is refused at once with no job; a queued job must be claimed within 20 s; a running job with no heartbeat for 60 s is `runner_lost`.

> **Assumed (A7):** Queue policy: in Phases 1–3 nothing queues beyond the 20 s claim window. From Phase 4 only a `site_refresh` of a local list action started by a schedule or "Refresh now" may queue, until min(schedule interval, 6 h). Interactive reads, lookups and all writes never queue.

> **Assumed (A8):** In Phase 1 an action is marked local only by creating it as a render action (`site_actions.run_on = "local"`). The per-site default (`sites.run_on`), `PATCH`, and local plan actions arrive together in Phase 2, because until the runner can run plans a local flag on any other action could only fail.

> **Assumed (A9):** The Phase 1 test action is `implementation: "render"`: a lookup whose input URL must be on the action's own site. There is no cloud render action: returning raw pages from Cloud Run is not a need anyone raised.

> **Assumed (A10):** SSRF: the server checks only syntax and same-site; the runner applies `is_public_url` with its own DNS to the URL and every sub-request. The only exemption is the runner's own `--allow-host HOST:PORT` flag.

> **Assumed (A11):** The runner token is stored as a SHA-256 hash (like API keys), not Fernet-encrypted, because the server never needs to read it back. On the machine it sits in a `0600` file, not the OS keychain.

> **Assumed (A12):** Pairing code: 10 characters, valid 10 minutes, single use; pairing attempts are limited to 10 per 10 minutes per client IP.

> **Assumed (A13):** Any tenant member (not a read-only viewer) can pair their own runner; every member sees the tenant's runners; the owner or a tenant admin revokes. As for all shared actions today, any tenant admin can create and lock a render action.

> **Assumed (A14):** The agent ships inside this Python package and is run from a checkout (`uv run scraper0 agent …`) or `uv tool install`; macOS and Linux are supported, Windows is best effort. A slim installer or tray app comes later.

> **Assumed (A15):** The runner drives the installed Google Chrome (Playwright channel `chrome`) with a visible window, falls back to Playwright's Chromium, and runs one job at a time.

> **Assumed (A16):** Result caps: 3 MB of HTML, 500 KB per captured body, 8 MB per result, 10 MB hard limit on the server. Results live in `jobs.result` like every job result; no object storage is added.

> **Assumed (A17):** Failure evidence in Phase 1 is text only (URL and page title). Screenshots and DOM excerpts arrive in Phase 3, stored in the database with size caps and the 14-day event retention; a bucket would be an infra change and is deferred.

> **Assumed (A18):** A server-side command `scraper0 create-runner-pairing <tenant_slug> <email>` exists for operators and for the live smoke test, because dashboard sign-in needs Zer0.

> **Assumed (A19):** No frontend test framework is added. The UI is gated by lint, type-check and production build, and by the human test; the journey is tested automatically at the API and agent level.

> **Assumed (A20):** The Postgres gate uses a throwaway `postgres:16` container on port 55432 (the URL already in NOTES.md).

> **Assumed (A21):** Runner endpoints live under `/v1/runner/` and are reached through the dashboard origin's existing `/v1` proxy, so Phase 1 needs no new cloud resource and no deploy change.

> **Assumed (A22):** The access log skips `POST /v1/runner/claim`; claims that hand out a job are logged by the handler.

> **Assumed (A23):** Protocol versioning: the agent sends `protocol: 1`; a server that needs a newer one answers 426 `agent_upgrade_required`, and an agent that meets an unknown job `type` fails it with `unsupported_job`.
