# Local runner: browser jobs on a person's own machine

Some sites cannot be scraped or acted on from GCP: datacenter IPs are blocked, or the action needs a real person's
logged-in session (LinkedIn reads for sales0; later, posting to a LinkedIn company page for content0). The **local runner** is a program on
a person's machine that pairs with scraper0, takes browser jobs from it, runs them in a local Chrome, and returns the
results. Callers (sales0, content0, hashtaglocal) keep calling `/v2/sites/…` ([api-v2.md](api-v2.md)); they never talk
to the machine.

Phases and build slices: [roadmap.md](roadmap.md). AI use (none on the run path): [agent.md](agent.md).
This file is the contract for **Phase 1** (transport + local render), **Phase 2** ([below](#phase-2-local-plans-sign-in-state-pacing-and-redaction):
local plans, sign-in state, pacing, redaction), **Phase 3** ([below](#phase-3-linkedin-reads-for-sales0): LinkedIn
reads for sales0, page budgets, safety stops) and the design the later phases extend. Every choice the intake did
not make is listed once under [Assumptions](#assumptions) and referred to as (A1), (A2) ….

Phase numbers changed on 2026-12-23 (the user's decisions at the Phase 2 gate): Phase 3 is now LinkedIn reads for
sales0, Phase 4 sales0's adoption (in the sales0 repo), Phase 5 posting as a LinkedIn **company page** for content0
(personal posts are dropped), Phase 6 learn, repair and queue. X is not planned ([roadmap.md](roadmap.md) "Deferred
(not planned)").

## The rules

1. **Same structure.** A local action is an ordinary site → action → version (draft → admin-locked) → job. Only
   *where the browser runs* differs. An action runs locally only when it cannot run from the cloud; everything else
   stays on Cloud Run.
2. **Zero tokens on the run path.** A locked local action runs on the runner with no LLM call, and the agent has no
   AI client and no AI key. AI appears only in learn/repair (Phase 6), on the server, through router0.
3. **The session never leaves the machine.** The runner owns a dedicated Chrome profile. Cookies, passwords and
   storage state are never sent to scraper0. Credential headers of captured calls are dropped on the runner
   (`core/render.py` `clean_headers`), and `Set-Cookie` and credential-looking headers are dropped from captured
   response headers. From Phase 2 the runner also **strips login tokens and private session data from everything
   it sends** (results, failure reports, progress messages) and from its own log lines, before they leave the
   machine: [What leaves the machine](#p21-what-leaves-the-machine-redaction) (A30, decided; A38).
4. **Runner-initiated transport.** The runner calls scraper0 over HTTPS; scraper0 never calls the runner. Nothing
   runs on Cloud Run between requests, and no request holds a DB connection while it waits.
5. **One tenant, one person.** A runner token is scoped to one tenant and the person who paired it. A caller names
   the person (`run_as`), and only that person's runner can claim the job.
6. **Fail fast.** No runner, runner offline, runner busy, (Phase 2) logged out or paced → a machine-readable error
   at once. Nothing queues past the claim window except what [Queuing](#queuing) names.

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
| `sessions` | JSON, default `{}` | Phase 2: per-site sign-in state ([Sign-in state](#p24-sign-in-state)). Always `{}` in Phase 1. |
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
`write_records`, `items` or `sites` in Phase 1. Phase 2's migration `0006` is under
[Migration 0006](#p26-migration-0006_local_plans-revises-0005).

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
  only a render action can be local (A8, A28). Phase 2 replaces this rule with
  [run_on per site and per action](#p23-run_on-per-site-and-per-action), and refuses a new render action on a site
  that has a sign-in (A39).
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
- **`auth`** on a local read → 422 `invalid_input` whenever it is present, even `{}` (`null` counts as absent):
  credentials are never forwarded to a runner, which uses its own browser profile (A28).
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
- Writes (`…/write`) on a local action: Phase 5 (company-page posting). Until then no write action can be local.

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
`www.` by the same rule (`https://www.com` → `www-com`, not `com`). Phase 2 makes it stricter (a pasted URL glued
to another one is refused): [Base URL strictness](#p29-base-url-strictness-bug-fix) (A48).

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
time), response headers through `clean_headers` plus every `Set-Cookie`, and `raw_secret_values`. In Phase 1 it did
not filter request bodies, URLs, response bodies or the page HTML. From Phase 2 `to_wire(r, redactor)` also passes
every URL, body, header value and the HTML through the job's `Redactor`
([What leaves the machine](#p21-what-leaves-the-machine-redaction), A38).

### Failure reasons

Every failed local job has `jobs.error_code` and a human `jobs.error`; `GET /v1/jobs/{id}` returns both
(`error_code` is `null` for other jobs). A failure reported by the runner also stores
`job.result = {"error": {"code", "message", "step", "evidence"}, "runner": {…}}`.

| `error_code` | Set by | When | `/v2` answer |
|---|---|---|---|
| `runner_not_found` | server, before queueing | `run_as` is not a member with a paired, unrevoked runner in this tenant | 404, no job |
| `runner_offline` | server | not seen within the online window at submit (no job); or queued and unclaimed at the deadline while offline | 503 |
| `runner_busy` | server | unclaimed at the deadline while the runner has a job in status `running` (Phase 2, A50; in Phase 1 also a runner stopped less than the online window ago, A33). An unclaimed job of a runner that is not running anything is `runner_offline` | 503 |
| `runner_lost` | server | claimed, then no heartbeat for `runner_lost_s` | 503 |
| `runner_needs_login` | runner (Phase 2) | a plan's `session` check failed in the profile: the person is not signed in to the site | 503 |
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
(`site_calls`): 422 `action_failed` with `reason` = the job's `error_code` and the `job_id`. Phase 2 adds the plan
codes (`plan_failed`, `invalid_plan`) and the server refusals `runner_rate_limited` (429), `plan_not_local` and
`signed_in_site`: [Failures of a local plan](#failures-of-a-local-plan).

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
  tenant_id, runner_id; a pacing refusal logs code, user_id, limit, retry_after_s instead ([Pacing](#p25-pacing)):
  no site, no action, no email). A token, a pairing code or page content is never logged.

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
- **Removed members** (A31, A49): a runner's token stops working when its person leaves the tenant (401
  `runner_revoked`). From Phase 2, `DELETE /v1/members/{user_id}` also **revokes** every unrevoked runner of that
  person in that tenant in the same transaction (`runners.revoke_member_runners`), failing a job it was running as
  `runner_lost`, so the row leaves the list and a re-added member must pair again.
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
scraper0 agent login <site_id> [--timeout 600] […]          (Phase 2: P2.4)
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
     which a site can detect. Decided for Phase 2 (A47): kept as it is, for plan jobs and the sign-in tab too
     ([WebSocket guard](#p212-websocket-guard-decided)).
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
- a **Site sign-ins** column: "Sign-in status per site (LinkedIn, X) will show here" (real from Phase 2:
  [Dashboard](#p211-dashboard));
- a **Queue while offline** switch on the page header: "Scheduled refreshes will be able to wait for a runner";
- a **Failures and repair** card: "Failed runs with the step, the reason and a screenshot, and one-click repair".

The existing Sites pages are not changed in Phase 1: a render action appears there through the generic action view.

## Queuing

Default: nothing queues. A local job waits at most `runner_claim_timeout_s` (20 s) to be claimed.

Phase 6 adds queuing for exactly one case (A7): a `site_refresh` of a local **list** action started by a schedule
(`/v1/sources`) or by "Refresh now". Such a job may wait for the named runner until
`min(the schedule's interval, 6 hours)` (6 hours for "Refresh now"), then fails `runner_offline`. Reads of that list
action keep answering from the stored items meanwhile. Interactive reads, lookups and every write never queue: a
write that runs hours after it was asked for is a different action from the one the caller meant.

## Phase 2: local plans, sign-in state, pacing and redaction

Phase 2 makes the runner read signed-in sites: a locked **lookup action plan** (`core/action_plans.py`) marked
`run_on: local` runs on the named person's runner, in the dedicated profile where they signed in, with zero AI.
The first such plans are LinkedIn's `read_profile`, `read_company` and `search_people`, shipped as drafts. Around
them: the runner strips tokens from everything it sends, reports a logged-out profile instead of logging in, and
the server paces how fast a caller can use a person's account. Everything in Phase 1 stays as written above unless
this section changes it. Build slices and the gate: [roadmap.md](roadmap.md) "Phase 2".

### P2.1 What leaves the machine (redaction)

**Decision (the user, at the Phase 1 gate; replaces the open A30): strip on the machine.** Before the runner sends
anything to scraper0 (a result, a failure report, a progress message) it removes login tokens and private session
data from it, and it writes the same redacted form to its own log lines. The server never receives the raw form, so
it cannot leak it. What a job may return is also cut down at the source (A39):

| Job | What it returns |
|---|---|
| `plan` (Phase 2) | The plan's `output` (its extract steps mapped by `output`), whether the session check passed, the redacted final URL, and only the network calls the plan declares under `capture` (default: none). Never HTML, screenshots, cookies, captured headers or request bodies. |
| `render` (Phase 1) | `RenderWire` as before, every part of it redacted. **Refused on a site that has a sign-in** (any version of any of the site's plan actions has a `session` step): 422 `action_failed`, `reason: "signed_in_site"`, no job; creating a render action on such a site is 422 `invalid_input`. Rendering the signed-in pages of LinkedIn would return the whole page and its calls, which is what this decision rules out. |

**The module.** `src/scraper0/core/redact.py`, standard library only, imports nothing from scraper0 (the agent and
the server both use it):

```python
MARK = "[redacted]"
MIN_SECRET_CHARS = 8                 # exact values shorter than this are not searched for (too many false hits)

def is_secret_name(name: str) -> bool
class Redactor:
    def __init__(self, secrets: Iterable[str] = ()): ...   # exact values to remove anywhere (cookie values, raw_secret_values)
    def text(self, s: str | None) -> str | None             # free text: exact values, value shapes, name=value pairs, URLs inside it
    def url(self, u: str | None) -> str | None              # userinfo dropped; query/fragment params by name; then text()
    def html(self, h: str | None) -> str | None             # hidden inputs and meta tags; then text() (covers inline JSON and <code> blobs)
    def body(self, s: str | None, content_type: str = "") -> str | None   # JSON → value(); form-urlencoded → by name; else text()
    def headers(self, h: dict) -> dict                      # secret names dropped; strings → text(), others → value(); bad input → {}
    def value(self, v):                                     # JSON-like data, recursively: secret keys → MARK; strings → text()/url()
GENERIC = Redactor()                                        # no exact values: the second pass at the client's door, and the logs
```

**Rules.** Every replacement writes `[redacted]` in place of the value and keeps the name, so a reader sees that
something was removed and where. A secret name's whole value is replaced; a value counts as already redacted only
when it is exactly `[redacted]` (a value that merely starts with the marker is replaced too).

1. **Secret names** (`is_secret_name`, case-insensitive; a leading `__Secure-` or `__Host-` is ignored):
   - the exact names `cookie`, `set-cookie`, `authorization`, `proxy-authorization`, `li_at`, `li_rm`, `li_a`,
     `liap`, `bcookie`, `bscookie`, `lidc`, `jsessionid`, `phpsessid`, `asp.net_sessionid`, `connect.sid`, `sid`,
     `ssid`, `hsid`, `apisid`, `sapisid`, `sessid`, `sidstring`, `_csrf`, `authenticity_token`, `x-li-identity`,
     `li-identity`, `x-li-pem-metadata`, `x-restli-csrf`, `x-li-session`, `li_theme_set`;
   - any name whose letters and digits, joined and lower-cased, contain `csrf`, `xsrf`, `token`, `secret`,
     `password`, `passwd`, `sessionid`, `apikey`, `accesskey`, `privatekey`, `authorization`, `authenticity`,
     `jsessionid` or `cookie` (so `csrfToken`, `loginCsrfParam`, `x-csrf-token`, `access_token`, `apiKey`);
   - any name that, split into words at `-`, `_`, `.`, spaces and lower→upper case changes, has a word equal to
     `auth`, `session`, `sid`, `pwd`, `otp`, `bearer`, `signature` or `sig` (so `auth_code`, `sessionCount`; not
     `author`, `authorName`, `headline`, `keywords`, `origin`, `trk`).
2. **Value shapes**, anywhere in a string: `Bearer <token>` when the token contains a digit or one of `-._~+/=`,
   or is at least 20 characters ("the bearer of bad news" is left alone), and `Basic <base64>` (the scheme is
   kept); a JWT (`eyJ…`.`…`.`…`); LinkedIn's `JSESSIONID`/CSRF value shape `ajax:` followed by 6 or more digits,
   the colon also written `&#58;`, `&#x3a;` or `%3A`; LinkedIn-style blobs `AQ[A-Z][A-Za-z0-9_-]{30,}` (`li_at`
   and its kin, A40).
3. **Name-value pairs in text**, where `name` is a secret name, the whole value is replaced:
   - `name=value` (cookie strings, inline scripts: `csrfToken = "…"`);
   - JSON-style `"name": "value"` with the quotes written as `"`, `\"`, `&quot;`, `&#34;`, `&#x22;` or `\u0022`
     (inline JSON and LinkedIn's `<code>` data blobs);
   - `name: value` in free text (a header dump in a failure message), with two strengths. Names are compared
     normalised: a leading `__Secure-`/`__Host-` dropped, camelCase split with `_`, lower-cased, `-`, `.` and
     space written `_` (`csrfToken` = `csrf_token`, `X-Li-Identity` = `x_li_identity`). The colon may also be the
     full-width `：`, with any whitespace but a newline (a no-break space included) around it.
     - A **strong** name loses ANY non-empty value (here, and in `name=value` and JSON/JS pairs as above): `token`,
       `authorization`, `proxy_authorization`, `cookie`, `set_cookie`, `session`, `sessionid`, `session_id`,
       `password`, `passwd`, `secret`, `api_key`, `apikey`, `access_token`, `refresh_token`, `id_token`, `li_at`,
       `jsessionid`, `li_rm`, `bcookie`, `bscookie`, `x_li_identity`, every exact name of rule 1 (normalised); any
       name ending `_token`, `_secret`, `_password`, `_passwd`, `_apikey`, `_api_key`, `_sessionid` or
       `_session_id`; any name containing `csrf` or `xsrf`.
     - A **weak** label is any other secret name (`auth`, `otp`, `sig`, `signature`, `bearer`, `pwd`, …), or a
       strong name that is an ordinary word (`token`, `session`, `password`, `passwd`, `secret`, `cookie`,
       `authorization`) with another word before it on the line (`My session: …`). It loses only a token-shaped
       value: 8 or more characters of `[A-Za-z0-9+/=_.:~%-]` AND (a digit, or one of `+/=_~%`, or 20 or more
       characters, or a lower-case letter directly followed by an upper-case one), a trailing `.` or `:` not
       counted. A value that already contains `[redacted]` is replaced whole.
   - `Authorization: <Scheme> <credentials>` (also `Proxy-Authorization`) anywhere in a line keeps the scheme word
     and replaces the credentials; a `Cookie:`/`Set-Cookie:`/`Authorization:` header line loses everything after
     the colon (an authorization scheme word is kept).
4. **Exact values**: every string in `secrets` of at least `MIN_SECRET_CHARS` characters, wherever it appears,
   also percent-encoded (upper- and lowercase hex), with JSON `\/` escaping, and as HTML numeric entities (a
   base64-encoded copy is not searched for; accepted limit, A40). For a job the agent passes the render's
   `raw_secret_values` and the profile's session cookie values for the job's site (`LocalBrowser.cookie_secrets`:
   cookies whose name is a secret name, or whose value is at least 16 characters with no whitespace and at least
   one letter and one digit; quoted values are added with and without their quotes). These values are read on the
   machine and never sent, logged or stored.
5. **URLs** (`url()`, and every `http(s)://…`/`ws(s)://…` run inside free text, also JSON-escaped as
   `https:\/\/…`; a run ends at whitespace or a quote in any spelling: `"`, `\"`, `&quot;`, `&#34;`, `\u0022`):
   userinfo is removed at every occurrence (`wss://u:pw@host`, protocol-relative `//u:pw@host`,
   `https:\/\/u:pw@host`); a `;jsessionid=…` path parameter gets `[redacted]`, keeping the query and fragment; each
   query and fragment parameter with a secret name gets `[redacted]` as its value; then rules 2–4 apply to the rest. Evidence URLs,
   progress messages, final URLs and captured call URLs all go through this.
6. **HTML** (`html()`): in every `<input>` tag of `type="hidden"`, the `value` is replaced when its `name` or `id`
   is a secret name, or when the value matches rule 2, or when it is a token-like run of 16 or more
   `[A-Za-z0-9+/=_:.-]` characters; in every `<meta>` tag whose `name`, `property` or `http-equiv` is a secret
   name (`csrf-token`, `_csrf`), the `content` is replaced; in every `<textarea>` whose `name` or `id` is a secret
   name (`<textarea name=csrf>`), the content is replaced; then `text()` runs on the whole document.
7. **Structured data** (`value()`, used for bodies that parse as JSON, plan output, evidence): a key that is a
   secret name gets `[redacted]` whatever its value (object, list or scalar); other strings go through `url()` when
   they start with `http://` or `https://`, else `text()`.
8. **Headers** (`headers()`): a header with a secret name is dropped (as `clean_headers` does); other string
   values go through `text()`, non-string values through `value()`; input that is not a mapping returns `{}`.
9. **Hostile input**: every pass runs in linear time (no backtracking blow-up on crafted pages). Tags are read
   quote-aware (a `>` inside a quoted attribute does not end the tag) and at most 65,536 characters long: a longer
   tag is `[redacted]` through its `>`, and an unterminated `<input`/`<meta`/`<textarea` is `[redacted]` to the end
   of the string. A harmless pair's value is searched for pairs inside it at most 4 levels deep (deeper:
   `[redacted]`). A string still changing after 6 passes becomes `[redacted]`.

`Redactor` never raises (`headers()` included): a string it fails to process becomes `[redacted]` (fail closed).
It is idempotent (`r.text(r.text(x)) == r.text(x)`) and leaves text with no secret in it byte for byte unchanged.
Plain profile content (names, headlines, locations, company facts) passes through untouched (tested).

**Where it is applied.** The agent has two doors to the outside: the `AgentClient` calls and stderr (it writes no
file outside its home, and `agent login` sends only a site id and a state).

| What | Where | Redactor |
|---|---|---|
| `RenderWire`: `html`, `final_url`, every captured call's `url`, `body`, `response`, `headers`, `response_headers` | `agent.wire.to_wire(r, redactor)` | the job's (rule 4 with the render's `raw_secret_values` and the site's cookie secrets) |
| `PlanWire`: `output`, `final_url`, `calls[].url`, `calls[].response` | `agent.plans.to_plan_wire(run, redactor)` | the job's |
| `fail`: `message` and `evidence` | `agent.loop`, before `client.fail` | the job's |
| `progress`: `message` and `data` | `agent.loop` and the plan's progress callback | the job's |
| every body `AgentClient.progress`, `.complete` and `.fail` send | inside `AgentClient` (the door) | `GENERIC`, a second pass whatever the caller did |
| every stderr line (`agent_claimed url=…`, `agent_job_done`, hints) | `agent.loop.emit` and `agent.cli` messages | `GENERIC` |

An agent error text is redacted first and cut to length after (a cut never hides half a secret from the rules).
An uncaught agent crash prints one redacted line to stderr.

The server makes a third, cheap pass (defence in depth, small fields only): `runners.fail` runs `GENERIC.text` on
the message and `GENERIC.value` on the evidence, `runners.report_progress` runs `GENERIC.text` on the message and
`GENERIC.value` on the data before storing them, and `runners.complete` of a plan job runs `GENERIC.value` on
`output` and `calls`. Render HTML is not re-scanned on the server.

### P2.2 Local action plans

**Which plans can run locally** (A41; `core.action_plans.local_problem(plan) -> str | None`, the reason, or None):
- `mode` is `lookup` (writes are Phase 5);
- no step uses AI and no `captcha` step (`uses_ai(plan)` is false): zero tokens on the runner, and a captcha in a
  person's own session is a reason to stop, not to solve;
- no `auth` fields: credentials are never sent to a runner (A28); the profile is the credential;
- no `upload` step (a file download on the person's machine is not needed by reads);
- a `session` step, if any, has a `logged_in` condition. Its `login` steps, if any, are never run on a runner.

The reverse rule, `core.action_plans.cloud_problem(plan) -> str | None`: a plan whose `session` step has a
`sign_in` descriptor and no `login` steps can sign in only on a person's machine, so it cannot run on the cloud.

**Plan language additions** (`core/action_plans.py`; existing plans validate and behave exactly as before, A42):

| Addition | Meaning |
|---|---|
| `{site.base_url}` in any template | The site's `base_url` (no trailing slash). `ActionRunner(…, site={"base_url": …})`; the cloud runner (`services/site_runs.run_action`) passes it too. Shipped plans build every URL from it, so the same plan runs against the real site and the test fixture. |
| input `"normalize": {"pattern": "<regex>"}` | The trimmed value must fully match the regex, which must contain a named group `value`; the input becomes that group's text. It replaces `pattern` (both on one input is a PlanError). The normalised value must be a fixed point of the pattern (normalising it again gives the same value), else `invalid value`; the agent runs `check_inputs` again on the queued input. A whitespace-only value counts as missing. |
| goto `"encode": true` | Every value substituted into this step's `url` from `input.*`, `vars.*` or `output.*` is percent-encoded with `urllib.parse.quote(str(value), safe="")`; `site.*` and literal text are not. |
| session `"sign_in": {"url", "check_url"}` | Where a person signs in by hand, and a page where `logged_in` can be checked. Templates may use only `{site.base_url}`, and both must start with `{site.base_url}`: an off-site sign-in URL fails validation. With `sign_in`, `login` may be omitted. |
| extract `"each": "<css>"`, `"max": n` | The step reads one record per element matching `each` inside its target (at most `max`, default 25, at most 100): `vars[into]` is a list of objects. A row missing a `required` field is dropped, not a failure. |
| extract field `"css": ["a", "b", …]` | Ordered alternatives: the first selector that matches wins. |
| extract field `"url": true` | The value (usually `attr: "href"`) is resolved against the page URL and its query and fragment are dropped. |
| output `"type": "list"` | The value is passed through as a list (schema: an array of objects). |
| plan `"capture": [{"url": "<glob>", "method"?: "GET", "max"?: 5}]` | Local runs only: responses to matching same-site requests (by the same-site rule against `site.base_url`) are kept as `PlanCall`s, at most 20 in all, bodies over 500 KB as `null`. The cloud runner ignores it. At most 10 entries. |
| `LocalStop(code, message, step=None, evidence=None)` | A `PlanError` that stops a local run with a runner error code. `_one` re-raises it unchanged (never re-worded or wrapped). |

New functions and runner modes:

```python
# scraper0/core/action_plans.py
class LocalStop(PlanError): ...          # .code, .message, .step, .evidence
def local_problem(plan: dict) -> str | None
def cloud_problem(plan: dict) -> str | None
def has_session(plan: dict) -> bool
def sign_in_descriptor(plan: dict, base_url: str) -> dict | None
    # → {"sign_in_url", "check_url", "logged_in"} rendered with site.base_url, or None (no session, or no sign_in)
def static_goto_urls(plan: dict, input: dict, site: dict) -> list[str]
    # the goto URLs whose templates use only site.*, input.* and today, rendered (encode applied); for the server's check
def check_condition(page, cond: dict, site: dict | None = None, timeout_ms: int = 0) -> bool
    # a plan condition evaluated on any page (agent login)

class ActionRunner:
    def __init__(self, plan, input=None, auth=None, *, ..., site: dict | None = None, login: str = "run",
                 on_goto: Callable[[str, str], None] | None = None,       # (step id, url) before a goto; may raise LocalStop
                 after_goto: Callable[[str, str, str], None] | None = None): ...   # (step id, url, page.url) after it
    def run_in_context(self, context, allowed: Callable[[str], bool]) -> dict
        # a local run: ONE new tab of an existing (persistent) context; no storage state, no state store, no new
        # context; the tab is routed with the plan's `block` globs and `allowed`; the tab is closed at the end, the
        # context is not. Sets .final_url and .calls (the captured PlanCalls).
    final_url: str | None
    calls: list[dict]
```

With `login="report"` (every local run) a `session` step whose `logged_in` condition is false raises
`LocalStop("runner_needs_login", …, step=<session step id>)` and never runs `login` steps. With `login="run"` (the
cloud, unchanged) a `session` step that has no `login` steps and whose check fails raises a `PlanError`: "this plan
signs in only on a person's local runner".

**Calling a local plan** (`/v2`, the same endpoint as every lookup):

```
POST /v2/sites/linkedin-com/actions/read_profile/read
{"input": {"profile": "https://www.linkedin.com/in/williamhgates/"}, "run_as": "asha@smalltech.in", "timeout_s": 60}
→ 200 {"data": {"site_id", "action", "version", "output": {…the plan's output…}, "job_id", "run_as",
                "calls"?: [PlanCall]}}                // "calls" only when the plan declares capture and some were kept
→ 202 {"data": {"job_id"}}
→ 404 runner_not_found | 503 runner_offline | runner_busy | runner_lost | runner_needs_login
→ 429 {"error": {"code": "runner_rate_limited", "message", "retry_after_s": 14, "limit": "interval" | "daily"}}
      + header Retry-After: 14                         // no job
→ 422 action_failed (reason: a runner code, with job_id; or plan_not_local, with no job) | 422 invalid_input
```

The server's checks, in this order, before anything is queued (`site_calls._read_local`):
1. `timeout_s`, `input` an object, `run_as` a string, `auth` refused (as Phase 1).
2. For a plan: the locked plan passes `local_problem` (else 422 `action_failed`, `reason: "plan_not_local"`, no
   job: a version locked before the rule existed); `check_inputs(plan, input, None)` (else 422 `invalid_input`);
   every URL of `static_goto_urls` is a page of the site by `same_site_url` (else 422 `invalid_input`: "the input
   makes the plan open a page outside {base_url}"). For a render action: `signed_in_site` refusal, then the URL and
   options as in Phase 1.
3. `run_as` at most `MAX_EMAIL_CHARS` of valid text, and present (or the dashboard caller's email); this runs
   after the plan/render checks (`_local_plan`/`_local_render`), so when both are wrong the 422 `invalid_input`
   is the same and only its message differs. Then `run_as` → a paired, online runner (404 `runner_not_found` |
   503 `runner_offline`).
4. Pacing: `pacing.reserve` ([Pacing](#p25-pacing)) → 429 `runner_rate_limited`.
5. Queue and wait (as Phase 1).

There is **no fail-fast on a known logged-out session** (A44): `runners.sessions` can be stale (the person may have
signed in in the runner's window since), so the job is queued and the runner's own check decides.

**Job input and RunnerJob.** The queued `site_lookup` job's input is
`{"site_id", "action", "version", "data": <the normalised input>, "run_as", "local": {"type": "plan",
"options": {"timeout_s": 90}, "base_url": "<the site's base_url>"}}`. The plan is not copied into the job: the claim
loads it from the locked version (`action_versions` by site, action and version). The runner gets:

```
RunnerJob (plan) = {"id", "kind": "site_lookup", "type": "plan", "site_id", "action", "version",
                    "input": {…normalised input…}, "plan": {…the version's plan…} | null,
                    "site": {"base_url": "https://www.linkedin.com"},
                    "options": {"timeout_s": 90}, "deadline_s": 135}
```

`deadline_s = options.timeout_s + 45` as for renders (90 s for every plan job in Phase 2, A54). `plan` is `null` only if the version vanished between queue
and claim; the agent then fails `invalid_plan`. No credential is ever in a RunnerJob.

**On the runner** (`agent.loop` → `LocalBrowser.run_plan`):
1. `agent.plans.check_plan_job(job)`: `plan` validates (`action_plans.validate`) and passes `local_problem`;
   `site.base_url` passes `strict_url`; `input` passes `check_inputs` → else `invalid_plan`, nothing opened.
2. `ActionRunner(plan, input, None, ai=None, state=None, site={"base_url"}, login="report", on_goto, after_goto,
   deadline_s=timeout_s).run_in_context(<the guarded persistent context>, browser.allowed)` on the browser thread.
   - `on_goto`: the URL must pass `check_job_url`, be a page of the site by `core.urls.same_site_url(url,
     base_url)`, and pass the SSRF guard → else `LocalStop("url_blocked", step=<id>, evidence={"url"})`.
   - `after_goto`, and once more when the plan ends: the tab's URL must be on the site (`browser.on_site(base_url,
     page.url)`) → else `LocalStop("off_site_redirect", evidence={"url", "final_url"})`; the plan's output is not
     built.
   - every request of the tab passes the Phase 1 guard (route, CDP `Fetch`, WebSocket route), and every tab that
     appears during the run is closed at its end, as for renders.
3. The result is built and redacted (`to_plan_wire`), and the output capped at 1 MB encoded (`result_too_large`).

```
PlanWire = {"output": {…},
            "session": "ok" | null,          // "ok": the plan has a session step and its check passed; null: no session step
            "final_url": str,                 // redacted
            "calls": [PlanCall],              // [] unless the plan declares capture
            "stats": {"outcomes", "alternatives", "targets", "retries", "failed_step": null, "ms", "ai_calls": 0}}
PlanCall = {"method", "url", "status": int, "content_type", "response": str | null}     // redacted; no headers, no request body
```

**`complete` for `type: plan`** (`runners._result_problem`): the result is an object whose keys are a subset of
`output`, `session`, `final_url`, `calls`, `stats` (anything else, `html` for instance, is `invalid_result`);
`output` is an object; `session` is `"ok"` or `null`; `final_url` is a string; `calls` is a list of at most 20
objects, each with a string `url` and an integer `status`; `stats` is an object whose `ai_calls`, when present, is
0 ("a local plan must not call AI"). The server keeps only `method`, `url`, `status`, `content_type` and
`response` of each `calls[]` entry, and only `outcomes`, `alternatives`, `targets`, `retries`, `failed_step`, `ms`
and `ai_calls` of `stats` (any other key is dropped). The job is stored as
`result = {"data": output, "plan_run": {"session", "final_url", "calls", "stats"}, "runner": {…}}`, after the
server's redaction pass. `/v2` returns `data` as `output`, and `plan_run.calls` as `calls` when it is not empty.

#### Failures of a local plan

Runner codes added for plan jobs (each reaches `/v2` like the Phase 1 codes: 422 `action_failed` with `reason`,
except `runner_needs_login`, 503):

| Code | `step` | `message` | `evidence` | `/v2` |
|---|---|---|---|---|
| `runner_needs_login` | the session step's id | "{site_id}: this runner's Chrome profile is not signed in. Sign in in the runner's window, or stop the runner and run: uv run scraper0 agent login {site_id}" | `{"url", "title"?}` (the page the check ran on, redacted) | 503 |
| `plan_failed` | the failed step's id | the plan's own `message` for that step, else the runner's ("no element matched …", "LinkedIn shows no profile at that address"), redacted | `{"url", "title"?}` | 422 |
| `url_blocked` | the goto step's id | "the plan tried to open {url}, which is not a page of {base_url}" or "… not a public address as seen from this machine" | `{"url"}` | 422 |
| `off_site_redirect` | the goto step's id, or null when the plan ended there | as Phase 1 | `{"url", "final_url"}` | 422 |
| `job_timeout` | the step that was running | "the plan did not finish within {n}s" | `{"url"}` | 422 |
| `invalid_plan` | none | why the job's plan, input or base URL was refused | none | 422 |
| `result_too_large` | none | the output size and the 1 MB limit | none | 422 |
| `browser_unavailable`, `cancelled`, `unsupported_job` | as Phase 1 | | | 422 |

Server refusals before queueing (not job `error_code`s): `runner_rate_limited` (429, `retry_after_s`, `limit`),
`plan_not_local` (422 `action_failed` `reason`), `signed_in_site` (422 `action_failed` `reason`, render actions).
The `title` is the page's `<title>`, at most 200 characters, redacted. No HTML, screenshot or captured call is ever
in a failure (Phase 5 adds screenshots for writes; Phase 3 adds `partial` output to a run stopped early, P3.5).

### P2.3 `run_on` per site and per action

`sites.run_on` (`cloud` | `local`, default `cloud`) is the default for actions **created later** on that site; it
does not change existing actions. `site_actions.run_on` decides where a call runs.

```
PATCH /v2/sites/{site_id}                  (tenant admin)
      {"run_on"?: "cloud" | "local", "pacing"?: {"min_interval_s"?: int | null, "daily_cap"?: int | null}}
      → 200 {"data": Site} | 404 site_not_onboarded | 422 invalid_input | 403 forbidden
PATCH /v2/sites/{site_id}/actions/{name}   (tenant admin)
      {"run_on": "cloud" | "local"}
      → 200 {"data": Action} | 404 site_not_onboarded | 404 action_not_available | 422 invalid_input | 403 forbidden
```

An unknown key, a wrong type or an empty body is 422 `invalid_input`. Rules for an action's `run_on` (each refusal is
422 `invalid_input` with the reason in the message):

| Action | `local` | `cloud` |
|---|---|---|
| render | (always) | refused: "a render action runs only on a local runner" |
| plan, mode `lookup` | allowed when the locked version's plan (if any) passes `local_problem` | allowed when the locked version's plan (if any) passes `cloud_problem` |
| plan, mode `write` | refused (until Phase 5) | (always) |
| learned list, code | refused: "only lookup plans and render actions can run on a local runner" | (always) |

- **Lock** (`POST …/versions/{n}/lock`) checks the version against the action's current `run_on`: a local action's
  version must pass `local_problem`, a cloud action's must pass `cloud_problem`; else 422 `invalid_input` ("version
  {n} cannot run on a local runner: it has a captcha step", "… can sign in only on a person's machine: set run_on
  local first"). Drafts are stored whatever they hold; only locking is refused.
- **Create** (`POST /v2/sites/{site_id}/actions` with a `plan`): `run_on` may be sent; when it is not, a lookup plan
  gets `local` if the site's `run_on` is `local` and the plan passes `local_problem`, or if the plan fails
  `cloud_problem`; else `cloud`. An explicit value that breaks the table above is 422. A learned list action with
  `"run_on": "local"` is 422. Render actions as in Phase 1, plus the `signed_in_site` refusal (A39).
- **Recipe export/import** carries `run_on` for plan actions too; import restores it under the same rules (422 when
  it does not fit). A draft import (not locking) onto an action that already has a locked version only adds a draft
  version: the action's `run_on`, implementation, connector, kind/mode/entity, seed URLs and schemas stay as they
  are. A render recipe is refused on a site that has a sign-in (A39).
- `Site` and `SiteSummary` gain `run_on`; `Site` also gains `has_sign_in` (bool: rule of A39) and
  `pacing` = `{"min_interval_s", "daily_cap", "limits": {"min_interval_s", "daily_cap"}}` (the effective values and
  the built-in limits). The contract of a local plan action has `"run_as": "<member email>"` in its curl body.
- Like locking (A13), any tenant admin can change these settings of a shared site (A43).

### P2.4 Sign-in state

`runners.sessions` = `{site_id: {"state": "ok" | "logged_out", "checked_at": "<ISO-8601 UTC>"}}`, keyed by the
server's `site_id` (never a name the runner sends). Written, under a row lock on the runner
(`SELECT … FOR UPDATE`; the JSON is reassigned as a new dict), by:

| Event | Writes |
|---|---|
| `complete` of a plan job whose result has `session: "ok"` | `{"state": "ok"}` for the job's site |
| `fail` of a job with code `runner_needs_login` | `{"state": "logged_out"}` for the job's site |
| `POST /v1/runner/sessions/{site_id}` from `agent login` | the state it sends |

`Runner.sessions` in `GET /v1/runners` shows it; `/app/runners` shows it as badges.

**Runner protocol additions** (runner token, as every `/v1/runner/` call; both mark the runner seen):

```
GET  /v1/runner/sites/{site_id}/sign-in
     → 200 {"data": SignIn} | 404 site_not_onboarded | 404 sign_in_unknown
POST /v1/runner/sessions/{site_id}        {"state": "ok" | "logged_out"}
     → 200 {"data": {"sessions": {…the runner's sessions…}}} | 404 site_not_onboarded | 404 sign_in_unknown
     | 422 invalid_input
SignIn = {"site_id", "base_url", "sign_in_url", "check_url", "logged_in": <plan condition>,
          "source": "locked" | "shipped", "action": "<action name>"}
```

Like `complete`, every Phase 2 runner endpoint authenticates the runner token in full before it reads any of the
body: a caller without a live token gets its 401 and nothing it sent is read.

`SignIn` comes from `action_plans.sign_in_descriptor` of, in order: the locked versions of the site's `local` plan
actions (by action name), then the site's shipped plans (`site_plans/<site_id>/`, through `sites.PLAN_ACTIONS`), so
`agent login linkedin-com` works before the drafts are locked (A45). Both URLs are checked on the server with
`same_site_url` against the site's `base_url`; a descriptor that fails is skipped.

**`scraper0 agent login <site_id>`** (new agent command):

```
scraper0 agent login <site_id> [--timeout 600] [--browser auto|chrome|chromium] [--allow-host HOST:PORT]…
                               [--headless] [--home DIR]          # --headless: tests only (no one can sign in)
```

1. Loads the pairing (exit 1 as `run`), calls `GET /v1/runner/sites/{site_id}/sign-in` (401/426 → exit 2; 404 →
   exit 1 "scraper0 knows no sign-in page for {site_id}").
2. Checks both URLs on the machine: `check_job_url`, `same_site_url(url, base_url)` and the SSRF guard (with only
   this command's own `--allow-host`) → exit 1 "the server sent a sign-in address that is not on {site_id}".
   Nothing the server sends widens the guard.
3. Starts the browser on the profile → exit 3 when it cannot (a profile in use by `agent run` says: "the runner's
   Chrome profile is open in another process: stop `scraper0 agent run` first").
4. `LocalBrowser.sign_in(descriptor, timeout_s, poll_s=2)`: opens a guarded tab at `check_url` and evaluates
   `logged_in` (`check_condition`, up to 15 s). Already signed in → prints "already signed in to {site_id}",
   reports `ok`, exit 0. Otherwise it navigates the tab to `sign_in_url`, brings the window to the front, prints
   "Sign in to {site_id} in the Chrome window that opened (waiting up to {n} min)…", and every 2 s evaluates
   `logged_in` (no wait) on every tab of the window whose URL is on the site. The person may go anywhere public in
   that window (a two-step check, a single-sign-on page): every request passes the guard, and nothing of the tab
   is sent.
5. Signed in → `POST /v1/runner/sessions/{site_id} {"state": "ok"}`, prints "signed in: this runner will read
   {site_id} as you", closes the browser, exit 0. Not signed in within `--timeout`, or every tab of the window was
   closed → exit 4, nothing reported.

Exit codes: 0 signed in; 1 not paired, insecure config, unknown site or a refused descriptor; 2 token rejected or
server unreachable; 3 browser unavailable; 4 not signed in in time.

### P2.5 Pacing

A caller must not be able to burn a person's account. Pacing is per (**person**, site): the person is the runner's
`users.id` (the same account in every tenant they belong to), the site is the job's `site_id`. It applies to every
local job (render and plan) and is enforced on the server at submit, after the runner was resolved online and
before the job is queued (A46).

| Site | Minimum interval between jobs | Jobs per person per day |
|---|---|---|
| `linkedin-com` (built in) | 20 s, an admin may raise it up to 3600 s | 80, an admin may lower it to 1 |
| any other site (default) | 0 s, up to 3600 s | 1000, down to 1 |

The built-in values are limits, not just defaults: `PATCH /v2/sites/{site_id}` `{"pacing": {…}}` accepts only
stricter values (a larger interval, a smaller cap; integers, not booleans), and `null` returns a field to the
built-in value; anything looser or out of range is 422 `invalid_input` naming the limit. A "day" is the calendar
day in Asia/Kolkata. A job counts when it is queued, whatever its outcome (a job that then fails `runner_offline`
still counts): the page may already have been opened.

**Where the counters live:** a new table `runner_pacing` (one row per person and site), changed by one conditional
`UPDATE`, which is atomic on Postgres (row lock, the `WHERE` re-checked after a wait) and on SQLite (one writer):

```python
# scraper0/services/pacing.py
@dataclass(frozen=True)
class Limits:
    min_interval_s: int
    daily_cap: int
BUILTIN: dict[str, Limits] = {"linkedin-com": Limits(20, 80)}
DEFAULT = Limits(0, 1000)
MAX_INTERVAL_S = 3600

def builtin(site_id: str) -> Limits
def effective(site) -> Limits                    # the site's own values (sites.pace_*), never looser than builtin()
def check_setting(site_id: str, value) -> dict   # the PATCH body's "pacing" → column values; SiteError(422) when looser
def reserve(user_id: str, site_id: str, limits: Limits, at: datetime | None = None) -> None
    # SiteError(429, "runner_rate_limited", message, retry_after_s=n, limit="interval" | "daily")
```

`reserve`:
1. In its own short session, insert the `(user_id, site_id)` row if it is missing (an `IntegrityError` from a
   concurrent insert is ignored).
2. One statement:
   ```sql
   UPDATE runner_pacing
   SET last_job_at = CASE WHEN last_job_at IS NOT NULL AND last_job_at > :at THEN last_job_at ELSE :at END,
       day         = CASE WHEN day > :today THEN day ELSE :today END,
       day_count   = CASE WHEN day >= :today THEN day_count + 1 ELSE 1 END
   WHERE user_id = :u AND site_id = :s
     AND (day < :today OR day_count < :cap)
     AND (last_job_at IS NULL OR last_job_at <= :at - min_interval)
   ```
   One row changed → allowed. The interval clause is left out when the minimum interval is 0 (a submit whose clock
   reading is older than a concurrent winner's is not refused for a limit that does not exist). The `CASE`s mean
   "never earlier": `last_job_at` and `day` keep the stored value when it is later than this reservation's, so a
   reservation with an earlier clock reading (one that raced a winner across midnight) counts toward the stored day
   and never resets it. Days are ISO dates compared as text; `""` (a new row) is earlier than any day.
3. No row changed → read the row and refuse: `limit: "interval"` with `retry_after_s = ceil(last_job_at +
   min_interval − at)` (at least 1), or `limit: "daily"` with the seconds to the next midnight in Asia/Kolkata;
   when both hold, `daily`. Logs `local_call_refused` with `code=runner_rate_limited`, `user_id`, `limit` and
   `retry_after_s` (no site, no action, no email). The message names the site,
   the limit and the wait: "linkedin-com allows one read every 20 s per person: try again in 14 s".

`routes_v2` sets the `Retry-After` header from `retry_after_s` on a 429.

### P2.6 Migration `0006_local_plans` (revises `0005`)

New columns on `sites` (via `op.batch_alter_table`, SQLite):

| Column | Type | Notes |
|---|---|---|
| `run_on` | String(8) NOT NULL, default and server default `cloud` | the default for new actions |
| `pace_min_interval_s` | Integer, nullable | NULL = the built-in value |
| `pace_daily_cap` | Integer, nullable | NULL = the built-in value |

New table `runner_pacing`:

| Column | Type | Notes |
|---|---|---|
| `user_id` | String(32) FK `users.id` ON DELETE CASCADE | primary key, part 1 |
| `site_id` | String(255) FK `sites.site_id` ON DELETE CASCADE | primary key, part 2 |
| `last_job_at` | TS, nullable | the last job queued |
| `day` | String(10) NOT NULL, default `""` | the Asia/Kolkata date of `day_count`, `YYYY-MM-DD` |
| `day_count` | Integer NOT NULL, default 0 | jobs queued on `day` |

A working `downgrade` drops the table and the three columns. `uv run alembic check` reports no drift on SQLite and
on Postgres, and `alembic downgrade 0005` followed by `alembic upgrade head` works on both (gate). On SQLite
`migrations/env.py` runs the migration transaction with `PRAGMA foreign_keys=OFF`, so the table rebuilds of
`batch_alter_table` in a downgrade do not cascade-delete rows.

### P2.7 Other server changes

- **Revoke on removal** (A49): `routes_tenant.remove_member` calls `runners.revoke_member_runners(s, tenant_id,
  user_id) -> int` in the same session after deleting the membership: every unrevoked runner of that person in that
  tenant is revoked (`runners.revoke`: a running job fails `runner_lost`). The `runner_revoked` log carries
  `reason=member_removed`.
- **`runner_busy` is accurate** (A50): an unclaimed job past its deadline is `runner_busy` only when the runner has
  a job in status `running` (`is_busy`); otherwise `runner_offline`, with the message "the local runner did not
  pick up the job: it may have just been stopped. Start it with `scraper0 agent run`".
- **Seeding**: `sites.PLAN_ACTIONS` gains a `run_on` element; the three LinkedIn plans are seeded as draft
  version 1 of `local` actions on `https://www.linkedin.com` (site id `linkedin-com`, created with `run_on = local`
  when the seed creates it). Seeding asserts that every shipped `local` plan passes `local_problem`. A changed
  shipped plan becomes the action's next draft on the next start, as for SmartOne BLR.

### P2.8 Agent changes

```python
# scraper0/agent/plans.py (new)
@dataclass
class PlanRun:
    output: dict; session: str | None; final_url: str; calls: list[dict]; stats: dict
def check_plan_job(job: dict) -> tuple[dict, dict, str]     # (plan, input, base_url); RenderError("invalid_plan")
def to_plan_wire(run: PlanRun, redactor) -> dict             # PlanWire; RenderError("result_too_large") over 1 MB

# scraper0/agent/browser.py (additions)
class RenderError(Exception):            # gains .step (default None)
class LocalBrowser:
    def run_plan(self, plan: dict, input: dict, base_url: str, timeout_s: float = 90,
                 progress: Callable[[str, dict], None] | None = None) -> PlanRun
        # on the worker thread, in the persistent context, with the Phase 1 guards; past timeout_s + 15 the browser
        # is treated as dead (job_timeout) as for renders. LocalStop → RenderError(code, …, step); a run stopped by
        # its own deadline ("ran out of time") → RenderError("job_timeout", step=the step that was running); any
        # other PlanError → RenderError("plan_failed", …, step=stats.failed_step)
    def sign_in(self, descriptor: dict, timeout_s: float = 600, poll_s: float = 2.0,
                on_wait: Callable[[], None] | None = None) -> bool
    def cookie_secrets(self, url: str) -> list[str]            # rule 4 of P2.1; never sent or logged

# scraper0/agent/wire.py
def to_wire(r: RenderResult, redactor=None) -> dict          # redactor None → core.redact.GENERIC

# scraper0/agent/client.py (additions; every job call body passes core.redact.GENERIC before it is sent)
def sign_in_info(self, site_id: str) -> dict                 # GET /v1/runner/sites/{site_id}/sign-in → SignIn
def report_session(self, site_id: str, state: str) -> dict   # POST /v1/runner/sessions/{site_id}
```

- `loop._handle` dispatches on `job["type"]`: `render` as Phase 1 (plus the redactor), `plan` as
  [On the runner](#p22-local-action-plans), anything else `unsupported_job`. A failed plan job reports
  `error.step` when the `RenderError` carries one. On `runner_needs_login` the agent prints the same hint as the
  message. `run_once` accepts any browser with `render(…)` and `run_plan(…)`; `cookie_secrets` is optional (none
  → no exact values).
- `emit` passes every field through `GENERIC` (rule 5 covers the `url=` fields).
- The protocol stays 1 (A53): a Phase 1 agent fails plan jobs as `unsupported_job` and does not redact; the
  dashboard's "Add local runner" commands and `README.md` say to update the checkout.
- **Imports** (A51): `scraper0/core/__init__.py` becomes lazy (PEP 562 `__getattr__`, the same public names);
  `is_public_url`, `strict_url`, `same_site_url` and their helpers move to a new `core/urls.py` (standard library
  only; `core/fetch.py` and `services/sites.py` import them from there and keep their old names, `core/render.py`
  imports `is_public_url` from `core.urls`). Importing `scraper0.agent.cli`, `.loop`, `.browser`, `.plans`, `.wire`
  and `.client` then loads none of `scraper0.db`, `scraper0.bootstrap`, `scraper0.services`, `scraper0.core.llm`,
  `scraper0.core.llm_extract`, `scraper0.core.crawler`, `scraper0.core.captcha`, `curl_cffi` or `bs4` (bs4 is
  imported only when a plan's extract step reads by `css`, at run time).

### P2.9 Base URL strictness (bug fix)

The Phase 1 gate found "Set up a test action" accepting `https://example.comhttps://example.com` and creating a site
`example.comhttps`. `sites.parse_base_url(url, page=False)` is the shared onboarding path (`POST /v2/sites`, the
seeds, recipe import, the runners page's test-action form) and now refuses, with 422 `invalid_input` and a message
naming the problem, in this order (A48):

1. not a string, blank, over 8192 characters or not valid text (as Phase 1);
2. after trimming surrounding whitespace, anything `core.urls.strict_url` refuses: a backslash, whitespace or a
   control character inside, userinfo (`user:pw@`), a scheme other than `http(s)`, no host, an IPv6 literal, a port
   that is empty (`host:`), not digits or not 1–65535 → "base_url must be one http(s) address: {reason}";
3. (base URLs only) a remainder after `scheme://host[:port]` that contains `//`, or the text `http:` or `https:`
   (any case) anywhere after the leading scheme → "base_url must be one address; it looks like two were pasted
   together ({the part from the second address})";
4. a host whose last label is letters, digits or `-` with `http` or `https` glued on its end (`example.comhttps`,
   `example.orghttp`: what is left of a doubled paste once a form has tidied it into `https://example.comhttps/`)
   → "base_url must be one address; it looks like two were pasted together (the host {host} ends in {https|http})".
   Only the last label is checked, so `https://http.cat` and `https://https.example.com` pass;
5. a host that is not an IPv4 address in dotted-decimal form, not `localhost`, and not a name of at least two
   labels whose last label is 2–63 letters or `xn--` followed by 1–59 of `[a-z0-9-]`, with no empty label →
   "base_url must have a real host name (like example.com)".

Rule order: a URL that fails rule 2 gets the rule-3 message instead only when it starts with `http://` or
`https://` and carries a second address (`https://example.comhttps://example.com`); anything else gets the syntax
message (`https:example.com` is a syntax error, not two addresses).

The site id, base URL and name are then built as before from the ASCII (IDNA) host, which is the same for every
ASCII host (`https://bücher.de` → host `xn--bcher-kva.de`, site id `xn--bcher-kva-de`). `site_id_of(url)` (the
check of seed URLs, which are pages) calls `parse_base_url(url, page=True)`: rules 1, 2, 4 and 5 only, so a page URL
may carry `//` or another address in its query.

The dashboard forms that take a base URL (`/app/runners` "Set up a test action" and "Onboard a site") send the
typed string trimmed and otherwise unchanged, adding `https://` only when no scheme was typed, so every
doubled-address mistake reaches the server's check as typed. "Onboard a site" (`normaliseUrl`) also refuses on the
client, before the server sees it, an address that does not parse, a scheme other than `http`/`https`, and a host
without a dot (`localhost:5001`).

Must still pass (tested): `https://www.teameverest.ngo`, `https://mybharat.gov.in`, `https://www.ivolunteer.in`,
`https://www.smartoneblr.com`, `https://www.linkedin.com` (the seeds); `https://example.com`,
`https://www.example.com`, `https://www.com` (→ `www-com`), `https://foo-bar.com`, `http://127.0.0.1:8765/`,
`http://127.0.0.1:<any port>` (test fixtures), `http://Sub.Example.co.uk:8080/`, `https://karmana.in/anything`,
`http://www.karmana.in/`, `https://www.teameverest.ngo/events?x=1`, `https://acts.org`, `https://ex.org`,
`https://portal.example.org`, `https://other.org`, `http://www.plain.example.org:8080`, `http://localhost:5001`,
`https://http.cat`, `https://https.example.com`, IDN hosts (`https://bücher.de` → `xn--bcher-kva-de`).
Must be refused: `https://example.comhttps://example.com`, `https://example.comhttps/`, `https://example.orghttp`,
`https://example.comhttps:`, `https://example.com:`, `https://example.com//x`,
`https://example.com/?next=https://evil.org`, `https://user:pw@example.com`, `https://example.com\@evil.org`,
`https://exa mple.com`, `https://intranet`, `https://example.123`, `https://example.com.`, `http://[::1]/`,
`ftp://x`. Sites already stored are not touched (the junk `example.comhttps` row from the Phase 1 test stays
until someone removes it from the database).

### P2.10 Shipped LinkedIn read plans

Three hand-written plans in `src/scraper0/site_plans/linkedin-com/`, seeded as drafts of `local` lookup actions on
`linkedin-com` (P2.7). Nobody contacts LinkedIn while building or testing them: the selectors come from knowledge of
LinkedIn's signed-in pages, prefer stable anchors (landmarks, headings, `href` shapes, visible text) with class-based
alternatives after them, and are proven against a synthetic LinkedIn-like site written for the tests
(`tests/fake_linkedin.py`). They may need adjusting at the human gate (A52): an edited JSON file becomes the action's
next draft on the next server start (seeding), which an admin locks.

Common to all three:
- `"mode": "lookup"`, no `auth`, no captcha, no upload; every URL is built from `{site.base_url}`.
- A `session` step right after the first `goto`, with `"key": "linkedin"`,
  `"sign_in": {"url": "{site.base_url}/login", "check_url": "{site.base_url}/feed/"}`, no `login` steps, and
  `logged_in` = visible any of `img.global-nav__me-photo`, `button.global-nav__primary-link-me-menu-trigger`,
  `#global-nav`, `header.global-nav` (timeout 15 s), **unless** `input#session_key` or `form.login__form` is
  visible. (Phase 2 also had `url_contains` entries `/authwall`, `/login`, `/uas/login`, `/checkpoint/` and
  `/signup` here; Phase 3 removed them because they matched inside slugs, e.g. `/company/loginradius/`, and the
  P3.5 `safety` block classifies those pages by path segment instead: see P3.1 "Session check".) `logged_in`
  keeps the semantics of [recipes.md](recipes.md): a visible target wins, and `unless` only answers "no" early
  while no target is visible. A security check page (`/checkpoint/`) therefore reports `runner_needs_login` only
  when it shows none of the global-nav selectors; one that still shows the nav is not detected and the plan fails
  its `found`/`expect` step (`plan_failed`), and the person resolves it in the runner window (A55).
- `expect` steps with the plan's own messages, so a missing page is `plan_failed` with a sentence, not a selector.
- Waits use `"wait_until": "domcontentloaded"` on gotos and `wait_for` on the anchors, never a fixed sleep longer
  than 2 s.

| Plan (action, entity) | Input | URL | Output (all strings or null unless stated) |
|---|---|---|---|
| `read_profile` (`profile`) | `profile` (required, ≤ 300 characters): a profile URL, `in/<handle>` or the handle alone; the accepted forms and the `normalize` pattern are in P3.1 "Profile and company inputs" (Phase 3 widened them); example `williamhgates` | `{site.base_url}/in/{input.profile}/` | `profile_url` (template `{site.base_url}/in/{input.profile}/`), `handle`, `name` (required), `headline`, `location`, `followers`, `connections`, `about`, `current_title`, `current_company` |
| `read_company` (`company`) | `company` (required, ≤ 300 characters): a company URL, `company/<slug>` or the slug alone; accepted forms and pattern in P3.1 "Profile and company inputs"; example `microsoft` | `{site.base_url}/company/{input.company}/about/` | `company_url` (template `{site.base_url}/company/{input.company}/`), `slug`, `name` (required), `tagline`, `overview`, `website`, `industry`, `company_size`, `headquarters`, `founded`, `specialties`, `followers` |
| `search_people` (`person`) | `keywords` (required, at most 200 characters; `normalize` pattern `(?s)(?P<value>.+)`, so a blank value is `required`); example `product manager bangalore` | `{site.base_url}/search/results/people/?keywords={input.keywords}&origin=GLOBAL_SEARCH_HEADER` with `"encode": true` | `keywords`, `results` (`type: list`, possibly empty): `[{"name", "profile_url", "headline", "location"}]`, at most 10 |

Steps and anchors (the generator writes the JSON; each target lists the alternatives in this order):
- **read_profile** (steps `open, session, found, top, scroll, about, experience, experience_group`): `open` goto →
  `session` → `found` expect visible `main h1` | `h1.text-heading-xlarge`
  (message "LinkedIn shows no profile at that address") → `top` extract in `main`: `name` css `h1` (required);
  `headline` css [`div.text-body-medium.break-words`, `main section div.text-body-medium`,
  `section div.text-body-medium`]; `location` css [`span.text-body-small.inline.t-black--light.break-words`,
  `main section span.text-body-small`, `section span.text-body-small`]; `followers`
  regex `([\d,.]+[KM]?)\s+followers`; `connections` regex `(\d+\+?)\s+connections` → `scroll` press `End`
  (optional, settle 500 ms, timeout 3 s: LinkedIn loads the lower sections lazily) → `about` extract (optional,
  3 s) in `section:has(#about)`: css [`div.inline-show-more-text span[aria-hidden='true']`,
  `div.display-flex.ph5.pv3 span[aria-hidden='true']`] → `experience` extract (optional, 3 s) in
  `section:has(#experience)`: `current_title` css [`li.artdeco-list__item div.t-bold span[aria-hidden='true']`,
  `li div.t-bold span`], `current_company` css [`li.artdeco-list__item span.t-14.t-normal span[aria-hidden='true']`,
  `li span.t-14 span`] → `experience_group` extract (optional, 500 ms; several roles grouped under one company) in
  `section:has(#experience) ul > li:first-child:has(li div.t-bold)`: `current_title` css
  [`li li div.t-bold span[aria-hidden='true']`, `li li div.t-bold span`], `current_company` css
  [`div.t-bold span[aria-hidden='true']`, `div.t-bold span`]. Output `current_title` and `current_company` are
  `first_of` [`vars.experience_group.…`, `vars.experience.…`].
- **read_company**: `open` goto → `session` → `found` expect visible `main h1` (message "LinkedIn shows no company
  at that address") → `top` extract in `main`: `name` css `h1` (required); `tagline` css
  [`p.org-top-card-summary__tagline`, `main h1 ~ p`, `h1 ~ p`]; `followers` regex `([\d,.]+[KM]?)\s+followers`; and by
  visible text, which is steadier than classes on the About tab: `overview` regex `Overview\s*\n\s*(.+)`, `website`
  regex `Website\s*\n\s*(\S+)`, `industry` regex `Industry\s*\n\s*(.+)`, `company_size` regex
  `Company size\s*\n\s*(.+)`, `headquarters` regex `Headquarters\s*\n\s*(.+)`, `founded` regex
  `Founded\s*\n\s*(\d{4})`, `specialties` regex `Specialties\s*\n\s*(.+)`.
- **search_people**: `open` goto (encode) → `session` → `loaded` any_of: wait for the result list
  (`ul.reusable-search__entity-result-list` | `div.search-results-container ul[role='list']`) | wait for the text
  `No results found` → `people` extract in `main`, `each` [`li.reusable-search__result-container`,
  `div.search-results-container ul[role='list'] > li:has(a[href*='/in/'])`] (`max` 10): `name` css
  [`span.entity-result__title-text a span[aria-hidden='true']`, `a[href*='/in/'] span[aria-hidden='true']`]
  (required), `profile_url` css [`span.entity-result__title-text a`, `a[href*='/in/']`] with `attr: "href"`,
  `url: true` (no `miniProfileUrn` or other query leaves the machine), `headline` css
  [`div.entity-result__primary-subtitle`, `div.t-14.t-black.t-normal`], `location` css
  [`div.entity-result__secondary-subtitle`, `div.t-14.t-normal:not(.t-black)`].

As built:
- The profile and company handle class allows percent-escapes (non-ASCII handles) but refuses an encoded `.`, `/`
  or `\`, so a handle cannot climb out of `/in/…/` or `/company/…/`. Phase 3 widened it (Unicode letters, `.`, `~`,
  `in/…` and `company/…` forms): P3.1 "Profile and company inputs".
- **search_people**'s `loaded` is one `wait_for` with three alternatives (the two list selectors, or the text
  `No results found`), and a blank (whitespace-only) `keywords` is refused as missing (`required`).
- Every `found` check also fails on the text "This page doesn't exist" (straight or curly apostrophe) and on a URL
  containing `/404/` (and, for `read_company`, `/company/unavailable`).

### P2.11 Dashboard

- `/app/runners`: the **Site sign-ins** column becomes real: one badge per site in `sessions`: `{site_id}: signed
  in` (green) or `{site_id}: signed out` (red), with `checked_at` as a tooltip; a signed-out badge of the viewer's
  own runner shows the hint `uv run scraper0 agent login {site_id}`; no sessions → "none yet". **Test your runner**
  lists every locked local action (render and plan). For a plan action it shows one field per property of
  `input_schema.properties.input.properties` (text for strings, number for numbers, a checkbox for booleans)
  instead of the URL field, and shows the output as formatted JSON (and the kept calls, if any) instead of the
  render details. `runner_needs_login` shows the hint; `runner_rate_limited` shows "try again in {n} s". The
  "Queue while offline" switch and the "Failures and repair" card stay labelled stubs.
- Sites list (`/app/sites`): a `local` badge on every action entry with `run_on: "local"`, and on the site when its
  `run_on` is `local`.
- Site page (`/app/sites/{site_id}`): a "Runs on" select (cloud | local) and a **Local runner pacing** form
  (minimum seconds between reads, reads per person per day, with the built-in limits shown beside them) for tenant
  admins (read-only text for others), both saved through `PATCH /v2/sites/{site_id}`; the action panel shows a
  `local` badge and, for admins, a "Runs on" select saved through `PATCH …/actions/{name}`. A 422 shows its message
  inline.

### P2.12 WebSocket guard (decided)

Kept as it is (A47), for plan jobs and the sign-in tab too: the guard that a page cannot open a socket to an address
inside the person's network outweighs the detection risk. LinkedIn's reads do not depend on its realtime channel
(messaging and notifications); with the mock in place the profile, company and search pages render from their HTTP
responses. The human gate watches for one thing: a security check or a broken page on LinkedIn that a normal Chrome
window does not get. If that happens, the follow-up is a CDP-level guard of the handshake (a recorded follow-up in
[roadmap.md](roadmap.md)), not removing the guard.

### P2.13 Zero AI, proved

- The agent's import set (P2.8) has no AI module, client or prompt builder.
- `ActionRunner` on the runner gets `ai=None`, and `local_problem` refuses any plan with an AI step before the
  browser is touched (`invalid_plan` on the runner; refused at lock and at `PATCH` on the server).
- `complete` refuses a plan result whose `stats.ai_calls` is not 0 (`invalid_result`); a local job's result has no
  `ai` block. The end-to-end tests assert both.

## Phase 3: LinkedIn reads for sales0

Phase 3 makes scraper0 a second backend for sales0's LinkedIn reads ([sales0-integration.md](sales0-integration.md)).
Three new lookup plans on `linkedin-com`, run only on the named person's runner with zero AI, cover what sales0's
worker reads: `search_posts` (one keyword search pass with scrolling, "see more" and post permalinks),
`recent_activity` (a person's or a company's recent posts) and `company_page_text` (a company page as visible text).
`read_profile`, `read_company` and `search_people` stay and gain the same safety rules. Around them: randomised
pacing inside a call, LinkedIn's safety pages as first-class stops with cool-downs enforced by the server, a daily
**page-load budget** per person in place of Phase 2's 80 reads a day, and calls that run for minutes through the job
API. The reference behaviour is sales0's worker (`sales0/scraper/`: `search.py`, `parsing.py`, `permalink.py`,
`detection.py`, `profile_watch.py`, `company_page.py`, `pacing.py`), read, never changed. Everything in Phases 1 and
2 stays as written above unless this section changes it. Build slices and the gate: [roadmap.md](roadmap.md)
"Phase 3".

### P3.1 The three new actions

Shipped in `src/scraper0/site_plans/linkedin-com/` and seeded as draft version 1 of `local` lookup actions, like
P2.10 (`sites.PLAN_ACTIONS` gains `("https://www.linkedin.com", "search_posts", "post", "search_posts", "local")`,
`(…, "recent_activity", "post", "recent_activity", "local")`, `(…, "company_page_text", "company_page",
"company_page_text", "local")`). Common to all three: everything "Common to all three" of P2.10 says (lookup, no
auth, URLs from `{site.base_url}`, the same `session` step after the first goto, `domcontentloaded` gotos, no fixed
wait over 2 s), plus `"pace": {"min_ms": 3000, "max_ms": 9000}` and the LinkedIn `safety` block of P3.5.

| Action (entity) | Input | Page | Output |
|---|---|---|---|
| `search_posts` (`post`) | `keywords` (required, ≤ 200 characters, normalised like `search_people`'s); `date_posted` (enum `past-24h`, `past-week`, `past-month`; default `past-week`); `sort` (enum `date_posted`, `relevance`; default `date_posted`); `max_posts` (integer 1–80, default 20); `max_scrolls` (0–20, default 20); `max_expands` (0–40, default 40); `max_permalinks` (0–15, default 15) | `{site.base_url}/search/results/content/?keywords={input.keywords}&datePosted=%22{input.date_posted}%22&sortBy=%22{input.sort}%22&origin=FACETED_SEARCH`, `encode: true` | a FeedResult (P3.2) plus `keywords`, `date_posted`, `sort` and `page_loads` |
| `recent_activity` (`post`) | exactly one of `profile` (`read_profile`'s normalize) or `company` (`read_company`'s normalize); `max_posts` (1–15, default 15); `max_scrolls` (0–20, default 20); `max_expands` (0–40, default 40) | `{site.base_url}/in/{input.profile}/recent-activity/all/` or `{site.base_url}/company/{input.company}/posts/` | a FeedResult plus `profile`, `company`, `activity_url` (= `search_url`) and `page_loads`. No menu is ever opened (`max_permalinks` is fixed at 0 in the plan) |
| `company_page_text` (`company_page`) | `company` (`read_company`'s normalize) | `{site.base_url}/company/{input.company}/` | `company`, `company_url` (template `{site.base_url}/company/{input.company}/`), `title` (≤ 300 characters), `url` (the final URL), `text` (the visible text of `main`, else `body`: whitespace collapsed per line, blank and repeated lines dropped, ≤ 20,000 characters; required, message "the company page had no readable text"), `page_loads` |

Steps:
- **search_posts** (`run_timeout_s` 900, `safety.http_error` `stop`): `open` goto → `session` → `posts` collect
  (collector `feed_posts`, `into: "feed"`, `limits`: `max_posts`, `max_scrolls`, `max_expands`, `max_permalinks`
  from the inputs, and fixed `no_growth_scrolls` 2, `permalink_misses` 3, `growth_wait_ms` 2500, `content_wait_ms`
  15000; `selectors` as in P3.3). Output fields come `from` `vars.feed.*`, `page_loads` `from` `usage.page_loads`.
- **recent_activity** (`run_timeout_s` 600, `safety.http_error` `stop`, `inputs_one_of: [["profile", "company"]]`):
  `open_profile` goto with `when: {"input": "profile"}` → `open_company` goto with `when: {"input": "company"}` →
  `session` → `posts` collect (`feed_posts`, `max_permalinks` 0, otherwise as search_posts).
- **company_page_text** (`run_timeout_s` 120, `safety.http_error` `continue`): `open` goto → `session` → `found`
  expect that fails on the text "This page doesn't exist" (straight or curly apostrophe) and on a URL containing
  `/404/` or `/company/unavailable` (P2.10 "As built"; message "LinkedIn shows no company at that address") →
  `scroll` (`do: "scroll"`,
  `px: [500, 1000]`, `times: 1`: the recent posts render lazily) → `rest` pace (`min_ms` 500, `max_ms` 1300) →
  `page` extract (target alternatives `main`, `body`; fields `text` `{"text": true, "whitespace": "lines",
  "max_chars": 20000, "required": true}`, `title` `{"page": "title", "max_chars": 300}`, `url` `{"page": "url"}`).
  It clicks nothing and opens one page, as sales0's `read_company_page`.

**Profile and company inputs** (all five plans that take one: `read_profile.profile`, `recent_activity.profile`;
`read_company.company`, `recent_activity.company`, `company_page_text.company`). Each is a string of at most 300
characters with one `normalize` pattern (case-insensitive), the same text in every plan:

```
profile: (?i)^(?:(?:(?:https?://)?(?:[a-z]{1,3}\.)?(?:www\.)?linkedin\.com/|/)?in/|(?!in/)(?=(?:SLUG){3,100}/?(?:[?#].*)?$))(?!\.+(?:[/?#]|$))(?P<value>(?:SLUG){3,100})(?:[/?#].*)?$
company: the same with company/ in place of in/ (both places) and {2,100} in place of {3,100} (both places)
SLUG   = [\w\-.~\u0300-\u036f]|%(?!2e|2f|5c)[0-9a-f]{2}
```

- **Slug character:** a Unicode letter, digit or `_` (`\w`), a combining mark U+0300–U+036F, `-`, `.`, `~`, or a
  `%XX` escape other than `%2e`, `%2f`, `%5c` (either case). Length 3–100 for a profile handle, 2–100 for a company
  slug. A slug of dots only (`.`, `..`, …) is refused. The value is kept as typed (no case folding, no decoding),
  and it is a fixed point of the pattern (P2.2).
- **Accepted profile forms:** the bare handle, optionally followed by `/`, then `?…` or `#…`; `in/<handle>` or
  `/in/<handle>` with any trailing path, query or fragment; a LinkedIn URL: optional `http://`/`https://`, an
  optional 1–3 letter subdomain (`m.`, `in.`, …), optional `www.`, `linkedin.com/in/<handle>`, then any trailing
  path (`/recent-activity/all/`, `?trk=…`). Company forms are the same with `company/`.
- **Refused**, 422 `invalid_input` with `<field>: invalid value`: a bare `x/y` (including `acme/about` and
  `school/acme`); `in/…` given as a company and `company/…` given as a profile; a slug shorter than the minimum;
  dot traversal (`..`, `in/../feed`); any other host, including `linkedin.com.evil.org` and
  `evil.org/in/<handle>`; spaces, backslashes, zero-width characters, and encoded traversal (`%2e`, `%2f`, `%5c`).
- Decoded Unicode (`josé-garcía`) is accepted as is: Chromium percent-encodes the path on the wire. Output URL
  fields built from the goto string (`profile_url`, `company_url`, `search_url`/`activity_url`) then show the
  Unicode form (accepted limit, [roadmap.md](roadmap.md) "Deferred follow-ups recorded by the Phase 3 spec").

**Session check.** All six LinkedIn plans' `session.logged_in.unless` keeps only the login-form markers
(`input#session_key`, `form.login__form` visible). The Phase 2 `url_contains` entries (`/authwall`, `/login`,
`/uas/login`, `/checkpoint/`, `/signup`) are gone: as substrings they matched inside slugs (`/company/loginradius/`
read as signed out). Sign-in, authwall and checkpoint pages are classified by the P3.5 `safety` URL rules, which
look at whole path segments (`first_segment`, `path_prefix`), before the session step runs.

### P3.2 FeedResult, Post and the mapping onto sales0

The `feed_posts` collector (P3.3) returns a **FeedResult**, kept as `vars[into]`; the plans copy its fields to
their output. Every field maps 1:1 onto sales0's `KeywordScrapeResult` (one pass) and `ScrapedPost`
(`sales0/scraper/types.py`); the adapter is in [sales0-integration.md](sales0-integration.md).

| FeedResult field | Type | Meaning | sales0 `KeywordScrapeResult` |
|---|---|---|---|
| `search_url` | str | the page the run opened (the job's goto URL) | each post's `search_url` |
| `posts` | [Post] | DOM order, deduplicated by `source_ref`, at most `max_posts` | `posts` |
| `cards_found` | int | cards the winning strategy found (or SDUI list items when none) | `cards_found` |
| `no_results` | bool | the "no results" marker was on the page | `no_results` |
| `drift_warning` | bool | 0 posts parsed while cards were found or no "no results" marker | `drift_warning` |
| `strategy` | `sdui` \| `urn` \| `listitem` \| `none` | which card strategy won | `strategy` |
| `scrolls`, `expanded`, `parse_errors` | int | scrolls made, "see more" clicks made, cards that could not be parsed | same names |
| `field_misses` | {str: int} | optional field → posts missing it (`text`, `truncated` included), non-zero only | `field_misses` |
| `permalink_attempts`, `permalinks_found` | int | "Copy link to post" attempts and hits (a short link is a hit) | same names |
| `short_links` | int | hits that copied a link off LinkedIn (`lnkd.in`), kept in `raw_card.copied_url` | (adapter resolves them) |
| `stop_reason` | `cap` \| `no_growth` \| `max_scrolls` \| `no_results` \| `drift` \| `deadline` | why the pass ended; `deadline`: the call's own time limit was near, so scrolling stopped early | `stop_reason` (`deadline` → `max_scrolls`) |
| plan output `page_loads` | int | `usage.page_loads` of the run | `page_loads` |

| Post field | Type | Meaning | sales0 `ScrapedPost` |
|---|---|---|---|
| `source_ref` | str | `urn:li:activity\|ugcPost\|share:N` when known (own URN, a post link, a copied link, else the single URN the card's links and HTML name), else `ck:<component key>` (≤ 200 characters) | `source_ref` |
| `url` | str | in order: the post permalink, a copied same-site post link, the author's profile, the search page | `url` |
| `link_kind` | `post` \| `profile` \| `search` \| `other` | what `url` points at | `link_kind` |
| `author_name`, `author_headline` | str \| null | whitespace collapsed | same names |
| `author_profile_url` | str \| null | absolute, no query or fragment | `author_profile_url` |
| `posted_relative` | str \| null | normalised ("2d", "3h"; "Edited" and separators dropped) | `posted_relative` |
| `posted_date` | ISO date \| null | `posted_relative` against the Asia/Kolkata date of the run | `posted_date` (`date.fromisoformat`) |
| `text` | str | the post text, whitespace normalised keeping lines, "…more" toggles dropped | `text` |
| `search_url` | str | as FeedResult | `search_url` |
| `truncated` | bool | the card still had an unexpanded "see more" | `truncated` |
| `raw_card` | object \| null | below | `raw_card` |

`raw_card` keys (each optional, as `sales0.scraper.parsing.raw_card_of`): `inner_text` (≤ 20,000 characters),
`reactions`, `comments`, `reposts` (int) with `reactions_raw`, `comments_raw`, `reposts_raw` (≤ 20 characters),
`links` (≤ 25 strings of ≤ 500), `hashtags` (≤ 30), `images` (int), `has_video` (bool), `outer_html` (only when the
card's HTML is ≤ 20,000 characters; redacted with `Redactor.html`, P3.9), `outer_html_len` (int), `strategy`,
`card_index`, `menu_label`, `component_key`, `post_href`, `author_profile_url`, `author_headline`, `via` (field →
which selector found it, ≤ 30 entries); and two keys sales0's dict does not have yet: `copied_url` (what "Copy link
to post" copied when it was not used as `url`, e.g. an `lnkd.in` short link, query and fragment dropped) and
`trimmed: true` (set when `outer_html` or `inner_text` was dropped to fit the size cap, P3.9).

### P3.3 The `feed_posts` collector

**Why a collector and not more plan steps (A56).** Reading a LinkedIn result card well takes sales0's proven
algorithm: three card strategies tried in order (outermost SDUI posts, URN attributes and post links, role=listitem
cards with post markers), the longest text candidate outside excluded containers, author lines filtered by a skip
pattern, URNs found in links and HTML only when exactly one post is named, the "see more" toggle per card, and
"Copy link to post" matched to its card by component key. Expressing that as plan steps would turn the plan language
into a programming language, and fidelity on the real site is what the live gate tests. So the algorithm is one
vetted module, ported from sales0, and the plan stays the place where everything site-specific lives:

- `src/scraper0/core/collectors/feed_posts.py` holds the algorithm (its in-page JavaScript as string constants, and
  the pure parsing of `sales0.scraper.parsing.post_from_raw`, `raw_card_of`, `card_post_urn`, `clean_text`,
  `relative_time.normalize_relative`/`parse_relative`, `urls.canonical_post_url`/`urn_from_href`/`link_kind_of`).
  It contains **no selector, label, path or URL of LinkedIn**: a test fails if the module's text contains
  `linkedin`, `data-view-name`, `componentkey`, `feed-`, `/feed/update`, `/posts/`, `/in/`, `lnkd`, `urn:li` or
  `Copy link` (case-insensitive). Every one of those comes from the step.
- The step: `{"id": "posts", "type": "collect", "collector": "feed_posts", "into": "feed", "limits": {…},
  "selectors": {…}}`. `selectors` must hold exactly these keys (the names of `sales0/scraper/selectors.py`,
  lower-cased; strings are CSS selectors unless the name ends in `_re`, a JavaScript- and Python-compatible regex,
  or `_text`/`_prefix`/`_exact`, plain text): `sdui_post`, `sdui_listitem`, `sdui_listitem_key_re`, `key_attr`,
  `sdui_actor`, `sdui_text` (list), `sdui_expand`, `sdui_text_exclude` (list), `sdui_control_menu`,
  `sdui_scroll_container`, `listitem_card`, `listitem_post_markers` (list), `listitem_text` (list),
  `listitem_menu`, `listitem_menu_label_re`, `listitem_key_prefix_re`, `urn_attributes` (list of attribute names),
  `urn_prefixes` (list), `post_links` (list), `card_containers`, `feed_update_href_re`, `posts_slug_href_re`,
  `any_urn_re`, `urn_re`, `author_anchor`, `author_name_in_anchor` (list), `author_aria_label_strip` (list of
  text), `legacy_author_name`, `legacy_author_profile_link`, `legacy_author_headline`, `legacy_relative_time`,
  `headline_skip_re`, `text_selectors` (list), `relative_time_short_re`, `relative_time_long_re`,
  `see_more_aria` (list), `see_more_text_candidates`, `see_more_text_re`, `see_more_exclude_re`,
  `legacy_see_more`, `legacy_no_results`, `no_results_text_tags`, `no_results_prefix`, `no_results_exact`,
  `control_menu_trigger_label_re`, `copy_link_text`, `doc_menu`, `reshare_marker`, `short_link_hosts` (list of
  host names), `source_ref_key_max_len` (int), and the URL shapes sales0 keeps in `urls.py`: `permalink_template`
  (`"{base}/feed/update/{urn}/"`), `post_path_markers` (list: `"/feed/update/"`, `"/posts/"`),
  `profile_path_prefixes` (list: `"/in/"`, `"/company/"`), `search_path_prefixes` (list: `"/search/"`). The shipped
  values are sales0's (today's LinkedIn), unchanged.
- `limits` (each an integer, or a template such as `"{input.max_posts}"` rendered then converted; the collector
  clamps every value into its own bounds, whatever the plan says):

  | Limit | Bounds (min–max, default) | Meaning |
  |---|---|---|
  | `max_posts` | 1–100, 20 | posts kept; also the card target of the scroll loop |
  | `max_scrolls` | 0–30, 20 | scroll gestures |
  | `no_growth_scrolls` | 1–5, 2 | scrolls in a row with no new card that end the loop |
  | `growth_wait_ms` | 500–10000, 2500 | how long a scroll waits for more cards (polled every 250 ms; the first idle scroll waits twice this) |
  | `content_wait_ms` | 1000–30000, 15000 | how long the first content (cards, the "no results" marker, a captcha, login or authwall marker) may take |
  | `max_expands` | 0–60, 40 | "see more" clicks |
  | `max_permalinks` | 0–20, 15 | "Copy link to post" attempts; 0 installs no clipboard hook and opens no menu |
  | `permalink_misses` | 1–5, 3 | misses in a row that end permalink capture |

**What a run does** (sales0's `_scan_pass`, `_expand`, `extract_raw_cards`/`parse_cards` and
`capture_permalinks`, in that order, through the engine's services of P3.4):
1. Wait up to `content_wait_ms` for the first content, then `checkpoint()`, then a light extract (below) of the
   cards already there, `publish`ed.
2. **Scroll loop**, while there are cards and fewer than `max_posts` of them and fewer than `max_scrolls` scrolls:
   `pace("action")`; move the mouse over `sdui_scroll_container` when it is on screen; `wheel(randint(700, 1400))`;
   wait for the card count to grow (latch checked on every poll); `checkpoint()`. Growth resets the idle count and
   runs a **light extract** (the card fields without the `raw_card` extras, in the page only) whose parsed posts are
   `publish`ed; no growth adds one, and `no_growth_scrolls` idle scrolls end the loop. (sales0's "one more idle
   scroll in later passes after a slow one" spans passes, so it stays in sales0.) `stop_reason`: `cap`,
   `max_scrolls` or `no_growth`.
3. **Expand**: the "see more" toggle of each of the first `min(max_posts, cards)` cards (never an `a[href]`, never
   an element whose `aria-label` matches `see_more_exclude_re`), at most `max_expands`: `pace("short")`, click
   (3 s limit), `checkpoint()`. A card that does not expand is read as it is.
4. **Extract and parse** (full: with the `raw_card` extras), dedupe by `source_ref`, cap at `max_posts`,
   `publish`.
5. **Permalinks**, when `max_permalinks` > 0, for posts without a URN that have a component key and a control menu,
   in page order: install the clipboard hook once; per card `pace("action")`, find its menu trigger (by component
   key; by position only when the trigger's label and the post's first 30 characters match what was extracted), scroll
   it to the centre and hover (jittered waits), click, `checkpoint()`, `pace("short")`, wait up to 2 s for the
   visible element whose trimmed text equals `copy_link_text`, click it, `checkpoint()`, read the copied string
   (polled up to 1.5 s), `pace("short")`, press Escape, `checkpoint()`. A copied same-site post link becomes the
   post's permalink (URN → `{base}/feed/update/<urn>/`, else the path without query); any other http(s) string
   (an `lnkd.in` short link) is kept in `raw_card.copied_url` and counted in `short_links`; both are hits. A card
   that left the DOM is skipped (neither attempt nor miss); `permalink_misses` misses in a row, or the page's path
   changing, end the capture. Posts that got a link are re-derived (`url`, `link_kind`, and `source_ref` when the
   link carries a URN; a duplicate ref is dropped), and `publish`ed.
6. **Deadline**: before each scroll, expand and permalink attempt, when `time_left()` is under 60 s that phase and
   every later interactive phase are skipped, the extract still runs, and `stop_reason` becomes `deadline`.
7. **Drift**: 0 posts while `cards_found` > 0 or no "no results" marker → `drift_warning: true`, `stop_reason`
   `drift`. `cards_found == 0` with the marker → `no_results`.

It never navigates, opens a tab, types, or clicks anything but a "see more" toggle, a post's menu trigger, the
"Copy link to post" item and Escape; never makes a request of its own and never follows a short link (A67). The
**clipboard hook** (`CLIPBOARD_HOOK_JS`, idempotent) is installed in the page only when a permalink capture runs,
and covers every in-page way a page script writes the clipboard:
- `navigator.clipboard` becomes a recorder object;
- `Clipboard.prototype.writeText`, `write`, `readText` and `read` are replaced too, so a clipboard object the page
  cached before the hook is caught (`writeText(t)` records `String(t)`, `write(items)` records each item's
  `text/plain`, both resolve; reads resolve empty);
- `document.execCommand("copy" | "cut")` dispatches a recorder event (never a real one) and records what a `copy`
  handler set through `clipboardData.setData`, else the current selection, and returns true; other commands go to
  the original;
- a capturing `copy`/`cut` listener on `window` (for a copy the browser itself started) records the text set on
  that event's `clipboardData`, falling back to the selection, and calls `preventDefault()`, so the browser writes
  nothing.

The originals are kept only so they can be put back (`RESTORE_CLIPBOARD_JS`); none is ever called for a copy, a cut
or a read. Under these hooks LinkedIn's "Copy link to post" does not write the OS clipboard and nothing reads it.
Accepted limits: the hooks are in-page JavaScript, so a page script could in principle bypass them (for example
through a fresh frame's clipboard object) and reach the real clipboard; and a page script that fingerprints
`navigator.clipboard` could see the hook, as in sales0.

```python
# scraper0/core/collectors/feed_posts.py
SELECTOR_KEYS: frozenset[str]                     # the keys above
LIMITS: dict[str, tuple[int, int, int]]           # name → (min, max, default)
def validate(step: dict) -> None                  # PlanError: a missing or unknown selector key, a bad regex, a limit that is neither an int nor a template
def collect(env: CollectEnv) -> dict              # → FeedResult; LocalStop from env passes through unchanged
def parse_cards(raws: list[dict], base_url: str, today: date, cap: int, search_url: str, sel: dict) -> dict
    # pure: {posts, parse_errors, cards_found, field_misses, strategy} (tests feed it raw dicts)
```

### P3.4 Plan language and engine additions

All optional and backward compatible (A42 still holds: a plan without them validates and runs as before). A plan
that uses any of them is **level 2** (`action_plans.plan_level(plan) -> 1 | 2`): only an agent that declares level 2
may run it (P3.8).

| Addition | Meaning |
|---|---|
| plan `"pace": {"min_ms", "max_ms"}` | Before every page action of a local run (goto, click, fill, select, check, press, scroll, and a collector's `pace("action")`) the runner waits a random time, uniform in [min_ms, max_ms]; a collector's `pace("short")` waits a quarter of that. Integers, 500 ≤ min_ms ≤ max_ms ≤ 60000, else `PlanError`. The wait is taken in slices of at most 250 ms, between which the safety latch, the cancel flag and the run's deadline are checked. Not a fixed wait: the 2 s cap of P2.10 applies to `wait` and `settle_ms`, not to pace. |
| step `{"type": "pace", "min_ms"?, "max_ms"?}` | One such wait now; bounds as above, defaulting to the plan's (`PlanError` when there is neither). |
| plan `"safety": {…}` | The safety rules of P3.5, checked before and after every navigation and after every scroll and click. |
| plan `"run_timeout_s": n` | A local run's own limit, 30–900 (default 90 = A54). The server queues it as `options.timeout_s`. |
| input `"minimum"`, `"maximum"` | For `integer` and `number` inputs: `check_inputs` refuses a value outside them (`{name}: must be from {min} to {max}`); `schemas` exposes them. |
| plan `"inputs_one_of": [["a", "b"], …]` | `check_inputs` requires exactly one of each group (`one of a, b is required` / `only one of a, b may be given`). |
| browser `"do": "scroll"`, `"px": [lo, hi]`, `"times"`: 1–5, `"hover"`?: css | `times` scroll gestures of a random `px` distance each (an eased gesture of 3 to 6 wheel steps 25 to 150 ms apart, sales0's `Pacer.scroll_steps`), with the mouse over `hover` when it is on screen; pace before each, a safety check after each. Counts in `usage.scrolls`. |
| step `{"type": "collect", "collector", "into"?, "limits", "selectors"}` | Runs a registered collector (P3.3) on the run's page with the services below; its result is `vars[into]` (default the step id). Only a local run can run it: `cloud_problem` returns "it has a collect step (local runners only)". At most 2 collect steps. |
| extract field `"whitespace": "collapse" \| "lines"` | `collapse`: every run of whitespace (newlines too) becomes one space, trimmed. `lines`: whitespace collapsed inside each line, blank lines and a line equal to the one before dropped. Applied before `max_chars` and before `required` is checked; works in `each` rows too. |
| extract field `"max_chars": n` | 1–100000: the value is cut to `n` characters. |
| extract field `"page": "title" \| "url"` | The page's title, or its current URL (redacted later like every output). |
| output `"type": "dict"` | The value (an object) is passed through; schema `object`. |
| output `"from": "usage.page_loads"` (and `usage.scrolls`, `usage.expands`, `usage.menus`) | The run's usage counters (P3.6), readable by outputs. |

**Counting, budget and partial output in `run_in_context`.** `ActionRunner` gains keyword arguments
`budget_page_loads: int | None = None` (None: no budget), `pace_scale: float = 1.0` (clamped to [0.01, 1.0]; it
multiplies every pace and jitter, tests and `--pace-scale` only) and `rng: random.Random | None = None`, and an
attribute `usage = {"page_loads", "scrolls", "expands", "menus"}`. A goto, in order: the latch and the session
cookie are checked (P3.5); if `usage.page_loads` already equals the budget the run stops with
`LocalStop("page_budget", …)`; pace; `usage.page_loads += 1` (counted when attempted: a failed load still reached
the site); `page.goto`, keeping the main document's response status; `after_goto` (the agent's on-site check); then
the full safety check with that status. `LocalStop` gains `partial: dict | None`: when a run stops after a page
loaded (any `LocalStop` raised by the safety rules, the budget or a collector, and a cancel), `run_in_context` sets
it to the output built leniently from what was gathered (a collector's last `publish`, `required` not enforced,
a value that cannot be built left null) before re-raising. `usage` is set however the run ends.

```python
# scraper0/core/action_plans.py (additions)
def plan_level(plan: dict) -> int                      # 2 when any P3.4 addition is used, else 1
def nav_upper_bound(plan: dict, input: dict, site: dict) -> int
    # the page loads one run can make: the URLs static_goto_urls renders, plus every goto whose template uses
    # vars.* or output.*; at least 1. (A goto left out for a missing optional input does not count.)
@dataclass
class CollectEnv:                                      # what a collector gets; every callable runs on the browser thread
    page: object; base_url: str; page_url: str; today: date          # page_url: the URL of the run's last goto
    limits: dict[str, int]; selectors: dict
    pace: Callable[[str], None]            # "action" | "short"; raises PlanError("…ran out of time") / stops on cancel
    jitter_ms: Callable[[int], int]        # base × U(0.6, 1.6) × pace_scale
    randint: Callable[[int, int], int]
    wheel: Callable[[int], None]           # one eased scroll gesture of about px pixels; latch checked between steps; counts a scroll
    wait_ms: Callable[[int], None]         # a short wait that pumps page events; latch checked after it
    checkpoint: Callable[[], None]         # latch, then the full safety check of the page as it is (LocalStop)
    latch: Callable[[], None]              # latch only (cheap; for polls)
    count: Callable[[str], None]           # "expands" | "menus"
    time_left: Callable[[], float]         # seconds before the run's own deadline
    note: Callable[[str, dict], None]      # a progress note (redacted and sent by the agent)
    publish: Callable[[dict], None]        # the result so far: vars[into] when the run stops early
# scraper0/core/collectors/__init__.py
def register(name: str, module) -> None     # tests
def validate(step: dict) -> None            # unknown collector → PlanError; else the collector's own validate
def run(step: dict, env: CollectEnv) -> dict   # lazy import ("feed_posts" → scraper0.core.collectors.feed_posts)
# scraper0/core/pace.py (standard library only)
class Pacer:                                # sales0's Pacer, in milliseconds, with an injected rng and sleep
    def __init__(self, min_ms: int, max_ms: int, rng=None, scale: float = 1.0): ...
    def delay_ms(self) -> int; def short_ms(self) -> int; def jitter_ms(self, base: int) -> int
    def scroll_steps(self, total_px: int) -> list[tuple[int, int]]    # (delta_px, wait_ms_after)
```

`validate` refuses a malformed `pace`, `safety`, `collect` step (through `collectors.validate`) or new field option
with a `PlanError` naming it. `describe` lists `collect`, `pace` and `scroll` steps. Pace, safety, the page budget
and usage apply to `run_in_context` (a local run) only: the cloud runner (`run`) ignores `pace` and `safety`, as it
ignores `capture`, and never sees a `collect` step (`cloud_problem`). A `pace` step and a `scroll` step run on the
cloud as a plain random wait and a plain scroll.

### P3.5 Safety stops

**Detection** follows sales0's `detection.py`, as data in the plan (`core/safety.py`, standard library only, reads
the page through Playwright calls passed in):

```json
"safety": {
  "session_cookie": "li_at",
  "same_site": "domain",
  "rate_limit_statuses": [429, 999],
  "throttle_403_paths": ["/voyager/api/"],
  "url_rules": [
    {"kind": "captcha",    "segment_contains": "captcha"},
    {"kind": "logout",     "first_segment": ["login", "login-submit", "uas", "authwall", "signup", "signin", "reg"]},
    {"kind": "logout",     "path_prefix": ["/checkpoint/lg/", "/checkpoint/rm/sign-in-another-account", "/m/login"]},
    {"kind": "checkpoint", "first_segment": ["checkpoint"]}],
  "markers": {"captcha": ["iframe[src*='captcha' i]", "iframe[src*='recaptcha']", "iframe[src*='arkoselabs']",
                          "iframe[src*='funcaptcha']", "iframe[title*='captcha' i]", "#captcha-internal",
                          "form[action*='captcha']"],
              "logout": ["input#username", "input[name='session_key']", "form[action*='login']", ".authwall",
                         "[data-test-id*='authwall']", "#authwall"]},
  "http_error": "stop"
}
```

- `same_site`: `origin` (default: the same-site rule against `base_url`) or `domain` (any host equal to the
  base host without one leading `www.`, or ending in `.` + it, so a 429 on any `*.linkedin.com` call counts; for the
  fixture's `127.0.0.1:<port>` both mean that exact origin). URL rules and latches apply to same-site URLs only;
  where a top-level page ends off the site is `off_site_redirect` as before.
- **Classifier** (first match): the document status is in `rate_limit_statuses` → `rate_limited`; a `captcha`
  marker → `captcha`; the URL rules in order (path lower-cased; `first_segment` the first path segment,
  `path_prefix` a prefix, `segment_contains` any segment containing it); `session_cookie` missing (no non-empty,
  unexpired cookie of that name for `base_url`; its value is never read beyond that) → `logout`; a `logout` marker →
  `logout`; status ≥ 400 → `http_error`; else ok.
- **Latches**, attached for the run and removed at its end: the context's `response` event (a same-site response
  with a status in `rate_limit_statuses`, or 403 under a `throttle_403_paths` prefix → `rate_limited`) and the main
  frame's `framenavigated` (a URL rule → its kind). The first latch wins and is never cleared within the run.
- **When:** before the first goto, only the session cookie (missing → `runner_session_missing`, nothing opened);
  before every goto, latch and cookie (missing → `logout`); after every goto, latch then the classifier with the
  document status; after every scroll, click, "see more", menu action and Escape, latch then the classifier without
  a status; on every poll of a wait (pace, growth, menu item, copied text), the latch. A verdict other than ok stops
  the run at once, with nothing more done on the page (no click, no scroll, no navigation); an `http_error` stops it
  only when `http_error` is `stop` (else the plan's own steps decide, as in Phase 2).

**Codes** (each a `LocalStop` with `evidence = {"url", "title"?}` of the page, redacted; the server derives the
kind from the code and never trusts a kind the runner sends):

| Code | Kind | `/v2` | Cool-down (person + site) | `runners.sessions` |
|---|---|---|---|---|
| `runner_session_missing` | `session_missing` | 503 | none | `logged_out` |
| `runner_needs_login` | `logout` (a sign-in or authwall URL or marker, the cookie gone mid-run, or Phase 2's session check) | 503 | 5 min, cleared by `agent login` reporting `ok` | `logged_out` |
| `site_checkpoint` | `checkpoint` | 503 | 5 min | unchanged |
| `site_captcha` | `captcha` | 503 | 15 min | unchanged |
| `site_rate_limited` | `rate_limited` | 503 | 15 min | unchanged |
| `site_http_error` | (none: the document answered ≥ 400, with `http_error: stop`) | 422 `action_failed` | counts toward the error streak (P3.6) | unchanged |
| `page_budget` | (none: a goto beyond the job's budget) | 429 `runner_rate_limited`, `limit: "page_loads"` | no | unchanged |

Messages, written by the runner: "linkedin-com showed a security check (checkpoint) at /checkpoint/challenge/: the
runner stopped at once and opened nothing more. Resolve it in the runner's window." (and "a captcha", "a rate limit
(HTTP 429)", "a sign-in page"). The stored job keeps the runner's words: a polled job's `error` (`GET /v1/jobs/{id}`)
has no pause text, and its `result.safety` is `{"kind", "url", "cooldown_until"}` with no `retry_after_s` (compute
it from `cooldown_until`). Only the `/v2` 503 message has the pause appended, as `"<runner's message> (this
person's linkedin-com reads are paused until 14:05 India time)"`, and only while the pause is still running. The
`/v2` 503 body: `{"error": {"code", "message", "job_id", "safety": {"kind", "url",
"cooldown_until", "retry_after_s"} | null, "partial": {"output"} | null, "usage": {…} | null}}`: the three keys are
always sent, null when absent (`retry_after_s` is null when no pause is left), with a `Retry-After` header when
there is a cool-down.

The three Phase 2 plans gain the same `safety` block (`http_error: "continue"`) and `pace`, as their next draft
versions: a LinkedIn security check page is now `site_checkpoint` whether or not it shows the nav (A55 superseded,
A62), and a logged-out redirect is still `runner_needs_login`.

### P3.6 Page budget, pacing and cool-downs (P2.5 reworked)

What counts (A57): `usage.page_loads` is the number of top-level navigations the runner started (plan gotos,
counted when attempted). Scrolls, "see more" clicks and menu operations are counted in `usage` (`scrolls`,
`expands`, `menus`), capped per call by the plan, and are not page loads. A render job (the Phase 1 render type) is
one page load: it reserves 1 and its `local` carries `"budget": {"page_loads": 1, "day"}` like a plan job, so it is
refunded when never claimed (below) and charged 1 otherwise; a render reports no `usage`, so a claimed render is
never refunded or charged extra.

```python
# scraper0/services/pacing.py (changes)
@dataclass(frozen=True)
class Limits:
    min_interval_s: int
    daily_cap: int                          # calls per person per site per day
    daily_page_loads: int = 10_000          # page loads per person per site per day
BUILTIN = {"linkedin-com": Limits(20, 2000, 2000)}       # was Limits(20, 80)
DEFAULT = Limits(0, 1000, 10_000)
COOLDOWN_S = {"rate_limited": 900, "captcha": 900, "checkpoint": 300, "logout": 300, "error_streak": 900}
SAFETY_KIND = {"site_rate_limited": "rate_limited", "site_captcha": "captcha", "site_checkpoint": "checkpoint",
               "runner_needs_login": "logout", "runner_session_missing": "session_missing"}
STREAK_CODES = {"site_http_error", "job_timeout"}; STREAK_LIMIT = 5

def reserve(user_id, site_id, limits, at=None, page_loads: int = 1) -> dict     # → {"page_loads": n, "day": "YYYY-MM-DD"}
def settle(s, user_id, site_id, budget: dict | None, used: int | None) -> None
def after_failure(s, user_id, site_id, code: str, at=None) -> dict | None       # → {"kind", "until"} when a cool-down was set
def after_success(s, user_id, site_id) -> None
def clear_cooldown(s, user_id, site_id, kinds: tuple[str, ...]) -> None
def state(s, user_id: str, at=None) -> dict      # {site_id: {"page_loads_today", "page_loads_cap", "cooldown": {"kind", "until"} | None}}
```

- **Limits** are per person (`users.id`) and site as in P2.5; built-ins are limits admins can only tighten.
  `PATCH /v2/sites/{site_id}` `{"pacing": {"min_interval_s"?, "daily_cap"?, "daily_page_loads"?}}`;
  `daily_page_loads` is an integer from 1 to the built-in, or `null`. `Site.pacing` =
  `{"min_interval_s", "daily_cap", "daily_page_loads", "limits": {"min_interval_s", "daily_cap",
  "daily_page_loads"}}`.
- **Reserve at submit** (`site_calls._read_local`, after the runner is resolved online): `n =
  nav_upper_bound(plan, input, site)` (1 for every shipped plan; 1 for a render). The single conditional `UPDATE` of
  P2.5 gains two conditions and one assignment: `(cooldown_until IS NULL OR cooldown_until <= :at)`, `(day < :today
  OR day_page_loads + :n <= :loads_cap)`, and `day_page_loads = CASE WHEN day >= :today THEN day_page_loads + :n
  ELSE :n END`. Refused (no job, 429 `runner_rate_limited`), checked in this order on the row read back:
  `limit: "cooldown"` (with `cooldown_kind`, `retry_after_s` = seconds to `cooldown_until`), `limit:
  "page_loads"` (seconds to midnight India time; "linkedin-com allows 2000 page loads per person a day: 1999 are
  used and this call needs 2"), `limit: "daily"`, `limit: "interval"`. The job input's `local` gains `"budget":
  {"page_loads": n, "day": "<the day counted>"}` and `"plan_level"`.
- **Settle** (in the same session as the job's final `UPDATE`, only when it won): `used` = the `usage.page_loads`
  the runner reported (a non-negative integer), else None. `used` < n refunds the difference, `used` > n charges
  the extra (A59), both only on the row of `budget.day`; None changes nothing (no refund without a report). A job
  that was never claimed (`runner_offline`, `runner_busy` at the claim deadline, `runner_outdated` at claim) refunds
  all of `n`: nothing was opened. `daily_cap` counts calls when queued, as in Phase 2, and is never refunded. A job
  without `local.budget` (queued by a Phase 2 server) is never settled.
- **Cool-downs** (A60): `runners.fail` with a code of `SAFETY_KIND` calls `after_failure`, which sets
  `cooldown_until = max(stored, now + COOLDOWN_S[kind])` and `cooldown_kind` for (person, site) and resets the
  error streak (`session_missing` sets no cool-down). The value is stored in the job result as `safety =
  {"kind", "url", "cooldown_until"}`. `POST /v1/runner/sessions/{site_id} {"state": "ok"}` (agent login) calls
  `clear_cooldown(…, ("logout", "session_missing"))`.
- **Error streak** (A61): a failure with a code in `STREAK_CODES` adds one to `error_streak`; at `STREAK_LIMIT` it
  sets a cool-down of kind `error_streak` (15 min) and resets to 0. `after_success` (every succeeded local job) and
  every safety stop reset it.
- Every write is one conditional `UPDATE` on the (person, site) row (inserted first when missing, as P2.5), so
  concurrent submits and reports from two tenants stay exact on Postgres and SQLite.

### P3.7 Long calls

- A plan's `run_timeout_s` (P3.4) becomes the job's `options.timeout_s`; `deadline_s = timeout_s + 45` as before
  (search_posts 900/945, recent_activity 600/645, company_page_text 120/165, the Phase 2 plans 90/135). The agent's
  wedged-browser guard is `timeout_s + 15` (P2.8).
- `/v2` `timeout_s` keeps its range (0–300, default 60). A call still running at its `timeout_s` answers 202
  `{"job_id"}`; `timeout_s: 0` is the asynchronous submit: every check runs, the job is queued, and the answer is
  202 at once. The contract (`GET …/contract`) of a plan whose `run_timeout_s` is over 60 shows `"timeout_s": 0`
  and the `GET /v1/jobs/{id}` poll in its curl.
- `GET /v1/jobs/{job_id}` of a local job first enforces that job's deadlines (`runners._expire(s, job_id)`), so a
  poller sees `runner_offline`, `runner_busy` or `runner_lost` without waiting for the tick. `GET
  /v1/jobs/{id}/events` streams the progress events, whose data the collector notes carry (`page_loads`, `scrolls`,
  `cards`, `posts`). `POST /v1/jobs/{id}/cancel` reaches the runner through its next heartbeat (≤ 10 s); the run
  stops at its next check and the job ends `cancelled` with its partial output.
- The final job result: success `{"data": output, "plan_run": {…}, "usage"?, "runner"}`; failure `{"error",
  "partial"?: {"output"}, "usage"?, "safety"?: {"kind", "url", "cooldown_until"}, "runner"}`. A stored result
  **omits** `usage`, `partial` and `safety` when there is none (a server-side failure such as `runner_offline` or
  `runner_lost` stores no result at all), while the `/v2` error body sends them as explicit nulls (P3.5): a client
  reads them as "absent or null", with `.get`. A polled job's `error_code` is the runner's code (P3.5, the table of
  [sales0-integration.md](sales0-integration.md)), not the `/v2` code. A synchronous 200 adds `"usage"` beside
  `output` when the runner reported it.
- The dashboard's test card keeps its 25 s request and job polling (A36), which also covers a ten-minute call.

### P3.8 Runner protocol additions (protocol stays 1, A65)

```
POST /v1/runner/claim  {"wait_s", "agent_version", "protocol": 1, "plan_level": 2}      // plan_level: missing or not an integer >= 1 counts as 1
     A queued plan job whose local.plan_level is above the claim's is not handed out: the claim fails it at once
     (runner_outdated, "this runner's scraper0 is too old for {action}: update the checkout on that machine and
     restart `scraper0 agent run`"), refunds its page loads, and goes on to the next job.
RunnerJob (plan) gains "budget": {"page_loads": n}; "options": {"timeout_s": <run_timeout_s>}
POST /v1/runner/jobs/{id}/complete  {"result", "duration_ms", "usage"?: {"page_loads", "scrolls", "expands", "menus"}}
POST /v1/runner/jobs/{id}/fail      {"error", "duration_ms", "usage"?, "partial"?: {"output": {…}}}
     fail is now read like complete: the token is authenticated before any of the body is read, and the body is
     capped at 10 MB (413 payload_too_large); evidence is still cut to 256 KB.
```

- `usage` values are integers ≥ 0 (anything else: the key is ignored); the server stores `usage` in the result.
- `partial.output` must be an object (else dropped); it is stored after the server's redaction pass (P3.9).
- The `/v2` 503 set is `runners.UNAVAILABLE_503 = RUNNER_UNAVAILABLE | SAFETY_UNAVAILABLE`: `RUNNER_UNAVAILABLE`
  stays the Phase 2 set (`runner_offline`, `runner_busy`, `runner_lost`, `runner_needs_login`) and the new
  `SAFETY_UNAVAILABLE` holds `runner_session_missing`, `site_rate_limited`, `site_captcha`, `site_checkpoint` and
  `runner_outdated`. `site_http_error` and the other runner codes stay 422 `action_failed`; `page_budget` answers
  429 as in P3.5.

**Agent** (interfaces the slices build on):

```python
# scraper0/agent/browser.py
class RenderError(Exception):            # gains .partial (dict | None: the plan's output so far) and .usage (dict | None)
class LocalBrowser:
    def __init__(self, profile_dir, browser="auto", headless=False, allow_hosts=(), allow=None, pace_scale: float = 1.0)
        # pace_scale applies only to a job whose base_url host:port is one of allow_hosts; else 1.0
    def run_plan(self, plan, input, base_url, timeout_s=90, progress=None, budget: int | None = None) -> PlanRun
# scraper0/agent/plans.py
PlanRun.usage: dict
MAX_COLLECT_OUTPUT_BYTES = 6_000_000      # a plan with a collect step; others keep 1 MB (A54)
def to_plan_wire(run, redactor) -> dict   # Redactor.output; size trimming of P3.9
def to_partial_wire(output: dict | None, redactor, collect: bool) -> dict | None     # {"output"} or None
def usage_of(value) -> dict               # four non-negative ints
# scraper0/agent/client.py
def claim(self, wait_s=0) -> dict | None                                   # sends "plan_level": 2
def complete(self, job_id, result, duration_ms, usage=None) -> None
def fail(self, job_id, code, message, step=None, evidence=None, duration_ms=0, usage=None, partial=None) -> None
# scraper0/agent/cli.py
scraper0 agent run … [--pace-scale X]     # 0.01–1; honoured only for --allow-host sites (prints which); for tests and demos
```

`loop._handle_plan` passes `budget=job["budget"]["page_loads"]` when the job has one, reports `usage` with every
`complete` and `fail`, and `partial` with a failure whose `RenderError` carries one. The `agent_job_done` line gains
`page_loads`. A stop of P3.5 prints its message as a hint (like `runner_needs_login`).

### P3.9 What leaves the machine, for the new outputs (P2.1 applied)

- `core/redact.py` gains `Redactor.output(v)`: as `value()`, except that a string under a key named `outer_html`
  or ending in `_html` goes through `html()`. `to_plan_wire` and `to_partial_wire` use it with the job's redactor
  (the profile's session cookie values as exact secrets); `AgentClient` still makes its generic pass at the door;
  `runners.complete` and `runners.fail` run `GENERIC.output` on `output` and `partial.output` (the server pass, now
  including the capped raw HTML).
- Post text, `inner_text` and links pass `text()`/`url()` like every output string: content is kept, secrets are
  not (A40's accepted false positives apply).
- **Size:** a plan with a collect step may return up to 6 MB of output, encoded. Over that, the agent drops
  `raw_card.outer_html` of the largest cards first, then `raw_card.inner_text`, setting `raw_card.trimmed: true`,
  until it fits; only an output still over 6 MB then is `result_too_large`. The server's 10 MB body limit stays.
- No screenshot, no page HTML other than each card's own capped and redacted `outer_html`, no captured call.

### P3.10 Migration `0007_page_budget` (revises `0006`)

| Table | Column | Type | Notes |
|---|---|---|---|
| `sites` | `pace_daily_page_loads` | Integer, nullable | NULL = the built-in value |
| `runner_pacing` | `day_page_loads` | Integer NOT NULL, default 0 | page loads counted on `day` |
| `runner_pacing` | `cooldown_until` | TS, nullable | |
| `runner_pacing` | `cooldown_kind` | String(32), nullable | `rate_limited` \| `captcha` \| `checkpoint` \| `logout` \| `error_streak` |
| `runner_pacing` | `error_streak` | Integer NOT NULL, default 0 | |

`op.batch_alter_table` (SQLite), a working `downgrade` (drops the five columns), `alembic check` clean on SQLite and
Postgres, and `downgrade 0006` / `upgrade head` keep the rows of `sites`' children (`tests/test_migrations_data.py`
gains the 0007 round trip). The `PRAGMA foreign_keys=OFF` of P2.6 already covers the batch rebuilds.

### P3.11 Server changes in one place

- `site_calls._local_plan` → also `plan_level`, `options.timeout_s` from `run_timeout_s`, and `n`;
  `_read_local` → `pacing.reserve(…, page_loads=n)`, `local.budget`, and the answers of P3.5 and P3.7 (503 with
  `safety`, `partial`, `usage` and `Retry-After`; 429 `page_loads` with `job_id` and `partial` for a mid-run
  `page_budget`; 422 with `partial` when one is stored; 200 with `usage`).
- `runners`: `claim` with `plan_level` (P3.8); `complete(…, usage=None)` and `fail(…, usage=None, partial=None)`
  store `usage`, settle, and call `after_success` / `after_failure`; `_expire` settles never-claimed jobs; `_result_problem`
  and the plan result keys are unchanged (`usage` travels beside the result, not in it); `runner_public` gains
  `pacing = pacing.state(s, r.user_id)`; `set_session(…, "ok")` clears the login cool-downs.
- `routes_runner`: `fail` reads its body like `complete`; `complete` and `fail` pass `usage` (and `partial`).
- `routes_v2.read`: the `Retry-After` header on any 429 or 503 that carries `retry_after_s`.
- `routes_jobs.get_job`: `_expire` first for a local job.
- `sites`: the three `PLAN_ACTIONS` entries, `pacing.daily_page_loads` in `Site`, the `PATCH` key, and the contract
  curl of P3.7. Seeding asserts every shipped `local` plan passes `local_problem` (as P2.7).

### P3.12 Dashboard

- `/app/runners`: `Runner.pacing` (`{site_id: {"page_loads_today", "page_loads_cap", "cooldown": {"kind",
  "until"} | null}}`) is shown in the **Site sign-ins** column beside each badge: "123 / 2000 page loads today", and a
  red "paused until 14:05 (captcha)" while a cool-down runs. **Test your runner** shows `usage` and, for an output
  with `posts`, a compact list (author, first 120 characters of the text, link) above the JSON. New friendly
  messages: `site_rate_limited`, `site_captcha`, `site_checkpoint` ("LinkedIn showed a security check: open the
  runner's window and resolve it; reads are paused until …"), `runner_session_missing`, `runner_outdated`, and
  `runner_rate_limited` with `limit` `cooldown` or `page_loads`.
- Site page: the **Local runner pacing** form gains "Page loads per person per day" (with the built-in limit).
- `lib/api.ts`: `Runner.pacing`, `Site.pacing.daily_page_loads`, `usage?` and `job_id` on the lookup response, the
  error extras `safety`, `partial`, `cooldown_kind`. The "Queue while offline" switch and the "Failures and repair"
  card stay labelled stubs.

### P3.13 Leftovers

- `search_people`'s `current` field gets `"whitespace": "collapse"`: "Current: Senior PM at\nFlipkart" becomes
  "Senior PM at Flipkart" (tested in `tests/test_linkedin_plans.py` and against the fixture).
- X (`x-com`) reads and writes are not planned: [roadmap.md](roadmap.md) "Deferred (not planned)".

### P3.14 Zero AI, proved

The agent's import set (P2.8) also loads none of the new modules' forbidden imports: `core.safety`, `core.pace` and
`core.collectors` are standard library plus the Playwright page they are given. `local_problem` still refuses AI and
captcha steps; a LinkedIn safety page is a stop, never something to solve. `complete` still refuses `ai_calls` ≠ 0.

## Later phases (outline; details land in this file when each phase is specified)

- **sales0 adopts the contract (Phase 4, in the sales0 repo).** [sales0-integration.md](sales0-integration.md).
- **Scheduled posts on a LinkedIn company page for content0 (Phase 5).** Acts as a LinkedIn **company page** the
  signed-in person administers, never as the person; three plans on `linkedin-com`, built in this order (the
  user's decision, 2026-12-23; [roadmap.md](roadmap.md) "Phase 5" has the fields, slices and gate):
  1. `list_scheduled_posts` (lookup): the page's scheduled posts, each `{post_id, text, scheduled_at, author,
     media, edit_url}`.
  2. `schedule_post` (write): `{page, text, scheduled_at, link?, image_url?}` scheduled for a future time; a
     `verify` re-read returns the new `post_id`. Publishing now is secondary.
  3. `delete_scheduled_post` (write): `{page, post_id}`; an id already gone returns `already_absent` with nothing
     clicked.

  The caller names the page per call (`page`: company slug or numeric id) and the person (`run_as`); smallTech's
  page is the first user. Each plan first checks, in the page's admin view, that the person administers that page
  (else `not_page_admin`, nothing done); `list_admin_pages` lists the pages they administer. Only an admin-locked
  write version runs, and a dry run goes up to, never into, the commit step. The commit rule crosses the wire: the
  runner posts `progress {"data": {"submit_started": true}}` and waits for its 200 before the commit click, so a
  crash, a safety stop or silence after it is `outcome_unknown` (existing `write_records` and `Idempotency-Key`
  semantics); never retried, never queued (A7). The plans are level 2 with the LinkedIn `safety` block and share the
  person's call interval, page budget and cool-downs with every other caller; write plans add only typing into the
  composer and scheduler, a file attach, one `commit` step and a `verify` step (reads still never type). Failures
  carry the failed step, the reason, the page text the plan runner already quotes, a screenshot and a DOM excerpt.
  Live testing waits on a precondition: the user's LinkedIn account is not yet an admin of smallTech's page.
- **Learn, repair and queue (Phase 6).** [agent.md](agent.md); [Queuing](#queuing).

## Security notes

- A runner token grants: claim that person's jobs in that tenant, and report on them; from Phase 2 also read a
  site's sign-in descriptor and report the runner's sessions (the two runner endpoints of
  [P2.4](#p24-sign-in-state)). Nothing else in the API accepts it.
- What a runner returns is tenant data, like any job result: it is visible to the tenant's members through
  `GET /v1/jobs/{id}` and to the caller of the `/v2` read. A person pairing a runner lets their workspace read pages
  as them; the pairing modal says so.
- A tenant admin can make a person's Chrome **navigate** to pages of onboarded sites only, and only at public
  addresses: the server's same-site rule picks the page, and the runner fails the job (`off_site_redirect`,
  `url_blocked`) when the top-level navigation ends anywhere else. This holds for the top-level page. The
  sub-resources a page loads (scripts, xhr/fetch, frames) may be on any public host, as in any browser; the limits
  listed under [SSRF](#ssrf) apply.
- **What leaves the machine (decided: strip on the machine, A30, A38).** In Phase 1 only headers were filtered.
  From Phase 2 the runner removes login tokens and private session data from every result, failure report,
  progress message and log line before it leaves the machine; a plan returns only its extract output (and the
  calls it declares), never HTML; a render action is refused on a site that has a sign-in (A39). The rules are
  pattern rules plus the exact values of the profile's own session cookies, so they are thorough but not a proof
  (A40): [What leaves the machine](#p21-what-leaves-the-machine-redaction).
- What a plan returns is still what the person's account can see (names, headlines, search results): tenant data,
  like any job result. Pacing (A46) limits how fast a caller can read through a person's account.
- The runner token is generated with `core.crypto.token`, the pairing code from `secrets.token_bytes`; both are
  compared by hash and never written to logs, job input, job events or error text.
- An API key of the tenant can list its runners, and so read its members' emails and names (A27). From Phase 2
  the list also shows which sites each person's runner is signed in to (`sessions`).
- A removed member's runners are revoked with the membership (A49).
- `agent login` opens only addresses of the site's own sign-in descriptor, checked on the machine with the
  same-site rule and the SSRF guard; nothing a server sends can widen the guard (A45).
- From Phase 3 a plan can click on the page (the collector's "see more", menu trigger and "Copy link to post"
  only, P3.3), never type, never follow a link off the site. During a permalink capture in-page hooks record every
  page-script clipboard write (`navigator.clipboard`, `Clipboard.prototype`, `execCommand("copy")`, and a capturing
  `copy` listener that cancels the event), so LinkedIn's "Copy link to post" does not write the OS clipboard; the
  hooks are in-page, so a page script could in principle bypass them (an accepted limit, P3.3). It stops at the first
  LinkedIn safety page and the server pauses that person's reads (P3.5, P3.6). The page budget, the call interval,
  the in-call pace and the cool-downs hold for every caller of a person's account together.

## Assumptions

> **Assumed (A1):** The agent short-polls `POST /v1/runner/claim` every 3 s by default; long-poll (`wait_s` ≤ 25) is optional. A held long-poll would keep a Cloud Run request in flight (and billed) whenever any runner is online, and the dashboard proxy cuts requests at 30 s.

> **Assumed (A2):** A local job is claimed directly by the runner and never runs in a Cloud Run worker or Cloud Tasks; any server-side post-processing happens inside the runner's `complete` request.

> **Assumed (A3):** At most one live runner per person per tenant, and the "account" a caller names is that person's sign-in email (`run_as`). A person who needs a second LinkedIn/X identity is out of scope.

> **Assumed (A4):** `run_as` is ignored on cloud actions, defaults to the signed-in person for dashboard calls, and is required (422 `invalid_input`) for API-key calls to a local action.

> **Assumed (A5):** HTTP statuses: `runner_not_found` is 404; `runner_offline`, `runner_busy`, `runner_lost` (and later `runner_needs_login`) are 503; any other runner-side failure is the existing 422 `action_failed` with an added `reason`.

> **Assumed (A6):** Fail-fast numbers: online = seen within 45 s; a call to an offline runner is refused at once with no job; a queued job must be claimed within 20 s; a running job with no heartbeat for 60 s is `runner_lost`.

> **Assumed (A7):** Queue policy: in Phases 1–5 nothing queues beyond the 20 s claim window. From Phase 6 only a `site_refresh` of a local list action started by a schedule or "Refresh now" may queue, until min(schedule interval, 6 h). Interactive reads, lookups and all writes never queue.

> **Assumed (A8):** In Phase 1 an action is marked local only by creating it as a render action (`site_actions.run_on = "local"`). The per-site default (`sites.run_on`), `PATCH`, and local plan actions arrive together in Phase 2, because until the runner can run plans a local flag on any other action could only fail.

> **Assumed (A9):** The Phase 1 test action is `implementation: "render"`: a lookup whose input URL must be on the action's own site. There is no cloud render action: returning raw pages from Cloud Run is not a need anyone raised.

> **Assumed (A10):** SSRF: the server checks only syntax and same-site (the strict rule of A24), with no DNS; the runner applies `is_public_url` with its own DNS to the URL and every sub-request, redirects included (A25). The only exemption is the runner's own `--allow-host HOST:PORT` flag.

> **Assumed (A11):** The runner token is stored as a SHA-256 hash (like API keys), not Fernet-encrypted, because the server never needs to read it back. On the machine it sits in a `0600` file, not the OS keychain.

> **Assumed (A12):** Pairing code: 10 characters, valid 10 minutes, single use; pairing attempts are limited to 10 per 10 minutes per client IP.

> **Assumed (A13):** Any tenant member (not a read-only viewer) can pair their own runner; every member sees the tenant's runners; the owner, a tenant admin or a platform admin revokes. A platform admin acting in a tenant through `X-Tenant` can pair and use their own runner there without a membership row, as they can do everything else in that tenant. As for all shared actions today, any tenant admin can create and lock a render action.

> **Assumed (A14):** The agent ships inside this Python package and is run from a checkout (`uv run scraper0 agent …`) or `uv tool install`; macOS and Linux are supported, Windows is best effort. A slim installer or tray app comes later.

> **Assumed (A15):** The runner drives the installed Google Chrome (Playwright channel `chrome`) with a visible window, falls back to Playwright's Chromium, and runs one job at a time.

> **Assumed (A16):** Result caps: 3 MB of HTML, 500 KB per captured body, 8 MB per result, 10 MB hard limit on the server. Results live in `jobs.result` like every job result; no object storage is added.

> **Assumed (A17):** Failure evidence in Phase 1 is text only: `{"url", "title"}` when a page had loaded (`result_too_large`, a final address that is not public; `title` left out when the page has none), the URL alone otherwise (`job_timeout`, `render_failed`, a URL refused before or during navigation), and `{"url", "final_url"}` on `off_site_redirect`. Screenshots and DOM excerpts arrive with writes (Phase 5), stored in the database with size caps and the 14-day event retention; a bucket would be an infra change and is deferred.

> **Assumed (A18):** A server-side command `scraper0 create-runner-pairing <tenant_slug> <email>` exists for operators and for the live smoke test, because dashboard sign-in needs Zer0.

> **Assumed (A19):** No frontend test framework is added. The UI is gated by lint, type-check and production build, and by the human test; the journey is tested automatically at the API and agent level.

> **Assumed (A20):** The Postgres gate uses a throwaway PostgreSQL on `127.0.0.1:55432` (the URL already in NOTES.md): a `postgres:16` container where Docker is available, or an `initdb`/`pg_ctl` instance from a local PostgreSQL install (Homebrew) where it is not. Both are equally valid; [roadmap.md](roadmap.md) gives both.

> **Assumed (A21):** Runner endpoints live under `/v1/runner/` and are reached through the dashboard origin's existing `/v1` proxy, so Phase 1 needs no new cloud resource and no deploy change.

> **Assumed (A22):** The access log skips `POST /v1/runner/claim` only when it answers 200; claims that hand out a job are logged by the handler (`runner_claimed`), and a claim that is refused (401, 403, 422, 426) or crashes is logged like any request.

> **Assumed (A23):** Protocol versioning: the agent sends `protocol: 1`; a server that needs a newer one answers 426 `agent_upgrade_required`, and an agent that meets an unknown job `type` fails it with `unsupported_job`.

Decisions made by the Phase 1 build and its audits (A24 to A37). A30 was decided by the user at the Phase 1 gate;
A31 and A33 are superseded by Phase 2 (A49, A50); A32 and A34 remain open for the user to change.

> **Assumed (A24):** The same-site rule is strict and is compared with the site's `base_url`, never its `site_id`: `input.url` is at most 8192 characters of valid UTF-8 with no lone surrogate; `http(s)` only; no backslash, whitespace, control character, userinfo or IPv6 literal; a port of 1–65535 in ASCII digits; the host equals the `base_url` host after dropping one leading `www.` on each side only when what remains still has a dot, and no other subdomain counts; a `base_url` with a port fixes both scheme and port; a `base_url` without one requires the scheme's default port and the same scheme, except that `https` is accepted for an `http` site (upgrade allowed, downgrade never). The rebuilt `scheme://host[:port]/path[?query]` (fragment dropped) is what is queued. Every rejection is 422 `invalid_input` with no job. Reason: Python's URL parser and a browser's disagree on strings such as `https://evil.org\@example.com/`.

> **Assumed (A25):** Runner-side navigation rules: the agent refuses a malformed job URL itself (`url_blocked`, before any DNS lookup or browser work: empty, backslash, whitespace/control/broken character, not a valid URL, not `http(s)`, no host, userinfo, bad port); redirected requests are guarded through CDP `Fetch` interception because Playwright's route handler does not see redirects in Chromium; a top-level navigation that ends on another host or port than the job URL's fails as `off_site_redirect` (step `goto`, evidence `{"url", "final_url"}`) with no HTML (hosts compared in ASCII form; one `www.` may differ; `http` → `https` on default ports is allowed); service workers are blocked; every tab that appears during a render is closed when it ends, including one the person opens by hand in the runner's window meanwhile; a context-wide route guards a popup's first request for the duration of the render; WebSockets in job tabs and popups are guarded with Playwright's `route_web_socket` (1.65), a refused socket being closed with code 1008, at the price of replacing `window.WebSocket` with Playwright's mock in those tabs, which a site could detect (decided in Phase 2: kept, A47). Accepted residual limits in Phase 1: a redirect hop of a popup's first navigation can pass before the CDP guard is attached to the popup (a blind GET whose content is never returned); a DNS-rebinding window exists (the guard resolves once per host per job, Chrome resolves again); the pre-existing cloud `Renderer` has the same redirect gap and is not changed here.

> **Assumed (A26):** Runner robustness: on a render timeout (`job_timeout`) or a start timeout the agent treats the browser as dead: it SIGKILLs only the browser processes it started for its own profile, removes the profile's Singleton lock files only when no process is on the profile, abandons the stuck worker and starts a fresh one on the next call; `close()` waits 8 s and then takes the same path. The first `progress` call after a claim and every heartbeat are missed beats when they fail (the first logs `agent_retry at=progress` and the page is rendered anyway; 401/426 stop the agent, 404/409 drop the job). `complete` and `fail` are tried four times with 1 s, 2 s and 4 s between tries over a network error, a 5xx or a bad response. The heartbeat runs until the report is in.

> **Assumed (A27):** Server details settled by the build: `last_seen_at` is written at most every min(10 s, online window / 3); `RunnerJob.deadline_s = options.timeout_s + 45`; the pairing code comes from `secrets.token_bytes` mapped onto the 32-character alphabet, while the runner token uses `core.crypto.token`; revoking fails the runner's running job as `runner_lost` at once; a `progress` call with `data` and no message also writes an event; `GET /v1/runners` is allowed read-only for API keys so that callers can discover `run_as` accounts, which exposes member emails and names to key holders; the `local_call_refused` log carries code, tenant_id and runner_id only; a job call on a job that is not this runner's answers 404; `complete` authenticates the runner token before reading the body and answers 413 `payload_too_large` over 10 MB.

> **Assumed (A28):** `/v2` details settled by the build: `run_on: "local"` without `implementation: "render"` is 422 `invalid_input` in Phase 1; `auth` on a local read is 422 `invalid_input` (credentials are never forwarded to a runner); a blank `run_as` counts as missing; a locked version with invalid render options is 422 `action_failed` with reason `invalid_render_options` and no job; refresh of a render action is 404 `action_not_available` while unlocked and 422 once locked; a render recipe import validates `render` strictly and gets the "imported" preview; `run_on` is on every `SiteSummary` action entry.

> **Assumed (A29):** Agent details settled by the build: `run_once` and `run_forever` take `heartbeat_s`; errors form one hierarchy (`AgentError` → `AgentAuthError`, `JobGone`); `LocalBrowser` runs Playwright on its own worker thread; wire caps are measured in UTF-8 bytes, and response headers that look like credentials are dropped as well as `Set-Cookie`; `agent status` and `agent run` exit 1 when `config.json` is readable by group or others; an existing `--home` directory with group or other access is refused with exit 1 (`InsecureHome`), not `chmod`-ed, and `pair` checks it before calling the server so that the pairing code is not spent; `wire.from_wire(d, url=None)` rebuilds `json_responses` as same-site by the requested URL when it is given; the agent's hints print commands as `uv run scraper0 agent …`; the sub-commands are `pair`, `run`, `status`, `unpair`, `demo-page`, each with `--home`, and `run` has `--browser --headless --allow-host --long-poll --once`.

> **Decided (A30, the user at the Phase 1 gate):** strip on the machine. In Phase 1 `CapturedWire` sent request bodies, URLs, response bodies and the page HTML unfiltered (only headers were filtered), which was accepted for harmless pages and an empty profile. From Phase 2 the runner removes login tokens and private session data from every result, failure report, progress message and log line before it leaves the machine, plans return only their extract output and declared calls, and render actions are refused on signed-in sites: [What leaves the machine](#p21-what-leaves-the-machine-redaction), A38 to A40.

> **Assumed (A31, superseded by A49 in Phase 2):** When a member is removed from a tenant their runner's token is refused (401 `runner_revoked`) but, in Phase 1, the row is not revoked: it stays listed as offline, and the old token works again if the person is re-added.

> **Assumed (A32):** The pair rate limit is best effort: in memory per server instance, keyed on the first `X-Forwarded-For` element, which the client supplies. The 50-bit, single-use, 10-minute code is the real control.

> **Assumed (A33, superseded by A50 in Phase 2):** In Phase 1 `runner_busy` is also what a caller sees when the agent was stopped less than the online window ago and the job goes unclaimed: the runner still counts as online, so the message ("busy with another job") can mislead.

> **Assumed (A34):** Supported `runner_online_window_s`: at least 10 s for an idle short-polling agent (the poll interval is a fixed 3 s; below about 3 s the runner flaps), and at least 30 s for a deployment, because a working runner is seen only once per 10 s heartbeat. Tests and the smoke use shorter windows with `--long-poll`. This is guidance: the setting itself accepts any value of 1 or more, and nothing enforces these minimums.

> **Assumed (A35):** `sites.parse_base_url` derives the site id with the same `www.` rule as the same-site check (`https://www.com` → `www-com`), and rejects bad ports, lone surrogates and URLs over 8192 characters with 422 `invalid_input`. The ids of the seeded sites are unchanged; only a site whose host is a bare `www.<tld>` would get a different id than before. Phase 2 adds the stricter rules of A48.

> **Assumed (A36):** `/app/runners`: the "Set up a test action" form is also shown below the test form for admins once a local action exists (the human test adds the `127.0.0.1` demo site with it); the test card sends `timeout_s: 25` and polls the job on 202, because the dashboard proxy cuts requests at 30 s. The human test needs Zer0 sign-in settings.

> **Assumed (A37):** Three tests in `tests/test_api.py` fail on `main` before this work (date-dependent fixtures suspected, not investigated). On 2026-12-23 three more started failing for the same date-dependent-fixture reason, identically on `main`, not caused by this work: `test_sse_stream_and_cancel`, `test_sources_and_tick`, `test_sse_accepts_tenant_query_param`. None is fixed here; every gate deselects exactly those six ([roadmap.md](roadmap.md)).

Phase 2 (A38 on).

> **Assumed (A38):** Redaction lives in one stdlib-only module, `core/redact.py`, used by the agent and the server. The agent applies a per-job `Redactor` (with the profile's own session cookie values and the render's `raw_secret_values` as exact secrets) to everything a job produces, `AgentClient` applies the generic one again to every job call it sends, and `emit` applies it to every stderr line; the server makes a third pass on failure reports and plan outputs only. The marker is `[redacted]`, the name is kept, and a string the module cannot process becomes `[redacted]` (fail closed).

> **Assumed (A39):** A local plan returns only its extract output, the session flag, the redacted final URL and the network calls it declares in `capture` (default none): no HTML, no screenshot, no headers, no request bodies. A render action is refused, at create and at call (`signed_in_site`, no job), on a site that has a sign-in, defined as: any version of any plan action of the site has a `session` step. This also covers SmartOne BLR, whose report plan logs in.

> **Assumed (A40):** Redaction is best effort pattern matching that errs toward removing data: secret names, value shapes, name-value pairs, hidden inputs and meta tags, plus the exact values of the profile's session cookies (also percent-encoded, `\/`-escaped and as HTML numeric entities; a base64-encoded copy is not searched for, an accepted limit). It is thorough for known token forms but not a proof that no private value can ever pass. LinkedIn's value shapes (`ajax:<digits>` for JSESSIONID and CSRF, `AQ[A-Z]…` for `li_at` and similar blobs) come from public knowledge, not from inspecting a live session. Redacting a harmless value that happens to match is accepted, e.g. `Session: Keynote` → `Session: [redacted]`, `Password: tips` → `Password: [redacted]` (strong names lose any value), the value of a `session_redirect=` pair, and long all-caps words starting `AQ` followed by a capital (the `li_at` shape). Accepted gaps: double-encoded query values (only one level of percent-decoding is searched), secret-looking path segments (only `;name=value` path parameters are), and base64-encoded copies of exact values.

> **Assumed (A41):** A plan can run locally only when it is a lookup with no AI or captcha step, no `auth` fields and no `upload` step (`local_problem`); a plan whose session has a `sign_in` descriptor and no `login` steps can run only locally (`cloud_problem`). Both are checked at lock and at `PATCH`, and again on the server at call and on the runner at claim.

> **Assumed (A42):** The plan language grows by small, backward-compatible additions instead of a LinkedIn-specific connector: `{site.base_url}`, input `normalize`, goto `encode`, session `sign_in`, extract `each`/`max`, `css` alternatives and `url: true` on fields, output `type: "list"`, plan-level `capture`, and `ActionRunner.run_in_context` for a persistent context. Existing plans validate and run unchanged.

> **Assumed (A43):** `sites.run_on` is only the default for actions created afterwards; changing it does not move existing actions. Any tenant admin may change `run_on` and pacing of a shared site or action, as any tenant admin may lock its versions today (A13).

> **Assumed (A44):** A known logged-out session does not refuse a call at submit: the person may have signed in in the runner's window since, so the runner's own check decides (one paced job, a few seconds). `runners.sessions` is written from job outcomes (`session: "ok"` on success, `runner_needs_login` on failure) and by `agent login`; a LinkedIn security check page (`/checkpoint/`) counts as logged out when it shows no global nav (A55).

> **Assumed (A45):** The agent, which has no database, gets a site's sign-in page and check from `GET /v1/runner/sites/{site_id}/sign-in`, built from the locked versions of the site's local plan actions, else from its shipped plans (so `agent login linkedin-com` works before the drafts are locked). The agent re-checks both URLs with the same-site rule and the SSRF guard; only its own `--allow-host` widens the guard. `agent login` needs `agent run` stopped (one process per profile), waits up to 10 minutes, and exits 4 when the person did not sign in. **Gate finding (2026-12-23):** Google refuses to sign in inside a browser driven by automation ("This browser or app may not be secure"), which blocks "Continue with Google" on LinkedIn. So when installed Google Chrome is found and the run is not headless, `agent login` checks with the automated browser, then opens a *plain* Chrome (no automation, no debugging port) on the runner's profile at the sign-in page, waits for that Chrome to exit, and checks again. The plain Chrome gets `--use-mock-keychain --password-store=basic`, the switches Playwright passes, so the cookies it writes are readable by the runner's automated Chrome (`plain_chrome_command`, agent/browser.py).

> **Assumed (A46):** Pacing is per person (`users.id`, across all their tenants) and site, counted when a job is queued (no refund when it then fails), on the Asia/Kolkata calendar day, with LinkedIn's built-in 20 s and 80 per day as limits an admin can only tighten, and 0 s and 1000 per day for other sites. Counters live in a `runner_pacing` table changed by one conditional `UPDATE`, correct under concurrent submits on Postgres and SQLite; the 429 carries `retry_after_s`, `limit` and a `Retry-After` header.

> **Assumed (A47):** The WebSocket guard (`route_web_socket`, A25) is kept for plan jobs and the sign-in tab. LinkedIn's reads do not need its realtime channel; if the human gate shows a security check or a broken page caused by it, a CDP-level guard is the follow-up.

> **Assumed (A48):** `parse_base_url` refuses a base URL that `strict_url` refuses (including an empty port), one whose remainder contains `//` or a second `http:`/`https:`, one whose last host label has `http`/`https` glued on (`example.comhttps`), and one whose host is not an IPv4 address, `localhost`, or a dotted name ending in a 2–63-letter (or `xn--`) label. Seed URLs (pages) skip the remainder rule. Every seeded and test site listed in P2.9 still passes; stored sites are not changed.

> **Assumed (A49):** Removing a member from a tenant revokes all their runners in that tenant in the same request (a running job fails `runner_lost`); re-adding them does not restore a runner, they pair again.

> **Assumed (A50):** `runner_busy` is reported only when the runner has a running job; an unclaimed job of an idle-looking runner (for example, stopped a moment ago) is `runner_offline`.

> **Assumed (A51):** `scraper0/core/__init__.py` becomes lazy, and the URL and SSRF helpers move to a stdlib-only `core/urls.py`, so the agent no longer imports the crawler, `llm_extract`, `curl_cffi` or `bs4`; the agent import test forbids them, together with the database, bootstrap, services, `core.llm` and `core.captcha`. `bs4` is still loaded at run time by an extract step that reads by `css`.

> **Assumed (A52):** The LinkedIn plans' selectors are written from knowledge of LinkedIn's signed-in DOM and proven only against a synthetic fixture; nobody contacts LinkedIn during the build. They may need adjusting at the human gate, through an edited shipped plan that seeding adds as the next draft. **Gate finding (2026-12-23):** real LinkedIn now serves generated class names and no `h1`; every plan's first alternatives anchor on stable markers instead: `[data-testid="primary-nav"]` and header links for the signed-in check, `[componentkey$='Topcard']`/`$='About'` sections and the top card's `h2` for profiles, `main h2` and the header line under it for companies (a `header` step, outputs `first_of` header then the older regexes), and `[role='list'] > div:has(figure)` cards for search, with a `current` role field. The older selectors stay as fallbacks. Search results outside the account's network come back as "LinkedIn Member" with no profile URL; that is what LinkedIn shows, not a plan failure.

> **Assumed (A53):** The runner protocol stays at 1. A Phase 1 agent fails plan jobs as `unsupported_job` and does not redact its render results; the person updates their checkout. Forcing an upgrade (protocol 2) would break every paired Phase 1 agent for no gain while no plan has run on one.

> **Assumed (A54):** A local plan job has a 90 s limit (`deadline_s` 135), an output cap of 1 MB, at most 20 kept calls of the site itself with bodies up to 500 KB, and `search_people` returns the first page of results (at most 10).

> **Assumed (A55, its accepted limit superseded by A62 in Phase 3):** The LinkedIn `logged_in` condition keeps the existing semantics (a visible target wins; `unless` only answers "no" early while no target is visible). Accepted limit: a LinkedIn security check page that still shows the global nav is not detected as needs-login; the plan then fails its `found`/`expect` step (`plan_failed`) and the person resolves it in the runner window. Checked at the human gate.

Phase 3 (A56 on). The user decided at the Phase 2 gate: LinkedIn only (X deferred); sales0 first, keeping its own
worker and gaining scraper0 as a second backend; the runner serves keyword post search, recent-activity watch and
company page text and keeps the Phase 2 reads; "the runner caps page loads"; posting later, as a company page only.

> **Assumed (A56):** Card discovery, scrolling until no growth, "see more" and "Copy link to post" are one vetted collector (`core/collectors/feed_posts.py`, ported from sales0's live-proven `search.py`, `parsing.py` and `permalink.py`) that a declarative `collect` step invokes, not new plan steps: card reading needs an algorithm (three strategies, longest-text choice, exactly-one-URN rule, menu-to-card matching) that steps could only express by turning the plan language into a programming language. Every selector, label, regex and limit is in the plan JSON (`selectors`, `limits`), the module holds none (tested by a text scan), and the collector clamps every limit into its own bounds. Pace, safety, page budget, deadline and cancel are generic engine services, usable by any plan.

> **Assumed (A57):** A page load is one top-level navigation the runner starts, counted when attempted, the same unit as sales0's `scrape_max_pageloads_per_day`, so "2000 a day" means the same on both backends. Scrolls, "see more" clicks and menu operations are not page loads: they are capped per call by the plan (20, 40, 15 for search) and reported in `usage`. Counting scrolls too would be stricter but would cut sales0's planned volume (10 runs × 120 search passes a day) by about twenty times; the unit can be changed later in `pacing` without changing the wire.

> **Assumed (A58):** LinkedIn's built-in limits become 20 s between calls, 2000 calls and 2000 page loads per person per India-time day (Phase 2's 80 calls a day was sized for profile reads and would stop sales0's discovery); admins can only tighten all three, so an admin who wants Phase 2's 80 back sets `daily_cap` 80. Other sites: 0 s, 1000 calls, 10,000 page loads. Per-capability volumes (watch visits, posts per day) stay sales0's own caps.

> **Assumed (A59):** Page loads are reserved at submit for the plan's static upper bound (`nav_upper_bound`: 1 for every shipped plan), so concurrent calls from two tenants can never pass the cap; the job carries the reservation as its budget, which the runner enforces (`page_budget`). The runner's reported `usage.page_loads` settles it: unused loads are refunded, an overrun is charged, a job with no report (lost, an old agent) keeps the whole reservation, a job never claimed is refunded in full. The calls counter (`daily_cap`) is never refunded, as in Phase 2.

> **Assumed (A60):** LinkedIn safety pages are stops with their own codes (`site_rate_limited`, `site_captcha`, `site_checkpoint`; `runner_needs_login` for a logout, `runner_session_missing` for a profile with no session cookie, which opens nothing) and are 503 in `/v2`. The server pauses that person's reads of that site (every action, every tenant): 15 min after a rate limit or captcha, 5 min after a checkpoint or logout, none for a missing session: sales0's `config.py` defaults (`safety_cooldown_min` 15, `safety_cooldown_checkpoint_min` 5; its architecture.md still lists 60/15, an older value). A refused call is 429 `runner_rate_limited` with `limit: "cooldown"`. `agent login` reporting `ok` ends a logout or missing-session pause early; nothing else does.

> **Assumed (A61):** sales0's consecutive-error breaker moves to the server as a second fence: 5 failures in a row of one person on one site with `site_http_error` or `job_timeout` pause that person's reads of the site for 15 min (kind `error_streak`); any success or safety stop resets the count. sales0 keeps its own breaker.

> **Assumed (A62):** Safety detection is sales0's `detection.py` as data: a plan-level `safety` block (session cookie, rate-limit statuses, 403 throttle paths, URL rules, captcha and logout markers, http-error policy), checked before and after every navigation and after every scroll, click and menu action, with latches on every same-site response and every main-frame navigation. All six LinkedIn plans carry it, so the Phase 2 reads stop on a checkpoint page as `site_checkpoint` even when it shows the nav (A55's limit is gone). A stop does nothing more on the page.

> **Assumed (A63):** In-call pacing is a plan-level `pace` (LinkedIn: uniform 3–9 s before every page action, a quarter of that before "see more", the menu item and Escape), bounded to 0.5–60 s by validation and taken in ≤ 250 ms slices that check the latch, cancel and deadline. Fixed waits keep their 2 s cap in LinkedIn plans (tested); pace and the collector's polled growth waits are not fixed waits. A pace scale below 1 exists for tests and demos only and the agent applies it only to sites named by its own `--allow-host`, never to LinkedIn.

> **Assumed (A64):** Long calls use the existing job API: a plan's `run_timeout_s` (search 900 s, activity 600 s, company page 120 s) is the job's limit; `/v2` keeps `timeout_s` 0–300, `timeout_s: 0` is the asynchronous submit (202 at once after every check), and `GET /v1/jobs/{id}` enforces the job's deadlines when polled. A runner runs one job at a time, so callers keep one call in flight per `run_as`; a second one fails `runner_busy` after the 20 s claim window as before.

> **Assumed (A65):** Plans that use Phase 3 language are level 2; the agent declares `plan_level: 2` in its claim, and the server fails a level-2 job claimed by an older agent at once as `runner_outdated` (503, page loads refunded), so an old checkout can never run a LinkedIn plan while ignoring its pace and safety rules. The protocol stays 1 (A53's reasoning).

> **Assumed (A66):** A run stopped early (a safety stop, its page budget, a cancel) returns its partial output: for the collector, the posts parsed by the light extract after each scroll that grew the list (in the page only, no request), which may be `truncated` because "see more" runs after scrolling. Nothing more is done on the page to improve them. Partial output is in the job result and in the error body.

> **Assumed (A67):** The runner never follows an `lnkd.in` short link from "Copy link to post" (that would be a request off the site from the person's machine): it is returned in `raw_card.copied_url`, counted as a permalink hit (sales0 counts it as a miss and stops capture after three, which today's LinkedIn makes near certain), and sales0 resolves it on its own server.

> **Assumed (A68):** A plan with a collect step may return up to 6 MB of output (80 posts with 20,000-character text and HTML each); over that, the agent drops `raw_card.outer_html`, then `raw_card.inner_text`, of the largest cards first and marks them `trimmed`. Each card's `outer_html` is redacted with `Redactor.html` on the machine and again on the server (`Redactor.output`).

> **Assumed (A69):** `search_posts` captures permalinks in the same call, for the first `max_permalinks` posts without a URN in page order: sales0 captures them after triage on a page that stays open, which a call-per-pass API cannot do. sales0 can lower `max_permalinks` to spend fewer menu operations.

> **Assumed (A70):** `posted_date` is computed on the runner against the Asia/Kolkata date (sales0's timezone); `recent_activity` returns every post of the activity page and sales0 keeps its `own_posts` filter; `layout_sample` (sales0's cleaned page copy on drift) is not returned in Phase 3.

> **Assumed (A71):** A document answering ≥ 400 (other than 429/999) stops `search_posts` and `recent_activity` as `site_http_error` (sales0 treats it as a keyword error), and does not stop the read plans, whose own `expect` steps word a missing page.

> **Assumed (A72):** Inputs use LinkedIn's own values (`sort`: `date_posted` | `relevance`), so the URL template needs no mapping; sales0's `latest` is `date_posted`. Limits are inputs with `minimum`/`maximum` bounded to sales0's per-keyword caps (80 posts, 20 scrolls, 40 expands, 15 permalinks; watch 15 posts).

> **Assumed (A73):** `GET /v1/runners` shows each runner's page loads today and any active cool-down per site (`Runner.pacing`), visible to every member and API key of the tenant like `sessions` (A27): it shows how much a person's account was used, not what was read.

> **Assumed (A74):** No new cloud resource: page budgets, cool-downs and streaks are columns of `runner_pacing` (migration `0007_page_budget`), outputs live in `jobs.result` as before.
