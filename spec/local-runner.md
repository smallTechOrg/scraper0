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
   (`core/render.py` `clean_headers`), and `Set-Cookie` and credential-looking headers are dropped from captured
   response headers. Bodies, URLs and page HTML are not filtered: see the open decision (A30).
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

`last_seen_at` is written by every authenticated runner call except `GET /v1/runner/me`, at most once per
`min(10 s, runner_online_window_s / 3)`, so a shortened window (tests, demos) still sees the runner in time (A27).

Supported values of `runner_online_window_s` (A34): the default agent polls every 3 s when idle and heartbeats
every 10 s while a job runs, and neither interval follows the window. Below about 3 s an idle short-polling runner
flaps between online and offline; an idle short-polling runner needs at least 10 s; a deployment should not go
below 30 s, because a runner that is working is seen only once per heartbeat. Shorter windows are for tests and
the smoke, which run the agent with `--long-poll` (the held claim re-checks, and marks the runner seen, about once
a second). These minimums are guidance, not validation: `config.py` accepts any value of 1 or more for each of the
four settings.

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
  implementation checks. Refresh follows the usual order: a render action with no locked version answers 404
  `action_not_available`, a locked one 422 (A28).
- `"run_on": "local"` on a create without `"implementation": "render"` answers 422 `invalid_input`: in Phase 1
  only a render action can be local (A8, A28).
- Recipe export/import (`services/recipe_export.py`) carries it as
  `{"implementation": "render", "render": {…}}` and restores `run_on: "local"`. Import validates `render` strictly
  (`sites.render_options`: `timeout_s` a number from 1 to 300, `block_resources` a boolean; anything else is 422
  `invalid_input`) and gives the imported version the same `{"imported": {"version", "locked_by"}}` preview as
  every imported version (A28).

`Action`, every action entry of `SiteSummary` (cloud ones too), and `Contract` carry
`"run_on": "cloud" | "local"`. A local action's contract `curl` body includes `"run_as": "<member email>"`.

## Calling a local action (`/v2`, backward compatible)

```
POST /v2/sites/{site_id}/actions/{name}/read
{"input": {"url": "https://example.com/"}, "run_as": "asha@smalltech.in", "timeout_s": 60}
→ 200 {"data": {"site_id", "action", "version", "output": RenderWire, "job_id", "run_as"}}
→ 202 {"data": {"job_id"}}                      // timeout_s passed while the runner works; GET /v1/jobs/{id}
→ 404 {"error": {"code": "runner_not_found", "message"}}
→ 503 {"error": {"code": "runner_offline" | "runner_busy" | "runner_lost", "message", "job_id"?}}
→ 422 {"error": {"code": "action_failed", "message", "reason": "<runner error code>", "job_id"}}
→ 422 {"error": {"code": "action_failed", "message", "reason": "invalid_render_options"}}     // no job
→ 422 invalid_input | 404 site_not_onboarded | 404 action_not_available     (as today)
```

- **`run_as`** (string, an email; trimmed and compared lower-cased) names the person whose runner runs the job
  (A3, A4):
  - on a `cloud` action it is ignored (only its type is checked), so existing calls and callers are unchanged;
  - on a `local` action called with an API key it is required: missing or blank → 422 `invalid_input`;
  - on a `local` action called from the dashboard (session) it defaults to the signed-in person (a blank value
    counts as missing).
- **`auth`** on a local read → 422 `invalid_input`: credentials are never forwarded to a runner, which uses its own
  browser profile (A28).
- **`input.url`** must be a page of the action's own site, by the [same-site rule](#the-same-site-rule) below.
  Every rejection is 422 `invalid_input`, before anything is queued. What is queued in the job input's `data.url`
  is the canonical URL the rule rebuilds, not the caller's string.
- **Render options** come from the locked version's snapshot (`render`). A locked snapshot whose options are not
  valid is never run with defaults: 422 `action_failed`, `reason: "invalid_render_options"`, no job.
- **`timeout_s`**: default 60, max 300, as for lookups.
- The job is a `site_lookup` job of the caller's tenant with input
  `{"site_id", "action", "version", "data": {"url"}, "run_as": "<email>", "local": {"type": "render",
  "options": {"timeout_s": 75, "block_resources": true}}}`, `runner_user_id` set, and
  `claim_deadline_at = now + runner_claim_timeout_s`. It is **not** dispatched.
- Result: `job.result = {"data": RenderWire, "runner": {"runner_id", "agent_version", "duration_ms"}}`; the read
  returns `data` as `output`.
- Writes (`…/write`) on a local action: Phase 3. In Phase 1 no write action can be local.

### The same-site rule

This rule is the only thing that keeps a caller from opening other sites in a person's signed-in browser, so it is
strict and is compared against the site's `base_url`, never against the lossy `site_id` (which drops the scheme,
folds `www.` and turns dots into dashes). Implemented by `sites.strict_url` and `sites.same_site_url`, called from
`site_calls._local_url` (A24).

1. **Text.** `input.url` is a string of at most 8192 characters, valid UTF-8 with no lone surrogate.
2. **Strict syntax.** `http` or `https` only; no backslash, whitespace or control character anywhere; no userinfo
   (`user:pass@`); no IPv6 literal; a port, when written, is 1–65535 in ASCII digits. The host is lower-cased and
   IDNA-normalised.
3. **Host.** Equal to the `base_url` host after dropping one leading `www.` on each side, and only when what
   remains still contains a dot (`www.com` is not `com`). No other subdomain is the same site.
4. **Scheme and port.**
   - `base_url` written with a port: the URL's scheme and port (its scheme's default when not written) must both
     equal the `base_url`'s.
   - `base_url` without a port: the URL must be on the default port of its own scheme, and its scheme must equal
     the `base_url`'s, except that `https` is always accepted for an `http` site. Upgrade allowed, downgrade never:
     an `http` URL of an `https` site would send the profile's non-`Secure` cookies in clear text.
5. **Canonical form.** The URL is rebuilt as `scheme://host[:port]/path[?query]` (default port left out, fragment
   dropped). That string is what is queued and what the runner opens.
6. The server does no DNS lookup: its view of a name is not the runner's. See [SSRF](#ssrf).

Why strict syntax and a rebuilt URL: Python's URL parser and a browser's (WHATWG) read some strings differently.
`https://evil.org\@example.com/` has host `example.com` for Python (everything before `@` is userinfo) and host
`evil.org` for Chrome (a backslash is a path separator). A check done with one reading and a navigation done with
the other would open `evil.org` in the person's profile. Refusing every construct the two parsers disagree on, and
sending only the rebuilt form, leaves one reading.

`sites.parse_base_url` (onboarding) follows the same text rules (A35): a `base_url` over 8192 characters, with a
lone surrogate or with a port that is not a valid number is 422 `invalid_input`, and the site id drops a leading
`www.` by the same rule (`https://www.com` → `www-com`, not `com`).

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
and minus `raw_secret_values` (never leaves the runner). Size caps (A16), all measured in UTF-8 bytes: `html` over
3 MB fails the job (`result_too_large`); a captured body over 500 KB is sent as `null`; if the encoded result still
exceeds 8 MB, the largest bodies are set to `null` until it fits. The server refuses a `complete` body over 10 MB
(413 `payload_too_large`); the agent then fails the job as `result_too_large`.

What `to_wire` filters, whatever the browser layer handed over: request headers through `clean_headers` (a second
time), response headers through `clean_headers` plus every `Set-Cookie`, and `raw_secret_values`. It does **not**
filter request bodies, URLs, response bodies or the page HTML (A30).

### Failure reasons

Every failed local job has `jobs.error_code` and a human `jobs.error`; `GET /v1/jobs/{id}` returns both
(`error_code` is `null` for other jobs). A failure reported by the runner also stores
`job.result = {"error": {"code", "message", "step", "evidence"}, "runner": {…}}`.

| `error_code` | Set by | When | `/v2` answer |
|---|---|---|---|
| `runner_not_found` | server, before queueing | `run_as` is not a member with a paired, unrevoked runner in this tenant | 404, no job |
| `runner_offline` | server | not seen within the online window at submit (no job); or queued and unclaimed at the deadline while offline | 503 |
| `runner_busy` | server | unclaimed at the deadline while the runner still counts as online: it is running another job, or it was stopped less than the online window ago (A33) | 503 |
| `runner_lost` | server | claimed, then no heartbeat for `runner_lost_s` | 503 |
| `runner_needs_login` | runner (Phase 2) | the site's session in the profile is logged out | 503 |
| `url_blocked` | runner | the job URL failed the agent's own syntax check (before any DNS lookup or browser work) or the SSRF guard (before a tab is opened), or the page redirected to, or ended on, an address that is not public | 422 `action_failed`, `reason: "url_blocked"` |
| `off_site_redirect` | runner | the top-level navigation ended on another host or port than the job URL's; no HTML is returned | 422 `action_failed`, `reason: "off_site_redirect"` |
| `render_failed` | runner | navigation failed (DNS, TLS, `chrome-error://`), the page or the window closed, or the agent was stopped while the job ran | 422 |
| `job_timeout` | runner | the render passed its time limit; the agent kills the browser it started and opens a fresh one for the next job | 422 |
| `browser_unavailable` | runner | Chrome could not start or the profile is locked by another process | 422 |
| `result_too_large` | runner | over the size caps, or the server answered 413 to `complete` | 422 |
| `unsupported_job` | runner | this agent version does not know the job `type` | 422 |
| `invalid_result` | server | `complete` sent a result of the wrong shape | 422 |
| `cancelled` | runner | the agent saw the job's cancel flag. With the flag set on the server the job ends with status `cancelled`; a `fail` with this code on a job whose flag is not set ends it `failed` with `error_code = "cancelled"` | 422 |
| `invalid_render_options` | server, before queueing | the locked version's snapshot has invalid render options. Not a job `error_code`: it is only the `reason` of the 422 | 422 `action_failed`, `reason`, no job |

Every runner code in the table other than the `runner_*` ones reaches the caller the same way
(`site_calls`): 422 `action_failed` with `reason` = the job's `error_code` and the `job_id`.

What a runner failure carries in Phase 1 (A17):

| Code | `step` | `message` | `evidence` |
|---|---|---|---|
| `url_blocked` (syntax check) | `goto` | "the URL was refused before the browser opened it: {why}" | `{"url"}` |
| `url_blocked` (guard, or a redirect to a non-public address) | `goto` | names which | `{"url"}` |
| `url_blocked` (the page ended on a non-public address) | `goto` | | `{"url", "title"}` |
| `off_site_redirect` | `goto` | "the page left {host[:port]} and ended on {host[:port]}, which is another site; nothing of it was returned" | `{"url", "final_url"}` |
| `render_failed` | `goto` (`input` when the job has no `input.url`) | | `{"url"}`, or none |
| `job_timeout` | `render` | "the render did not finish within {n}s" | `{"url"}` |
| `result_too_large` | none | the size and the limit | `{"url", "title"}` (`url` is the final URL), or none after a 413 |
| `browser_unavailable`, `unsupported_job`, `cancelled` | none | | none |

`title` is the loaded page's `<title>` (at most 200 characters) and is left out when the page has none. `url` is
the job URL unless stated. No HTML, screenshot or captured call is ever in a failure.

Protocol-level codes the agent sees (never a job `error_code`): 413 `payload_too_large` on `complete` (body over
10 MB); 404 `not_found` and 409 `job_not_running` on the job calls; the auth codes below.

## Runner protocol v1 (agent ⇄ scraper0)

All under `/v1/runner/`, so the dashboard origin (`https://scraper0.smalltech.in`) already proxies them and no
infrastructure changes (A21). JSON bodies; errors in the usual `{"error": {"code", "message"}}` shape. Except
`pair`, every call sends `Authorization: Bearer s0r_…`. These endpoints never read the session cookie and need no
CSRF header.

Auth failures: 401 `invalid_runner_token` (unknown token); 401 `runner_revoked` (revoked, or the person is no
longer a member of the tenant and is not a platform admin); 403 `tenant_suspended`; 426 `agent_upgrade_required` when the body's `protocol` is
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
     Always sets jobs.heartbeat_at. With a message, or with `data` holding at least one scalar value, it also
     writes a `progress` job event and jobs.progress (the same data GET /v1/jobs/{id}/events streams); scalar
     `data` values are merged into jobs.progress. `cancel` is jobs.cancel_requested.

POST /v1/runner/jobs/{job_id}/complete
     {"result": {…}, "duration_ms": 4210}
     → 200 {"data": {"status": "succeeded"}}   | 422 invalid_result (the job is failed with that code)
     | 413 payload_too_large (body over 10 MB; the job stays running, and the agent reports result_too_large)
     The runner token is authenticated in full before any of the body is read: a caller without a live token
     gets its 401 and the server reads none of what it sent. The body is then read up to the cap and no further.

POST /v1/runner/jobs/{job_id}/fail
     {"error": {"code": "render_failed", "message": "…", "step": "goto"|null,
                "evidence": {"url": "…", "title"?: "…", "final_url"?: "…"}|null}, "duration_ms": 30100}
     → 200 {"data": {"status": "failed" | "cancelled"}}

The three job calls answer 404 not_found when the job is not this runner's (unknown, another runner's, or never
claimed: one answer for all), and 409 job_not_running when it already ended (the agent drops its result and goes
back to polling).

Settings  = {"poll_interval_s": 3, "heartbeat_interval_s": 10, "online_window_s": 45, "protocol": 1}
RunnerJob = {"id", "kind": "site_lookup", "type": "render", "site_id", "action", "version",
             "input": {"url": "…"}, "options": {"timeout_s": 75, "block_resources": true}, "deadline_s": 120}
            // type/options = job.input.local; input = job.input.data. No credentials are ever in a RunnerJob.
            // deadline_s = options.timeout_s + 45 (75 → 120): the render's own limit plus a margin for the upload.
```

- The pair rate limit is best effort (A32): it is counted in memory per server instance and keyed on the first
  `X-Forwarded-For` element, which the client supplies. The real control is the code: 50 bits, single use, valid
  10 minutes.

- `complete` and `fail` finish the job with `UPDATE … WHERE id AND runner_id AND status = 'running'`, add the
  `done` job event, and set `finished_at` and the final `progress.message`, as `jobs/runner.py` does for cloud jobs.
- `fail` with code `cancelled` on a job whose cancel flag is set ends it `cancelled` (`error` "cancelled by
  user"). The same code on a job whose flag is not set is stored like any failure: status `failed`,
  `error_code = "cancelled"`, and the answer is `{"status": "failed"}`. The server's flag decides the status, not
  the runner's word.
- `error.message` ≤ 500 characters, `error.code` ≤ 64 (`[a-z0-9_]`), `evidence` ≤ 256 KB of JSON; longer values
  are cut, never rejected: a failure report must always land.
- `jobs/runner.py` `run_job` adds `runner_user_id IS NULL` to its claim, so a Cloud Run worker can never run a
  local job; `job_public` adds `error_code`.
- **Transport choice (A1).** By default the agent polls `claim` with `wait_s: 0` every `poll_interval_s` (3 s).
  A held long-poll would keep one request in flight for as long as any runner is online, which bills the Cloud Run
  instance continuously and keeps it from scaling to zero; short polls cost a few milliseconds each. `wait_s` up to
  25 exists for `scraper0 agent run --long-poll` and for tests; it stays under the dashboard proxy's 30 s limit.
- **Logging.** The access log skips `POST /v1/runner/claim` only when it answers 200 (one line every 3 s per runner
  otherwise); a claim that is refused or crashes is logged like any request (A22). The handlers log
  `runner_paired`, `runner_revoked` (runner, tenant, jobs_failed), `runner_claimed` (job, runner, queued_ms),
  `runner_job_done` (job, runner, status, error_code, duration_ms, result_bytes) and `local_call_refused` (code,
  tenant_id, runner_id: no site, no action, no email). A token, a pairing code or page content is never logged.

## Dashboard API (session; tenant from `X-Tenant`)

```
GET    /v1/runners                      → {"data": [Runner]}      every unrevoked runner of the tenant; any member,
                                                                  and read-only for an API key (`mine` is false)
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
  compares it upper-cased with the dash removed; single use; valid `runner_pairing_ttl_s` (A12). It is generated
  from `secrets.token_bytes`, one byte per character mapped onto the 32-character alphabet (5 bits each, no bias:
  50 bits). The runner token is `s0r_` + `core.crypto.token(30)`.
- Revoking takes effect on the runner's next call (401 `runner_revoked`); a job it was running is failed as
  `runner_lost` at once, in the revoking request, not after `runner_lost_s`.
- `busy` = the runner has a job in status `running`.
- **API keys and `GET /v1/runners`** (A27): a key may list the tenant's runners so that a backend can discover
  which `run_as` accounts exist and are online. This shows member emails and names to every holder of a key of
  that tenant. A key cannot create a pairing or revoke.
- **Platform admins** (A13): a platform admin acting in a tenant through `X-Tenant` can pair their own runner
  there, and it keeps working without a membership row.
- **Removed members** (A31): a runner's token stops working when its person leaves the tenant (401
  `runner_revoked`), but the row is not revoked: it stays listed as `offline`, and the old token works again if
  the person is re-added. Revoking a member's runners on removal is deferred to Phase 2.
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
| `pair` | Calls `POST /v1/runner/pair`, writes `config.json`, prints the tenant and account it is paired as. `--server` defaults to `$SCRAPER0_AGENT_SERVER`, else `https://scraper0.smalltech.in`. `--name` defaults to the host name. A plain-`http` server is refused unless its host is `localhost` or `127.0.0.1`. Refuses to overwrite an existing pairing (`unpair` first). An existing home directory open to group or others is refused before the server is called, so the pairing code is not spent. Exit 0, or 1 with the reason (the server's message when it refused). |
| `run` | Starts the browser on the dedicated profile, then loops: claim → run → complete/fail. Prints one line per event to stderr (`agent_started`, `agent_claimed`, `agent_job_done` with url, html_chars, calls, ms, error_code; also `agent_retry` (with `at=start` or `at=progress` when it is not the claim loop backing off), `agent_job_dropped`, `agent_stopped`). Ctrl-C finishes cleanly. `--once` exits after one job. Exit 1 not paired, or `config.json` readable by group or others; 2 token rejected (401/426); 3 browser unavailable. Network errors are retried with backoff (1 s → 30 s), never fatal. |
| `status` | Prints server, runner name, tenant, account, and the server's view (`GET /v1/runner/me`). Exit 0 paired and accepted; 1 not paired, or `config.json` readable by group or others; 2 rejected or unreachable. |
| `unpair` | `DELETE /v1/runner/me` (best effort), then deletes `config.json`. The Chrome profile is kept. |
| `demo-page` | Serves a harmless test page on `127.0.0.1:<port>`: an HTML page containing the text `scraper0 local runner demo` whose script fetches `/data.json` (`{"hello": "runner"}`) and writes it into the DOM. For testing only. |

On disk, under `~/.scraper0/agent/` (override: `--home` or `$SCRAPER0_AGENT_HOME`):

| Path | Mode | Content |
|---|---|---|
| the directory | `0700` | |
| `config.json` | `0600` | `{"server_url", "runner_id", "token", "name", "tenant": {"id", "slug", "name"}, "account": {"email", "name"}, "paired_at"}`; written to a temp file and renamed |
| `chrome-profile/` | `0700` | the dedicated Chrome user-data directory |

The agent refuses to start when `config.json` is readable by group or others (it says how to `chmod 600`; `run` and
`status` exit 1). The token is in this file in clear, like `~/.aws/credentials`; an OS keychain is a later option
(A11). A directory the agent creates gets mode `0700`. An **existing** home directory (`--home`,
`$SCRAPER0_AGENT_HOME` or the default) on which group or others have any permission bit is refused with exit 1
(`store.InsecureHome`; the message names `chmod 700`), not silently `chmod`-ed: the agent does not change the
permissions of a directory it did not create. `pair` makes this check before it calls the server, so a refused
home does not spend the pairing code (A29). The same holds for an existing `chrome-profile/`.

The agent's own hints (not paired, revoked, "start it with") and the dashboard modal print the commands in the
`uv run scraper0 agent …` form, to be run from the root of a checkout (A14).

**Browser (A15).** Playwright `launch_persistent_context(chrome-profile, channel="chrome", headless=False)`:
the person's installed Google Chrome, with a visible window, and the machine's own locale and timezone. `auto` falls
back to Playwright's Chromium when Chrome is not installed (`uv run playwright install chromium`). `--headless` is
for tests and servers. The profile is used only by the runner: it is not the person's everyday Chrome profile. One
job runs at a time. If the person closes the window, the next job reopens it.

**Rendering.** The agent calls `core.render.render_in_context(ctx, url, allowed, block_resources)`, the body of
`Renderer._render_one` extracted so that cloud and local renders share one implementation (the cloud path's
behaviour is unchanged). It opens a new tab in the persistent context, blocks images, media and fonts when
`block_resources`, records every xhr/fetch with filtered headers, waits for network idle (30 s) then scrolls once,
returns `RenderResult`, and closes the tab. When the render ends, however it ends, every tab that appeared in the
window during it is closed: popups the page opened, and also a tab the person opened by hand in that window while
the job ran. The dedicated window is the runner's, not a place to browse. A heartbeat thread posts `progress` every `heartbeat_interval_s`; when
it reads `cancel: true` the main loop stops at its next checkpoint and reports `cancelled`. Playwright's sync API
belongs to the thread that started it, so `LocalBrowser` runs it on its own worker thread; `start`, `render` and
`close` may be called from any thread and wait for it. What the runner allows a page to do is under
[SSRF](#ssrf).

**Robustness (A26).**
- **A wedged page cannot wedge the runner.** A render that passes its time limit is reported as `job_timeout` (a
  browser start that takes over 90 s as `browser_unavailable`), and the agent then treats the browser as dead. A
  page stuck in a JavaScript busy loop would otherwise hold the browser thread, and every later job would time out
  too. The recovery, from the calling thread:
  1. it sends SIGKILL to the browser processes **it started** on its own profile (its own descendants whose
     command line names the profile directory, and the ones it recorded at launch) and to their helper processes.
     A browser that another process has open on the same directory is left alone;
  2. it abandons the stuck worker thread (waits 5 s for it, kills that worker's Playwright driver if it still has
     not returned, then leaves it behind as a daemon thread);
  3. it removes the profile's `SingletonLock`, `SingletonCookie` and `SingletonSocket` files, only when no process
     at all is running on the profile;
  4. the next `start` or `render` call starts a fresh worker and a new window on the same profile.

  `close()` asks the worker to stop, waits 8 s, then takes the same path. Process discovery uses `ps`; where it
  is missing (Windows, best effort) nothing is killed and no lock file is removed.
- **A dropped connection is a missed beat, not a failed job.** The first `progress` call after a claim
  ("rendering …") and every heartbeat are beats: when one fails with a network error or any error answer other
  than the two below, the agent goes on. For the first call it prints `agent_retry at=progress` and renders
  anyway; a failed heartbeat is skipped silently and the next one tries again. The exceptions: 401 or 426 stops
  the agent, and 404 or 409 drops the job (`agent_job_dropped`).
- **A report is retried.** `complete` and `fail` are tried four times, waiting 1 s, 2 s and 4 s between tries,
  over a network error, a 5xx answer or an answer that is not scraper0's (`bad_response`). 401/426, 404/409, 413
  and 422 are not retried. A report that still fails leaves the job to `runner_lost` on the server, and the loop
  backs off and polls again.
- **Heartbeats run until the report is in.** A large result on a slow link can take longer than `runner_lost_s`;
  the heartbeat thread stops only once `complete` (or `fail`) has been answered or given up on.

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
class AgentError(Exception): ...         # .status, .code, .message: any other error answer (e.g. 413, 5xx)
class AgentAuthError(AgentError): ...    # 401 / 426: stop
class JobGone(AgentError): ...           # 404 / 409 on a job call: drop the job

# scraper0/agent/browser.py
class RenderError(Exception):            # .code (a runner error code above), .message, .evidence
class LocalBrowser:
    def __init__(self, profile_dir, browser: str = "auto", headless: bool = False, allow_hosts: tuple[str, ...] = (),
                 allow=None): ...        # allow: the SSRF predicate, default core.fetch.is_public_url
    def start(self) -> None              # Playwright lives on the browser's own worker thread; these three may
    def render(self, url: str, timeout_s: float = 75, block_resources: bool = True) -> RenderResult
    def close(self) -> None              # be called from any thread

# scraper0/agent/wire.py
def to_wire(r: RenderResult) -> dict         # RenderWire, caps applied; raises RenderError("result_too_large")
def from_wire(d: dict, url: str | None = None) -> RenderResult
    # url = the URL the job asked for: json_responses are the same-site ones by THAT URL, as core/render.py does.
    # Without it the final URL stands in (the same site: an off-site ending never produces a result).

# scraper0/agent/loop.py
def run_once(client: AgentClient, browser, wait_s: float = 0, heartbeat_s: float = 10.0) -> str | None
    # → the job id handled, or None
def run_forever(client, browser, poll_s: float = 3.0, long_poll: bool = False, once: bool = False,
                stop: threading.Event | None = None, heartbeat_s: float = 10.0) -> None
```

`poll_s` and `heartbeat_s` come from the server's `Settings` (`GET /v1/runner/me` at start), with 3 s and 10 s as
the fall-back.

`run_once` accepts any object with `render(url, timeout_s, block_resources) -> RenderResult` as the browser, so tests
pass a fake.

## SSRF

A URL rendered on a person's machine runs inside their network: their router, printers, `localhost` services and
VPN-only hosts are reachable from there. The guard therefore moves to the runner (A10):

- **Server, at call time:** the [same-site rule](#the-same-site-rule): strict syntax, and host, scheme and port
  compared with the site's `base_url`; the canonical URL is what is queued. No DNS lookup: the server's view of a
  name is not the runner's.
- **Runner, authoritative.** The agent does not trust the server's check (A25):
  1. **The job URL.** `browser.check_job_url` refuses (`url_blocked`) before any DNS lookup and before the
     browser is asked for anything: a URL that is empty or not a string; contains a backslash; contains
     whitespace, a control character or a broken character (a lone surrogate); is not a valid URL; is not
     `http(s)`; has no host; carries userinfo (`@` in the authority); or has a port that is not a number (reported
     as "not a valid URL"). Then, before a tab is opened, it applies `core.fetch.is_public_url` with DNS resolved
     on the person's machine.
  2. **Every request the page makes**, any resource type, is checked with the same predicate; a refused one is
     aborted. Playwright's route handler is not called for a redirected request in Chromium, so redirects are
     guarded in the browser itself, through CDP `Fetch` interception on each tab: every request, redirect hops
     included, is paused and failed before it is sent when the guard refuses it.
  3. **WebSockets.** A WebSocket handshake is a request to neither of those, so job tabs and popups get
     Playwright's `route_web_socket` (the locked Playwright, 1.65, has it; the guard is skipped on a Playwright
     without it): a socket to an address the guard allows is connected to its server, any other is closed with
     code 1008 and never sent. Trade-off: this replaces `window.WebSocket` in those tabs with Playwright's mock,
     which a site can detect. Harmless in Phase 1; to be evaluated before LinkedIn
     ([roadmap.md](roadmap.md), Phase 2 entry gate).
  4. **Where the page ends.** A top-level navigation whose final URL is on another host or port than the job
     URL's fails the job with `off_site_redirect`, and no HTML is returned. The comparison follows the same-site
     rule: hosts are compared lower-cased and in their ASCII (IDNA) form, one leading `www.` may differ, and an
     `http` → `https` upgrade on default ports is allowed. A top-level redirect to, or an ending on, an address
     that is not public is `url_blocked`.
  5. **Service workers are blocked** in the runner's browser context: a worker installed by one render could
     otherwise answer the requests of a later one outside the guard.
  6. **Tabs that appear during a render are closed when it ends** (popups, and a tab the person opened by hand
     meanwhile). For the duration of the render a context-wide route checks every request no tab-level route
     answered, which is what guards a popup's first request; CDP interception (redirect hops) and the WebSocket
     route are attached to the popup as soon as the browser reports the new tab.
- **Development exemption:** `scraper0 agent run --allow-host 127.0.0.1:8765` (repeatable, exact `host:port`)
  lets that origin through, and prints a warning at start. It exists only on the runner's command line: nothing a
  server, a tenant admin or a job payload sends can widen the guard.

Accepted limits of the guard in Phase 1 (A25):
- **A redirect hop of a popup's first navigation can escape the guard.** The popup's first request itself is
  guarded (the context-wide route). What is not: a redirect of that first navigation that the browser follows
  before the agent has attached CDP interception to the new tab. Such a hop is a blind GET: the popup is closed
  with the render and its content is never returned.
- **A DNS-rebinding window exists.** The guard resolves a host once per job and remembers the answer; Chrome
  resolves the name again when it connects. A name that answers with a public address first and a private one
  next gets through. Closing it needs the browser pinned to the resolved address (a local proxy), which is not
  built.
- **The cloud renderer has the same redirect gap.** `core/render.py` `Renderer` (the pre-existing cloud path) also
  relies on the route handler, which does not see redirects. It is out of scope here and listed as a follow-up in
  [roadmap.md](roadmap.md).

## `/app/runners` (dashboard)

A new "Local runners" page under the **Workspace** nav group.

Real in Phase 1:
- **Runner list** (refreshes every 5 s): name, account (email), status badge (`online` green, `offline` grey,
  `pending` amber "waiting for pairing", `expired`), `busy` badge, last seen, agent version, and **Revoke** (own
  runner, or any for a tenant admin) behind the existing confirm dialog. Rows of the signed-in person are marked
  "you".
- **Add local runner** (hidden when the person already has a paired runner here; read-only viewers do not see it):
  a modal with an optional name, then the pairing code in a copy field, the two commands
  (`uv run scraper0 agent pair <code> --server <this origin>` and `uv run scraper0 agent run`, with the note to
  run them from the root of a checkout of scraper0: A14), a countdown to expiry, and a live
  state that polls the list every 2 s: "Waiting for pairing…" → "Paired" → "Online".
- **Test your runner** card: pick a locked local action (from `GET /v2/sites`, entries with `run_on: "local"` and
  status `locked`), a URL field pre-filled with the site's base URL, and **Render on my runner**. It calls the read
  with no `run_as` (the server defaults to the signed-in person) and shows the final URL, the page title, the HTML
  size, the number of captured calls with each call's method, URL and status, and the first 2,000 characters of the
  HTML. A failure shows the error code and message (`runner_offline`: "Start it with `uv run scraper0 agent run`").
  The card sends `timeout_s: 25` and, on 202, polls `GET /v1/jobs/{id}` until the job ends: the dashboard proxy
  cuts a request at 30 s, so the card cannot hold the read for a full render (A36).
  A tenant admin sees **Set up a test action**: a base-URL field (default `https://example.com`) that onboards the
  site, creates `render_page` (`implementation: "render"`) and locks version 1; an existing site or action is
  reused. With no local action yet it replaces the test form; once one exists it stays below the test form as
  "Set up a test action for another site" (the human test adds the `127.0.0.1` demo site this way).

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
- A tenant admin can make a person's Chrome **navigate** to pages of onboarded sites only, and only at public
  addresses: the server's same-site rule picks the page, and the runner fails the job (`off_site_redirect`,
  `url_blocked`) when the top-level navigation ends anywhere else. This holds for the top-level page. The
  sub-resources a page loads (scripts, xhr/fetch, frames) may be on any public host, as in any browser; the limits
  listed under [SSRF](#ssrf) apply.
- **What leaves the machine (open decision, A30).** Only headers are filtered. Request bodies, URLs, response
  bodies and the page HTML are sent as the page produced them. In Phase 1 that is harmless (public pages, an empty
  profile). On a signed-in page they can carry CSRF or session tokens and private data, which sits uneasily with
  rule 3. Deciding the redaction or allow-list of captured calls is an entry gate of Phase 2
  ([roadmap.md](roadmap.md)).
- The runner token is generated with `core.crypto.token`, the pairing code from `secrets.token_bytes`; both are
  compared by hash and never written to logs, job input, job events or error text.
- An API key of the tenant can list its runners, and so read its members' emails and names (A27).
- A removed member's runner is refused but not revoked (A31).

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

> **Assumed (A10):** SSRF: the server checks only syntax and same-site (the strict rule of A24), with no DNS; the runner applies `is_public_url` with its own DNS to the URL and every sub-request, redirects included (A25). The only exemption is the runner's own `--allow-host HOST:PORT` flag.

> **Assumed (A11):** The runner token is stored as a SHA-256 hash (like API keys), not Fernet-encrypted, because the server never needs to read it back. On the machine it sits in a `0600` file, not the OS keychain.

> **Assumed (A12):** Pairing code: 10 characters, valid 10 minutes, single use; pairing attempts are limited to 10 per 10 minutes per client IP.

> **Assumed (A13):** Any tenant member (not a read-only viewer) can pair their own runner; every member sees the tenant's runners; the owner, a tenant admin or a platform admin revokes. A platform admin acting in a tenant through `X-Tenant` can pair and use their own runner there without a membership row, as they can do everything else in that tenant. As for all shared actions today, any tenant admin can create and lock a render action.

> **Assumed (A14):** The agent ships inside this Python package and is run from a checkout (`uv run scraper0 agent …`) or `uv tool install`; macOS and Linux are supported, Windows is best effort. A slim installer or tray app comes later.

> **Assumed (A15):** The runner drives the installed Google Chrome (Playwright channel `chrome`) with a visible window, falls back to Playwright's Chromium, and runs one job at a time.

> **Assumed (A16):** Result caps: 3 MB of HTML, 500 KB per captured body, 8 MB per result, 10 MB hard limit on the server. Results live in `jobs.result` like every job result; no object storage is added.

> **Assumed (A17):** Failure evidence in Phase 1 is text only: `{"url", "title"}` when a page had loaded (`result_too_large`, a final address that is not public; `title` left out when the page has none), the URL alone otherwise (`job_timeout`, `render_failed`, a URL refused before or during navigation), and `{"url", "final_url"}` on `off_site_redirect`. Screenshots and DOM excerpts arrive in Phase 3, stored in the database with size caps and the 14-day event retention; a bucket would be an infra change and is deferred.

> **Assumed (A18):** A server-side command `scraper0 create-runner-pairing <tenant_slug> <email>` exists for operators and for the live smoke test, because dashboard sign-in needs Zer0.

> **Assumed (A19):** No frontend test framework is added. The UI is gated by lint, type-check and production build, and by the human test; the journey is tested automatically at the API and agent level.

> **Assumed (A20):** The Postgres gate uses a throwaway PostgreSQL on `127.0.0.1:55432` (the URL already in NOTES.md): a `postgres:16` container where Docker is available, or an `initdb`/`pg_ctl` instance from a local PostgreSQL install (Homebrew) where it is not. Both are equally valid; [roadmap.md](roadmap.md) gives both.

> **Assumed (A21):** Runner endpoints live under `/v1/runner/` and are reached through the dashboard origin's existing `/v1` proxy, so Phase 1 needs no new cloud resource and no deploy change.

> **Assumed (A22):** The access log skips `POST /v1/runner/claim` only when it answers 200; claims that hand out a job are logged by the handler (`runner_claimed`), and a claim that is refused (401, 403, 422, 426) or crashes is logged like any request.

> **Assumed (A23):** Protocol versioning: the agent sends `protocol: 1`; a server that needs a newer one answers 426 `agent_upgrade_required`, and an agent that meets an unknown job `type` fails it with `unsupported_job`.

Decisions made by the Phase 1 build and its audits (A24 on). A30 to A34 are open for the user to change.

> **Assumed (A24):** The same-site rule is strict and is compared with the site's `base_url`, never its `site_id`: `input.url` is at most 8192 characters of valid UTF-8 with no lone surrogate; `http(s)` only; no backslash, whitespace, control character, userinfo or IPv6 literal; a port of 1–65535 in ASCII digits; the host equals the `base_url` host after dropping one leading `www.` on each side only when what remains still has a dot, and no other subdomain counts; a `base_url` with a port fixes both scheme and port; a `base_url` without one requires the scheme's default port and the same scheme, except that `https` is accepted for an `http` site (upgrade allowed, downgrade never). The rebuilt `scheme://host[:port]/path[?query]` (fragment dropped) is what is queued. Every rejection is 422 `invalid_input` with no job. Reason: Python's URL parser and a browser's disagree on strings such as `https://evil.org\@example.com/`.

> **Assumed (A25):** Runner-side navigation rules: the agent refuses a malformed job URL itself (`url_blocked`, before any DNS lookup or browser work: empty, backslash, whitespace/control/broken character, not a valid URL, not `http(s)`, no host, userinfo, bad port); redirected requests are guarded through CDP `Fetch` interception because Playwright's route handler does not see redirects in Chromium; a top-level navigation that ends on another host or port than the job URL's fails as `off_site_redirect` (step `goto`, evidence `{"url", "final_url"}`) with no HTML (hosts compared in ASCII form; one `www.` may differ; `http` → `https` on default ports is allowed); service workers are blocked; every tab that appears during a render is closed when it ends, including one the person opens by hand in the runner's window meanwhile; a context-wide route guards a popup's first request for the duration of the render; WebSockets in job tabs and popups are guarded with Playwright's `route_web_socket` (1.65), a refused socket being closed with code 1008, at the price of replacing `window.WebSocket` with Playwright's mock in those tabs, which a site could detect (to evaluate at the Phase 2 entry gate). Accepted residual limits in Phase 1: a redirect hop of a popup's first navigation can pass before the CDP guard is attached to the popup (a blind GET whose content is never returned); a DNS-rebinding window exists (the guard resolves once per host per job, Chrome resolves again); the pre-existing cloud `Renderer` has the same redirect gap and is not changed here.

> **Assumed (A26):** Runner robustness: on a render timeout (`job_timeout`) or a start timeout the agent treats the browser as dead: it SIGKILLs only the browser processes it started for its own profile, removes the profile's Singleton lock files only when no process is on the profile, abandons the stuck worker and starts a fresh one on the next call; `close()` waits 8 s and then takes the same path. The first `progress` call after a claim and every heartbeat are missed beats when they fail (the first logs `agent_retry at=progress` and the page is rendered anyway; 401/426 stop the agent, 404/409 drop the job). `complete` and `fail` are tried four times with 1 s, 2 s and 4 s between tries over a network error, a 5xx or a bad response. The heartbeat runs until the report is in.

> **Assumed (A27):** Server details settled by the build: `last_seen_at` is written at most every min(10 s, online window / 3); `RunnerJob.deadline_s = options.timeout_s + 45`; the pairing code comes from `secrets.token_bytes` mapped onto the 32-character alphabet, while the runner token uses `core.crypto.token`; revoking fails the runner's running job as `runner_lost` at once; a `progress` call with `data` and no message also writes an event; `GET /v1/runners` is allowed read-only for API keys so that callers can discover `run_as` accounts, which exposes member emails and names to key holders; the `local_call_refused` log carries code, tenant_id and runner_id only; a job call on a job that is not this runner's answers 404; `complete` authenticates the runner token before reading the body and answers 413 `payload_too_large` over 10 MB.

> **Assumed (A28):** `/v2` details settled by the build: `run_on: "local"` without `implementation: "render"` is 422 `invalid_input` in Phase 1; `auth` on a local read is 422 `invalid_input` (credentials are never forwarded to a runner); a blank `run_as` counts as missing; a locked version with invalid render options is 422 `action_failed` with reason `invalid_render_options` and no job; refresh of a render action is 404 `action_not_available` while unlocked and 422 once locked; a render recipe import validates `render` strictly and gets the "imported" preview; `run_on` is on every `SiteSummary` action entry.

> **Assumed (A29):** Agent details settled by the build: `run_once` and `run_forever` take `heartbeat_s`; errors form one hierarchy (`AgentError` → `AgentAuthError`, `JobGone`); `LocalBrowser` runs Playwright on its own worker thread; wire caps are measured in UTF-8 bytes, and response headers that look like credentials are dropped as well as `Set-Cookie`; `agent status` and `agent run` exit 1 when `config.json` is readable by group or others; an existing `--home` directory with group or other access is refused with exit 1 (`InsecureHome`), not `chmod`-ed, and `pair` checks it before calling the server so that the pairing code is not spent; `wire.from_wire(d, url=None)` rebuilds `json_responses` as same-site by the requested URL when it is given; the agent's hints print commands as `uv run scraper0 agent …`; the sub-commands are `pair`, `run`, `status`, `unpair`, `demo-page`, each with `--home`, and `run` has `--browser --headless --allow-host --long-poll --once`.

> **Assumed (A30):** `CapturedWire` sends request bodies, URLs, response bodies and the page HTML unfiltered; only headers are filtered. This is accepted for Phase 1 (harmless pages, an empty profile). Before LinkedIn (Phase 2 entry gate) the redaction or allow-list of captured calls must be decided, because a signed-in page can carry CSRF or session tokens and private data, which conflicts with "cookies and credentials never leave the machine".

> **Assumed (A31):** When a member is removed from a tenant their runner's token is refused (401 `runner_revoked`) but the row is not revoked: it stays listed as offline, and the old token works again if the person is re-added. Revoking a member's runners on removal is deferred to Phase 2 (it touches `api/routes_tenant.py`).

> **Assumed (A32):** The pair rate limit is best effort: in memory per server instance, keyed on the first `X-Forwarded-For` element, which the client supplies. The 50-bit, single-use, 10-minute code is the real control.

> **Assumed (A33):** `runner_busy` is also what a caller sees when the agent was stopped less than the online window ago and the job goes unclaimed: the runner still counts as online, so the message ("busy with another job") can mislead. Phase 2 may use `runners.is_busy()` to tell the two apart.

> **Assumed (A34):** Supported `runner_online_window_s`: at least 10 s for an idle short-polling agent (the poll interval is a fixed 3 s; below about 3 s the runner flaps), and at least 30 s for a deployment, because a working runner is seen only once per 10 s heartbeat. Tests and the smoke use shorter windows with `--long-poll`. This is guidance: the setting itself accepts any value of 1 or more, and nothing enforces these minimums.

> **Assumed (A35):** `sites.parse_base_url` derives the site id with the same `www.` rule as the same-site check (`https://www.com` → `www-com`), and rejects bad ports, lone surrogates and URLs over 8192 characters with 422 `invalid_input`. The ids of the seeded sites are unchanged; only a site whose host is a bare `www.<tld>` would get a different id than before.

> **Assumed (A36):** `/app/runners`: the "Set up a test action" form is also shown below the test form for admins once a local action exists (the human test adds the `127.0.0.1` demo site with it); the test card sends `timeout_s: 25` and polls the job on 202, because the dashboard proxy cuts requests at 30 s. The human test needs Zer0 sign-in settings.

> **Assumed (A37):** Three tests in `tests/test_api.py` fail on `main` before this work (date-dependent fixtures suspected, not investigated). They are not fixed here; every gate deselects exactly those three ([roadmap.md](roadmap.md)).
