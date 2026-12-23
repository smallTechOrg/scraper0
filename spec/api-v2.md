# scraper0 API v2: sites and actions (build contract)

The exact contract that the scraper0 implementation, the scraper0 dashboard, hashtaglocal-backend and the hashtaglocal
Ops UI are built against. This is the only way to scrape: every site is onboarded, and every action is learned (or is
a code connector, now only for lookups and writes that need one) and locked first. The concepts and rationale are in [sites-and-actions.md](sites-and-actions.md),
and how learned actions run is in [recipes.md](recipes.md). Tenants, jobs history, schedules and items are in
[api.md](api.md).

Auth and errors work as in v1:
- **Auth:** `X-API-Key` for programs; a session plus `X-Requested-With: scraper0` for the dashboard.
- **Errors:** `{"error": {"code", "message"}}`.

## Sites

A site is **shared across tenants**. Its `site_id` is the host without `www.`, with dots replaced by dashes
(`https://www.teameverest.ngo` → `teameverest-ngo`). Identity is the base URL (scheme + host).

```
GET  /v2/sites?q=                          → {"data": [SiteSummary]}
POST /v2/sites      (tenant admin)         {"base_url": "https://karmana.in/anything"}
     → 201 {"data": Site, "existing": false} | 200 {"data": Site, "existing": true}
GET  /v2/sites/{site_id}                   → {"data": Site}                                    | 404 site_not_onboarded

SiteSummary = {site_id, base_url, name, actions: [{name, kind, mode: "list"|"lookup"|"write", status}]}
Site        = SiteSummary + {created_at, created_by_tenant, actions: [Action]}
```

## Actions

```
POST /v2/sites/{site_id}/actions  (tenant admin)
     {"name": "fetch_events", "kind": "read", "entity": "event",
      "seed_urls": ["https://karmana.in"]}          // optional; default [base_url]
     → 201 {"data": Action}                                         | 409 action_exists
GET  /v2/sites/{site_id}/actions/{name}             → {"data": Action}
POST /v2/sites/{site_id}/actions/{name}/learn       (tenant admin)  → 202 {"data": {"job_id", "version": n}}
     Learns from the live site and creates a new **draft** version. The job result holds the preview.
GET  /v2/sites/{site_id}/actions/{name}/versions    → {"data": [Version]}
GET  /v2/sites/{site_id}/actions/{name}/items?q=&sort=last_seen|updated|first_seen&limit=&offset=
     → {"data": [Item], "total"}   Everything stored for this action (Item as in v1 /v1/items), for the dashboard.
POST /v2/sites/{site_id}/actions/{name}/versions/{n}/lock   (tenant admin)
     → {"data": Contract}        Exactly one locked version per action; the previously locked one becomes "retired".
POST /v2/sites/{site_id}/actions/{name}/repair      (tenant admin)  → 202 {"data": {"job_id", "version": n}}
     Same as learn, but for a broken action. The new draft must be locked to take effect.
POST /v2/sites/{site_id}/actions/{name}/refresh     (tenant admin)  → 202 {"data": {"job_id", "joined": bool, "visible": bool}}
     Refresh the locked version now, ignoring freshness (the dashboard's "Refresh now"; schedules use it too). Joins a
     refresh already running for this site + action (`joined`). `visible`: the job belongs to your tenant, so
     GET /v1/jobs/{id} shows it. 404 site_not_onboarded | 404 action_not_available | 422 (not a list action).
GET  /v2/sites/{site_id}/actions/{name}/contract    → {"data": Contract}                     | 404 action_not_available

Action   = {site_id, name, kind: "read"|"write", entity, implementation: "learned"|"code",
            seed_urls, status: "draft"|"locked"|"broken", locked_version: n|null,
            input_schema, output_schema, last_success_at, last_failure_at, consecutive_failures}
Version  = {version, status: "draft"|"locked"|"retired"|"broken", created_at, locked_at, locked_by,
            preview: {items: [...first 20], count, checked_at} | null, implementation_snapshot: {...}}
Contract = {site_id, action, kind, version, input_schema, output_schema, endpoint, curl}
```

- **Learned read actions:** a version's `implementation_snapshot` holds its plans,
  `{"implementation": "learned", "plans": [{"seed", "plan"}], "learn": {...}, "check_run": [RunStats]}`
  ([recipes.md](recipes.md)). A locked version runs only its frozen plans: no browser, and no AI unless a plan step
  declares it. The preview is the output of a cold run of those plans. Learned actions are reads of the built-in
  `event` entity; anything else returns 422 `invalid_input`.
- **Shipped event recipes.** These three sites ship a learned `fetch_events` (recipe files in `site_plans/<site_id>/`),
  locked at startup when the action does not exist, as **locked version 1** by `system`. No code connector runs them. A
  deployment that still has the old code `fetch_events` is converted in place: the recipe becomes the next locked version
  and the connector version is retired, so stored items keep their ids. Once learned, an action belongs to its admins
  (repair, new versions) and startup never touches it again:

| site_id | base_url | action | kind | implementation |
|---|---|---|---|---|
| `teameverest-ngo` | https://www.teameverest.ngo | `fetch_events` | read | learned (list page → event pages) |
| `mybharat-gov-in` | https://mybharat.gov.in | `fetch_events` | read | learned (its search API) |
| `ivolunteer-in` | https://www.ivolunteer.in | `fetch_events` | read | learned (its search API) |

- **Broken:** after `3` consecutive failed runs (an error: a failed request, an incomplete list or a failed `expect`; a run whose
  events have all ended is not a failure), the action is `broken`, and its locked version is still kept. The dashboard shows it, and a repair creates a draft.

## Read: list actions (items)

```
POST /v2/sites/{site_id}/actions/{name}/read
{
  "options": {
    "event_filter": "in-person civic volunteering…",   // optional: AI relevance filter (text)
    "category_filter": "environment, civic…",          // optional: extra context for the filter
    "categories": ["CLEANLINESS_DRIVE", "BEACH_CLEANUP", "…", "OTHER"],   // optional: caller's category list
    "include_online": false,                            // default false
    "from": "2026-11-26"                                // default: today (Asia/Kolkata); items starting earlier are dropped
  },
  "freshness_hours": 48,     // default 48; refresh only when the last successful scrape is older
  "timeout_s": 60            // default 60, max 300; how long to wait for a refresh before answering
}
→ 200 {
  "data": {
    "site_id", "action", "version",
    "items": [ {"id": "itm_<24 hex>", "updated_at": "…", "data": EventData} ],
    "complete": true|false,              // false: a refresh was still running at the timeout
    "scraped_at": "…"|null,              // when the returned data was scraped
    "refresh_job_id": "…"|null,
    "health": "ok"|"broken"              // broken: these are stored items, and refreshes are failing
  }
}
errors: 404 site_not_onboarded | 404 action_not_available (no locked version) | 422 invalid_input
```

`EventData` = `{name, start_time, end_time, address, link, organisation, image, image_expires_at, category, description,
latitude, longitude, is_online, price, source_url}`, where times are ISO-8601 UTC (`2026-03-14T04:30:00.000Z`). `category` is one of the
caller's `categories`, or `null` when none were sent.

- **Shared store:** items are stored per (site, action), not per tenant, in the one `items` table (v1 `/v1/items`
  lists the same rows). Every tenant reading a site sees the same items. A read returns the items seen by the last
  successful refresh only. Item `id` = `itm_` + the first 24 hex characters of sha256(site_id | action | item_key), where `item_key` is the canonical link,
  or link + `#` + identity hash when several items share a link. It is stable for the life of the item. `updated_at`
  changes only when the item's content changes.
- **Filtering per request:** `from`, `include_online`, then the AI filter and categories. AI verdicts are cached in
  `(tenant, item id, item content hash, options hash)`, so repeated reads cost no AI. Items the filter rejects are
  left out. If AI is unavailable, nothing is filtered out, `category` is `null`, and the response carries
  `"ai_error": "<message>"`.
- **Images are links, not copies.** scraper0 stores the site's image URL; copying the image is the caller's job.
  `image_expires_at` is set when the link is signed and carries its expiry (Airtable, S3, Google Cloud Storage,
  CloudFront, Azure SAS), else `null`: copy those images straight away. A read whose stored items' image links expire
  within 10 minutes rescrapes first (within `timeout_s`), even inside `freshness_hours`, so the links it returns still
  work. It won't rescrape again within 10 minutes of the last scrape.
- **Refresh:** at most one refresh runs per (site, action) at a time. A concurrent read joins the running one.
- **Contract test:** `curl` in the Contract runs this call with the default options.

## Read: lookup actions (input → output)

```
POST /v2/sites/smartoneblr-com/actions/track_issue/read
{"input": {"tracking_id": "21025835"}, "auth": {"username": "…", "password": "…"}, "timeout_s": 120}
→ 200 {"data": {"site_id", "action", "version", "output": {"status": "OPEN"|"CLOSED", "meta_data": {...}}}}
→ 202 {"data": {"job_id"}}                       // timed out; GET /v1/jobs/{id} for the result
→ 422 {"error": {"code": "action_failed", "message": "…"}}
```

**BBMP Sahaaya 2.0 complaints of one day** (`mahitikanaja-karnataka-gov-in`, `fetch_issues`; made-up values):

```
POST /v2/sites/mahitikanaja-karnataka-gov-in/actions/fetch_issues/read
{"input": {"date": "2026-12-21"}, "timeout_s": 60}
→ 200 {"data": {"site_id", "action", "version", "output": {"pages": [
         [{"tracking_id": "10000001", "created_at": "21/12/2026", "category": "Electrical",
           "sub_category": "Street Light Not Working", "ward": "Example Ward/1", "zone": "Example Zone",
           "description": "Street light is off", "status": "REGISTERED"}, …],      // at most 100 rows
         [], …]}}}                                                                  // always 20 pages, unused ones empty
```

- **Input:** `date` (required, `YYYY-MM-DD`), one day per call.
- **Output:** `output.pages` is a list of 20 lists of rows: the pages of the portal's table, in order. A row has exactly
  the eight fields above, all strings as the portal shows them (`created_at` is `DD/MM/YYYY`; outer spaces trimmed),
  or null when blank.
- **The caller** joins the pages, drops repeated `tracking_id`s and drops rows of another date: the portal repeats
  complaints and can add a few rows of the day before.
- **Personal data:** the portal's table also shows the complainant's name and the employee's designation. They are never
  returned, and the call fails if the table's columns change. `description` is the citizen's own text, as given.
- **Limits:** a day of more than 2,000 rows is 422 `action_failed`, never a partial list. A day of about 900 rows takes
  8 to 13 s.
- A day without complaints is 200 with 20 empty pages.

## Write actions (idempotent)

```
POST /v2/sites/smartoneblr-com/actions/report_issue/write
Idempotency-Key: hashtaglocal-issue-1234          // optional; default = sha256(tenant|site|action|canonical input)
{"input": {category, sub_category, description, media_url, latitude, longitude},
 "auth": {"username", "password"}, "force": false, "timeout_s": 300}
→ 200 {"data": {"status": "succeeded", "output": {"tracking_id": 21025835}, "idempotency_key", "job_id", "replayed": bool}}
→ 202 {"data": {"status": "running", "idempotency_key", "job_id"}}
→ 409 {"error": {"code": "outcome_unknown", "message", "job_id"}}  // may have been submitted; a person checks; retry needs force or a new key
→ 422 {"error": {"code": "action_failed", "message"}}             // definitely not submitted; the same key may be retried
```

- **Sticky outcomes:** for the same (tenant, site, action, key), `succeeded` and `running` return the stored outcome
  (`replayed: true`), and `outcome_unknown` returns 409 again. Only a definitive `action_failed` allows a re-run with the same key.
- **Explicit override:** `force: true`, or a new key, always runs again.
- **Unknown outcome:** a write that times out, or crashes after its submit step began, is `outcome_unknown`. It is never retried
  automatically.
- **Credentials:** `auth` is never stored in clear (Fernet, as v1 jobs) and never echoed back.

## Monitoring

```
GET /v2/monitoring?site_id=a,b&days=30      any signed-in caller (viewer+), or an API key
GET /v2/monitoring?site_id=a&site_id=b&from=2026-12-01&to=2026-12-17
```

`site_id` takes one or several sites (repeat it or comma-separate; none = every site). The window is `from`..`to` (YYYY-MM-DD,
IST days, both included, either may be left out, at most 730 days) or, without them, the last `days` (default 30, 0 = all
history, max 730). The response echoes `site_ids`, `window_days`, `since`, `until`, `from`, `to`.

What scraper0 did on each site, by version, counted from the jobs table at request time (so history from before this
shipped counts). **Platform-wide**: every tenant's runs, the same numbers for every caller. `{"data": {window_days,
site_ids, since, until, from, to, generated_at, truncated, sites: [{site_id, name, base_url, events_created_by_implementation:
{"hard-coded"|"recipe"|"action plan"|"removed": n}, actions: [{action, kind, mode, status, locked_version, versions:
[{version, implementation, label, status, locked_by, locked_at, refresh: {runs, succeeded, failed, cancelled,
in_progress, events_created, events_updated, events_unchanged, avg_events_read, last_events_read, avg_seconds,
first_run, last_run, last_error, last_error_at}, other: {learn|lookup|write: {runs, failed}}, triggers: [{by, via, key,
key_prefix, tenant, runs}]}]}]}], daily: [{site_id, action, version, date (IST), created, runs, failed}]}}`.

- A refresh run belongs to the version it ran: its job input carries `version` (also for failed runs).
- `events_created` / `updated` / `unchanged` are the run's `stored` counts in scraper0's shared store, not what a caller
  imported. Reads that only join a refresh already running record nothing (one refresh = one run).
- `triggers` come from `input.trigger`, written for runs since this shipped: `by` (read, refresh_now, schedule, learn,
  repair, lookup, write), `via` (api_key with the key's label and shown prefix, dashboard, scheduler). No person's name
  or secret is stored. Older jobs have `by: null`.
- Capped at 20,000 jobs per request (`truncated: true`). The same data is the Zer0 MCP tool `monitoring`.

## Analytics

```
GET /v2/analytics?action=&site_id=a,b&version=&days=30      any signed-in caller (viewer+), or an API key
GET /v2/analytics?action=fetch_events&site_id=a&from=2026-12-01&to=2026-12-17
```

What was done, the exact errors and the attributes that came back missing. Same window rules and the same platform-wide
numbers as `/v2/monitoring` (every tenant's runs; `days` 0 = all history, max 730; `from`..`to` are IST days). `action` is an
action name, or `learn` for learning and repair; `version` narrows to one version (use it with one site and one action).
`{"data": {window_days, since, until, generated_at, truncated, filters, catalog, cards, run_time, daily, errors, attributes,
attribute_runs}}`:

- `catalog`: every site, its actions (`entity`, `kind`, `mode`, `label`, `locked_version`) and their versions. Independent of
  the filters: it feeds the dropdowns.
- `cards`: one per action label, **named from the action's entity and kind** ("Events · read", "Issues · write"), so a new
  action needs no change. `done` is what the action produced: a list read counts items stored for the first time (`updated`
  next to it), a lookup counts successful lookups, a write counts submits that went through; `unknown` counts writes whose
  outcome is unknown (`write_records.status = outcome_unknown`). `runs` and `failed` count the runs.
- `run_time`: p50 / p95 seconds of the successful runs in the filter (the page shows it for one site).
- `daily`: per IST day, site, action, version and label: `done`, `failed`, `missing` and `dropped` (attribute → count). The
  charts group these.
- `errors`: the exact `jobs.error` text of the failed runs, grouped by site, action, version and message (digits and ids of
  8+ hex characters collapsed), with the latest text, `count`, `first_at`, `last_at`, `recent` (seen in the last 24 h),
  `latest_job_id` and `outcome_unknown`. Learning and repair failures carry the label "Learning and repair".
- `attributes`: per site, action and version, from the refresh results: `checked` items stored, `missing` (stored without an
  optional attribute) and `dropped` (thrown away for lacking a required one), all from the **latest** reporting run in the
  window (`runs`, `last_at`), because every run reads the same items again. In `daily`, a day shows its latest run.
  `attribute_runs` says how many refresh runs reported this (runs from before it was released did not).

A refresh job's result now carries `attributes: {checked, missing: {field: n}, dropped: {field: n}}`, written by
`site_runs.attribute_report` from the entity's fields.
## Local actions (run on a person's machine)

An action with `run_on: "local"` runs its browser work on the local runner of the person the caller names
([local-runner.md](local-runner.md) has the full contract). The endpoints above are unchanged; a local call adds one
body field:

```
POST /v2/sites/example-com/actions/render_page/read
{"input": {"url": "https://example.com/"}, "run_as": "asha@smalltech.in", "timeout_s": 60}
→ 200 {"data": {"site_id", "action", "version", "output": RenderWire, "job_id", "run_as"}}
→ 202 {"data": {"job_id"}}
→ 404 {"error": {"code": "runner_not_found", …}}
→ 503 {"error": {"code": "runner_offline" | "runner_busy" | "runner_lost", "message", "job_id"?}}
→ 422 {"error": {"code": "action_failed", "message", "reason": "<runner error code>", "job_id"}}
```

- **`run_as`** is the sign-in email of a member of the caller's tenant who has paired a runner. It is ignored on
  `cloud` actions, so existing calls are unchanged. On a local action it is required with an API key (422
  `invalid_input` when missing or blank) and defaults to the signed-in person in the dashboard. An API key can
  list the accounts with `GET /v1/runners`.
- **`input.url`** must be a page of the action's own site: strict `http(s)` syntax, and the host, scheme and port
  of the site's `base_url` (`https` is accepted for an `http` site, never the reverse). Anything else is 422
  `invalid_input` and nothing is queued. The exact rule: [local-runner.md](local-runner.md) "The same-site rule".
- **`auth`** is refused on a local read (422 `invalid_input`): credentials are never forwarded to a runner.
- **`run_on`** is part of `Action`, of every action entry in `SiteSummary` (cloud actions too), and of `Contract`
  (`"cloud"` unless stated). A local action's contract `curl` includes `"run_as"`. On create, `"run_on": "local"`
  without `"implementation": "render"` is 422 `invalid_input`.
- **Render actions** are the first local action type:
  `POST /v2/sites/{site_id}/actions {"name": "render_page", "implementation": "render"}` (tenant admin) creates a
  lookup action with `run_on: "local"` and a draft version 1, which is locked like any version. Its input is
  `{"url"}`, a page on that site; its output is the rendered page and the xhr/fetch calls it made (`RenderWire`).
  `Action.implementation` is then `"render"`. Learn, repair, refresh and schedules do not apply (422).
- **Local plan actions** (Phase 2): a lookup action plan with `run_on: "local"` (LinkedIn's `read_profile`,
  `read_company`, `search_people`, shipped as drafts on `linkedin-com`) is called like any lookup plus `run_as`; its
  `output` is the plan's output, and `calls` is added only when the plan declares captured calls. It may answer 503
  `runner_needs_login` (the person's runner is not signed in to the site) and 429 `runner_rate_limited` (pacing,
  with `retry_after_s`, `limit` and a `Retry-After` header; no job).
- **Settings** (Phase 2, tenant admin): `PATCH /v2/sites/{site_id}` `{"run_on"?, "pacing"?: {"min_interval_s",
  "daily_cap"}}` → `Site`, and `PATCH /v2/sites/{site_id}/actions/{name}` `{"run_on"}` → `Action`. `Site` gains
  `run_on`, `has_sign_in` and `pacing`; `SiteSummary` gains `run_on`. A render action is refused on a site that
  has a sign-in. Rules: [local-runner.md](local-runner.md) P2.3 and P2.5.
- **`base_url`** on `POST /v2/sites` is strict (Phase 2): two addresses pasted together, an empty port or a host
  without a real top-level name are 422 `invalid_input` ([local-runner.md](local-runner.md) P2.9).
- **LinkedIn reads for sales0** (Phase 3): `search_posts`, `recent_activity` and `company_page_text` are local
  plan actions like the above; a call may run for minutes (submit with `"timeout_s": 0`, then follow
  `GET /v1/jobs/{id}`), a success adds `usage` (`page_loads`, `scrolls`, `expands`, `menus`), and a failure may
  carry `safety` and `partial`. `pacing` gains `daily_page_loads`. Contract: [local-runner.md](local-runner.md)
  "Phase 3"; for sales0: [sales0-integration.md](sales0-integration.md).
- **Local writes** (Phase 5, scheduled posts of a LinkedIn company page): `…/write` on a `local` action adds
  `run_as`; a call still running at its `timeout_s` (0 included) answers 202 `running` instead of 409, and a replay
  of the key returns the stored outcome; a failure after the commit click is 409 `outcome_unknown` with a `reason`.
  `POST …/versions/{n}/dry-run` runs a version up to, never into, its commit step; write failures and dry runs keep
  evidence at `GET /v1/jobs/{id}/evidence` (and `…/evidence/screenshot`) for 14 days; new codes `not_page_admin`,
  `identity_mismatch`, `commit_unconfirmed`, `verify_failed` and the 429 `limit: "writes"`. Contract:
  [local-runner.md](local-runner.md) "Phase 5" (P5.5 to P5.9).

## Errors (v2 codes)

`site_not_onboarded`, `action_not_available`, `action_exists`, `invalid_input`, `action_failed`, `outcome_unknown`,
`forbidden`, `unauthenticated`. Local actions add `runner_not_found` (404), `runner_offline`, `runner_busy`,
`runner_lost`, `runner_needs_login` (503) and `runner_rate_limited` (429, no job; Phase 3 adds `limit` values
`page_loads` and `cooldown`). Phase 3 adds the 503 codes `runner_session_missing`, `site_rate_limited`,
`site_captcha`, `site_checkpoint` and `runner_outdated`, and the reason `site_http_error`
([local-runner.md](local-runner.md) P3.5). A local `action_failed` (422)
carries a `reason`: a runner code (`url_blocked`, `off_site_redirect`, `render_failed`, `job_timeout`,
`browser_unavailable`, `result_too_large`, `unsupported_job`, `invalid_result`, `cancelled`, and for plans
`plan_failed`, `invalid_plan`) with a `job_id`, or one of `invalid_render_options`, `plan_not_local`,
`signed_in_site` with no job (refused before queueing). The `reason` is the job's `error_code`, unchanged. Two a caller may want to tell
apart: `url_blocked` (the runner refused the URL, or the page went to an address that is not public) and
`off_site_redirect` (the page ended on another host or port than the one asked for; the message names both, and
nothing of the page is returned). The table, and what each failure carries, is in
[local-runner.md](local-runner.md) "Failure reasons".

## Behaviour details

- **writes and timeouts.** The first call that times out returns 409 `outcome_unknown` (not 202).
  202 `running` is returned to a call with the same key while the first one is still running; it also carries
  `"replayed": true`. If the timed-out job later finishes, its record takes the real outcome (`succeeded` with output,
  or `failed` when it failed before the submit step), so a later replay returns that. Write `timeout_s` max is 600.
- **"submit step began"** is signalled by the connector through a progress event (`submitting…`, or
  data `{"submit_started": true}`), persisted before the submit click. Failure or crash after it → `outcome_unknown`;
  before it → `failed` (422 `action_failed`, same key may re-run).
- **refresh jobs belong to the tenant whose read started them.** Another tenant that joins gets the same
  `refresh_job_id` but `GET /v1/jobs/{id}` returns 404 for it; just call read again.
- **what the store returns.** A read returns the items seen in the *last successful* scrape (items that
  disappeared from the site are not returned). The store keeps items whose end (or start) is yesterday (IST) or later.
  A run with 0 items after a run that had items counts as a failure and leaves the stored items untouched.
- **broken actions** keep serving stored items with `health: "broken"` and retry their refresh at most
  once an hour; a successful refresh, or locking a repaired version, makes them `locked` again.
- **learn / repair.** Both create a new draft version immediately (returned `version`), filled by the
  job, and always look at the live site again. A failed learn (or a learned plan that produces no items when run
  without AI) leaves that version `broken` with `preview.error`. On a code list action, learn or repair is a
  verification run of the connector (draft code version). Lookup and write actions can't be learned: 422.
- **lock.** Unknown version → 404 `not_found`; a version still being learned or `broken` → 422
  `invalid_input`. Locking resets freshness, so the next read refreshes with the new version.
- **categories.** If the model answers a category not in the caller's list, `OTHER` is used when the
  list has it, else the last category. Verdicts are only cached when the AI answered.
- **Extra fields:** `Version` also has `job_id`; `Site.created_by_tenant` is the tenant slug (null for seeded sites);
  versions are listed newest first; lookups run as a `connector` job (visible in `GET /v1/jobs/{id}`). Only list
  refreshes count towards `consecutive_failures` / broken (lookups and writes fail for caller reasons too).

## Plan actions (lookups and writes as data)

An action can run from an **action plan** ([recipes.md](recipes.md), "Action plans") instead of a code connector.
`Action.implementation` is then `"plan"`.

```
POST /v2/sites/{site_id}/actions  (tenant admin)
     {"name": "track_issue", "plan": {…action plan…}, "entity": "issue_status"}     // kind and mode come from the plan
     → 201 {"data": Action}      draft; version 1 (draft) holds the plan           | 422 invalid_input (plan: …)
POST /v2/sites/{site_id}/actions/{name}/versions  (tenant admin)   {"plan": {…}}
     → 201 {"data": Version}     a new draft version (an edited or repaired plan)   | 422 if the mode changes
POST …/versions/{n}/lock        as for any action; the action's input and output schema follow the locked plan
```

- **Calls are unchanged:** `…/read` with `{"input", "auth"}` for a lookup, `…/write` with `Idempotency-Key` for a
  write, and the same responses and error codes.
- **Input is checked against the plan first.** A bad input is 422 `invalid_input`, and nothing reaches the site.
- **Writes:** a failure before the plan's commit step is 422 `action_failed`; from the commit step on it is 409
  `outcome_unknown`.
- **Verification:** when the plan has `verify`, the write job's result has `write.verified` and `write.verify`
  (`GET /v1/jobs/{job_id}`). The 200 response itself is unchanged.
- **Jobs:** a plan lookup runs as a `site_lookup` job; its result has `data` and `plan_run`.
- **Shipped plans:** `smartoneblr-com`'s `track_issue` and `report_issue` are action plans
  (`site_plans/smartoneblr-com/`), seeded as draft version 1 and not callable until an admin locks a version. When a
  release changes a shipped plan, startup adds it as the next draft version (once); the locked version keeps serving
  until an admin locks the new one. Migration 0004 turned the former `*_plan` actions into these two and removed the
  code actions they replaced. `mahitikanaja-karnataka-gov-in`'s `fetch_issues` is shipped the same way.

