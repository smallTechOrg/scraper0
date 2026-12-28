# sales0 integration: scraper0 as a second backend for sales0's LinkedIn reads

sales0 reads LinkedIn today through its own worker (a Chrome profile it drives: `sales0/scraper/`). From Phase 3,
scraper0 can do the same reads from the **local runner** of the person whose LinkedIn account is used
([local-runner.md](local-runner.md) "Phase 3"). sales0 keeps its worker; it gains a second backend that calls
scraper0 over HTTP (roadmap Phase 4, built in the sales0 repo). Later the old worker is deprecated.

This file is the contract sales0 builds against. Field definitions live in [local-runner.md](local-runner.md) P3.1
and P3.2 (one fact, one place); this file says how to call, how to read the answers and how to react.

## What scraper0 serves

| sales0 today | scraper0 action (site `linkedin-com`) | One call is |
|---|---|---|
| `LinkedInSearcher.scan` / `search` (keyword discovery) | `search_posts` | ONE pass: one query, one date filter, one sort, with scrolling, "see more" and "Copy link to post" |
| `profile_watch.scan_profile` (watch) | `recent_activity` | one person's `/recent-activity/all/` or one company's `/posts/` page |
| `company_page.read_company_page` (research) | `company_page_text` | one company page as visible text |
| (prospect research) | `read_profile`, `read_company`, `search_people` (Phase 2) | one page |

Pass planning (`variants.plan_passes`), triage, merging across passes, per-run and per-keyword caps, keyword pauses
and sales0's own cool-down bookkeeping all stay in sales0.

## Auth and accounts

- **Auth:** a scraper0 tenant API key, header `X-API-Key: s0k_…` (created under **API keys** in the scraper0
  dashboard). The key's tenant is the workspace; no `X-Tenant` header is needed.
- **Whose LinkedIn:** every call names the person with `"run_as": "<their scraper0 sign-in email>"`. Only that
  person's paired runner runs it, in the Chrome profile where they signed in to LinkedIn. The person must have
  paired a runner (`scraper0 agent pair`), be signed in (`scraper0 agent login linkedin-com`) and keep
  `scraper0 agent run` running.
- **Discovery:** `GET /v1/runners` (API key, read-only) lists the tenant's runners:
  `[{"account": {"email", "name"}, "status": "online" | "offline" | …, "busy", "sessions": {"linkedin-com":
  {"state": "ok" | "logged_out", "checked_at"}}, "pacing": {"linkedin-com": {"page_loads_today", "page_loads_cap",
  "cooldown": {"kind", "until"} | null}}}]` (P3.12). Use it before a run to skip an account that is offline, signed
  out or cooling down.

## Calling an action

Every action is a `/v2` lookup read ([api-v2.md](api-v2.md)):

```
POST {SCRAPER0}/v2/sites/linkedin-com/actions/{action}/read
X-API-Key: s0k_…            Content-Type: application/json
Idempotency-Key: run-812/kw-3/pass-1            (optional, 1 to 200 characters: your own name for this call)
{"input": {…}, "run_as": "asha@smalltech.in", "timeout_s": 0}
```

- **Always submit with `"timeout_s": 0`** and follow the job: a `search_posts` pass takes 1 to 10 minutes (paced
  like sales0's worker: 3 to 9 s between page actions). `timeout_s` 0 checks everything, queues the job and
  answers at once; a refusal (offline, paced, cooling down, bad input) is still answered at once with no job.
  (`timeout_s` up to 300 is accepted and holds the request open; keep it at 25 or below behind any proxy that
  cuts requests at 30 s.)
- **Send an `Idempotency-Key`, and send the call again when its answer is lost** (a dropped connection, a timeout, a
  restart of your own). The same key answers the job the first call queued, `{"data": {"job_id", "replayed": true}}`
  or its result when it has ended, and never reads the page twice. A repeat needs no online runner and is not paced. A
  refusal with no `job_id` (429, 503 `runner_offline`, 404, 422) queued nothing: send the same key again later. To read
  again on purpose, after a failure for example, use a new key. The same key with another `run_as` or input is 422
  `invalid_input`. Details: [local-runner.md](local-runner.md) P3.15.
- **202** `{"data": {"job_id": "job_…"}}` → poll `GET /v1/jobs/{job_id}` every 5 s, or stream
  `GET /v1/jobs/{job_id}/events` (SSE: `progress` events carry `page_loads`, `scrolls`, `cards`, `posts`; a `done`
  event ends it). A poll also enforces the job's deadlines, so a runner that never picked the job up shows as
  failed within the 20 s claim window.
- **Finished** (`status` `succeeded`): `data.result.data` is the action's output, `data.result.usage` is
  `{"page_loads", "scrolls", "expands", "menus"}`, and `data.result.runner` is `{"runner_id", "agent_version",
  "duration_ms"}`.
- **Failed** (`status` `failed` or `cancelled`): `data.error_code` is the **runner's code** (the table
  [Polled job codes](#polled-job-codes) below; e.g. `page_budget`, `site_captcha`, `plan_failed`), not the `/v2`
  code (a polled job never says `action_failed` or `runner_rate_limited`). `data.error` is the runner's message,
  without the "(… paused until HH:MM India time)" text the `/v2` 503 adds. `data.result` holds `{"error": {"code",
  "message", "step", "evidence"}, "runner": {"runner_id", "agent_version", "duration_ms"}, "partial"?: {"output"},
  "usage"?, "safety"?: {"kind", "url", "cooldown_until"}}` (`runner` is always there when the runner reported the
  failure). `partial`, `usage` and `safety` are **omitted** when there is none, and a failure the server
  itself records (`runner_offline`, `runner_busy`, `runner_lost`) has `data.result` null: read every one of them
  as "absent or null", with `.get`. A polled job's `safety` has **no `retry_after_s`**: compute the pause as
  `cooldown_until - now` (`cooldown_until` is null for `session_missing`, which sets no pause).
- A synchronous call that finishes within its `timeout_s` answers 200 `{"data": {"output", "usage"?, "job_id",
  "run_as", …}}`, and a failure answers with the HTTP status and code of the [`/v2` table](#errors-and-how-sales0-reacts)
  below, with `job_id`, `safety` (adding `retry_after_s`), `partial` and `usage` in the error body, each an
  explicit null when absent, and the pause's end appended to the 503 message.
- **Cancel:** `POST /v1/jobs/{job_id}/cancel`. The runner stops at its next check (seconds) and the job ends
  `cancelled`.
- **One call in flight per `run_as`.** A runner runs one job at a time; a second job for the same person waits at
  most 20 s and then fails `runner_busy`. sales0 must serialise calls per account (its worker already does).

### Inputs

| Action | Input |
|---|---|
| `search_posts` | `keywords` (required, ≤ 200 characters: the pass's query, e.g. a quoted or hashtag variant), `date_posted` (`past-24h` \| `past-week` \| `past-month`, default `past-week`), `sort` (`date_posted` \| `relevance`, default `date_posted`; sales0's `latest` is `date_posted`), `max_posts` (1–80, default 20), `max_scrolls` (0–20, default 20), `max_expands` (0–40, default 40), `max_permalinks` (0–15, default 15; 0 opens no menu) |
| `recent_activity` | exactly one of `profile` (a profile URL or handle) or `company` (a company URL or slug); `max_posts` (1–15, default 15), `max_scrolls` (0–20, default 20), `max_expands` (0–40, default 40). Never opens a menu. |
| `company_page_text` | `company` (a company URL or slug) |

- **Profile and company values.** sales0 may pass its stored `profile_slug` as is: `in/<handle>` for `profile`,
  `company/<slug>` for `company`. Also accepted: the bare handle or slug, `/in/<handle>` or `/company/<slug>` with
  any trailing path, and a LinkedIn URL (with or without scheme, `www.` or a short subdomain like `m.`, any trailing
  path or query). Decoded Unicode (`josé-garcía`) is fine as typed; percent-escapes are fine too. Refused with 422
  `invalid_input` (`<field>: invalid value`): `in/…` sent as `company` or `company/…` as `profile`, a bare `x/y`
  (`acme/about`, `school/acme`), a handle under 3 or a company slug under 2 characters, dots only or `..`, other
  hosts (`linkedin.com.evil.org` included), spaces, backslashes, zero-width characters and encoded `.`, `/`, `\`.
  Exact rules: [local-runner.md](local-runner.md) P3.1 "Profile and company inputs". For a Unicode value the
  echoed URL fields (`search_url`/`activity_url`, `company_url`) carry the Unicode form, not percent-encoded;
  compare slugs, not those strings.

Example, one discovery pass:

```bash
curl -sS -X POST "$SCRAPER0/v2/sites/linkedin-com/actions/search_posts/read" \
  -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"input": {"keywords": "hiring ai trainer", "date_posted": "past-week", "sort": "date_posted",
                 "max_posts": 20}, "run_as": "asha@smalltech.in", "timeout_s": 0}'
# → 202 {"data": {"job_id": "job_8f…"}}
curl -sS "$SCRAPER0/v1/jobs/job_8f…" -H "X-API-Key: $KEY"
# → {"data": {"status": "succeeded", "result": {"data": {"posts": [...], "stop_reason": "no_growth", …},
#                                              "usage": {"page_loads": 1, "scrolls": 6, "expands": 9, "menus": 4}}}}
```

### Outputs

`search_posts` and `recent_activity` return a **FeedResult**, `company_page_text` returns `{company, company_url,
title, url, text, page_loads}`: fields, types and the 1:1 mapping onto sales0's `ScrapedPost`, `raw_card` and
`KeywordScrapeResult` are in [local-runner.md](local-runner.md) P3.2. Building a sales0 `KeywordScrapeResult` from
one call:

```python
KeywordScrapeResult(keyword=out["keywords"], posts=[scraped_post(p) for p in out["posts"]],
    scrolls=out["scrolls"], parse_errors=out["parse_errors"], drift_warning=out["drift_warning"],
    cards_found=out["cards_found"], no_results=out["no_results"], field_misses=out["field_misses"],
    strategy=out["strategy"], permalink_attempts=out["permalink_attempts"],
    permalinks_found=out["permalinks_found"], passes=1, expanded=out["expanded"],
    stop_reason="max_scrolls" if out["stop_reason"] == "deadline" else out["stop_reason"],
    page_loads=out["page_loads"], layout_sample=None)
```

`scraped_post(p)` is `ScrapedPost(**{k: p[k] for k in ScrapedPost fields})` with `posted_date =
date.fromisoformat(p["posted_date"]) if p["posted_date"] else None`. sales0 merges passes by `source_ref` (first
sighting wins) exactly as `_scan_keyword` does, and sums `scrolls`, `expanded`, `page_loads`, `permalink_*` and
`field_misses` across them.

- **Which id is stable.** `source_ref` is the best id a call could get, so the same card can be `urn:li:activity:N` in
  one call and `ck:<component key>` in another that copied no link for it (`max_permalinks` lower or used up). The id
  that stays the same is `raw_card.component_key`, when the card has one. To merge calls, treat two posts as one when
  they share a `source_ref` **or** a component key, unless both have a URN and the URNs differ; keep the URN.
- **Short links.** LinkedIn's "Copy link to post" now often copies `https://lnkd.in/p/<code>`. The runner never
  follows it (that would be a request off LinkedIn from the person's machine): it is returned in
  `raw_card.copied_url`, counted in `short_links` and in `permalinks_found`, and the post's `url` stays what it
  would be without it. sales0 resolves it with its existing `permalink.resolve_short_link` (from the sales0
  server, not the person's machine) and applies the result with `search.apply_links`.
  *Live gate (2026-12-23): every captured link was a short link; one anonymous HEAD resolved it to
  `/posts/<slug>-<activity id>-<x>/` with a query carrying `rcm=` — the SHARER's own member id. sales0 must keep
  the path only (its resolver already drops the query) and never store that query.*
- **Permalinks are captured in the same call**, for the first `max_permalinks` posts in page order that have no
  URN (the page does not stay open between calls, so "capture after triage" is not possible). Pass a smaller
  `max_permalinks` to spend fewer menu operations.
- **Watch:** `recent_activity` returns every post on the activity page, as sales0's `scan_profile` does; sales0
  keeps applying `own_posts(posts, slug, profile_url)` with `slug` = `in/<handle>` or `company/<slug>`.
- **Company page:** `CompanyPageText(title=out["title"], url=out["url"], text=out["text"])`.

## Errors and how sales0 reacts

| Answer | Meaning | sales0 reaction |
|---|---|---|
| 200 / job `succeeded` | the output | build the result above |
| 202 | queued | poll the job |
| 429 `runner_rate_limited`, `limit: "interval"` | calls for this person on LinkedIn are less than 20 s apart | wait `retry_after_s` (also the `Retry-After` header), then send the same call; not an error |
| 429 `runner_rate_limited`, `limit: "page_loads"` or `"daily"` | the person's daily LinkedIn budget in scraper0 is used up (2000 page loads; resets at midnight India time) | end the run as sales0 does for its own budget (`stop_reason` `page_budget`) |
| 429 `runner_rate_limited`, `limit: "cooldown"` (`cooldown_kind`) | scraper0 is pausing this person's LinkedIn after a safety stop | treat as sales0's `safety_cooldown`: refuse new runs on the account until `retry_after_s` |
| 503 `site_rate_limited` · `site_captcha` · `site_checkpoint` (`safety.kind` `rate_limited` · `captcha` · `checkpoint`) | LinkedIn showed a safety page; the runner stopped at once | raise `AccountSafetyStop(kind, safety.url)`: abort the run, never retry, keep `partial.output.posts`. scraper0 already paused the account (15 min after rate limit or captcha, 5 min after a checkpoint); sales0 may keep its own longer cool-down |
| 503 `runner_needs_login` (`safety.kind` `logout`) | the profile is signed out (a login page, an authwall, or the session cookie vanished mid-run) | `AccountSafetyStop("logout")`: account `needs_attention`, ask the person to run `uv run scraper0 agent login linkedin-com`; scraper0 pauses 5 min, or until that login succeeds |
| 503 `runner_session_missing` (`safety.kind` `session_missing`) | the profile has no LinkedIn session cookie; nothing was opened | `SessionMissing`: account `not_connected`, no cool-down |
| 503 `runner_offline` | the person's runner is not running | skip the account for now ("start `scraper0 agent run`") |
| 503 `runner_busy` | another call for this person is running | a sales0 bug (one call per account); wait 30 s and retry once |
| 503 `runner_lost` | the machine stopped answering mid-call | the keyword failed (like `BrowserClosed`): no cool-down, retry later |
| 503 `runner_outdated` | the person's scraper0 checkout is too old for this action | ask them to update the checkout and restart `scraper0 agent run` |
| 404 `runner_not_found` | `run_as` has no paired runner in this workspace | configuration error |
| 422 `action_failed`, `reason` `site_http_error` · `job_timeout` · `plan_failed` · `off_site_redirect` · `url_blocked` · `result_too_large` · `invalid_result` · `cancelled` | this call failed; the account is fine | a keyword `ScrapeError`; sales0's consecutive-error breaker keeps counting (scraper0 also pauses the account for 15 min after 5 `site_http_error`/`job_timeout` failures in a row) |
| 422 `invalid_input` | a bad input | a bug in the adapter |
| 404 `action_not_available` | the action has no locked version | ask a scraper0 admin to lock it |
| 401 `invalid_api_key` · `unauthenticated` | the key is wrong or revoked, or none was sent | configuration error: stop the run, never retry |
| 403 `tenant_suspended` · `forbidden` | the workspace is suspended, or the key may not do this | configuration error: stop the run, never retry |

Every error has one shape, and its details sit next to `code` inside `error`:

```json
{"error": {"code": "runner_rate_limited", "message": "…", "limit": "interval", "retry_after_s": 14}}
{"error": {"code": "runner_rate_limited", "message": "…", "limit": "cooldown", "retry_after_s": 540,
           "cooldown_kind": "captcha", "cooldown_until": "2026-12-28T11:09:00+00:00"}}
```

`safety` or its `url` can be absent: fall back to `result.error.evidence.url`, then to `https://www.linkedin.com/`.

A failure caused by a safety stop, a page budget or a cancel carries `partial`: the posts the runner had read
before it stopped (possibly `truncated`, never expanded later). Keep them; they are as valid as a finished pass's.

### Polled job codes

The table above is what `/v2` answers. A job followed with `GET /v1/jobs/{job_id}` (the `timeout_s: 0` path)
ends with the runner's own code in `data.error_code` instead; `/v2` maps the same codes onto the table above
(`page_budget` → 429 `limit: "page_loads"`; the 503 codes unchanged; everything else → 422 `action_failed` with
`reason` = the code). Read `data.result` with `.get` (every key may be absent, and `data.result` itself may be
null).

| `status` / `data.error_code` | Meaning | sales0 reaction |
|---|---|---|
| `succeeded` | the output | build the result above |
| `failed` / `page_budget` | the call reached its page budget mid-run | page budget stop: end the run with `stop_reason` `page_budget`, keep `result.partial.output.posts` |
| `failed` / `site_rate_limited` · `site_captcha` · `site_checkpoint` | a LinkedIn safety page; the runner stopped at once | `AccountSafetyStop(result.safety.kind, result.safety.url)`, keep `partial`; cool-down until `result.safety.cooldown_until` (no `retry_after_s` here: compute it) |
| `failed` / `runner_needs_login` | signed out mid-run | `AccountSafetyStop("logout")`, as the 503 row above; cool-down until `cooldown_until` (5 min, or until `agent login` succeeds) |
| `failed` / `runner_session_missing` | no LinkedIn session cookie; nothing opened | `SessionMissing`, as the 503 row above; `cooldown_until` is null (no cool-down) |
| `failed` / `runner_offline` · `runner_busy` (at the 20 s claim deadline) · `runner_lost` · `runner_outdated` | as the 503 rows above | as the 503 rows above (`data.result` is null for the first three) |
| `failed` / `site_http_error` · `job_timeout` · `plan_failed` · `off_site_redirect` · `url_blocked` · `result_too_large` · `invalid_result` · any other code | this call failed; the account is fine | a keyword `ScrapeError` (keep `partial` when present, e.g. after `site_http_error`); the breaker keeps counting |
| `cancelled` (`error_code` `cancelled`, or none when cancelled before the runner started); also `failed` / `cancelled` | sales0 cancelled it (a runner-reported `cancelled` with no server cancel ends `status` `failed`, `error_code` `cancelled`; effectively unreachable today) | cancelled: keep `partial` when present, no error count. Treat `error_code` `cancelled` as cancelled whatever the `status` |

`data.error` keeps the runner's words: it never has the "(… paused until HH:MM India time)" suffix of a `/v2` 503
message. Show the pause from `cooldown_until` (or `GET /v1/runners` `pacing`).

## Page loads and limits: who enforces what

- **A page load** is one top-level navigation the runner starts (counted when attempted, even if it fails). This
  is the same unit as sales0's `scrape_max_pageloads_per_day`. Scrolls, "see more" clicks and menu operations are
  not page loads; each call caps them (`max_scrolls`, `max_expands`, `max_permalinks`) and reports them in `usage`.
  Every Phase 3 action is one page load.
- **scraper0 enforces, per person and site, across all callers and workspaces:** at least 20 s between the starts
  of two calls; at most 2000 page loads and 2000 calls per India-time day; cool-downs after safety stops; the pace
  inside a call (3 to 9 s, randomised, before every page action). Admins can only tighten these
  (`PATCH /v2/sites/linkedin-com {"pacing": {…}}`).
- **sales0 keeps** its runs per day, keywords per run, posts per day and per keyword, keyword pauses (20 to 60 s)
  and its own page-load budget, counting `usage.page_loads` of every call. scraper0's budget is the outer fence: it
  also counts calls from other callers on the same account.

## Versioning

- The contract of each action (`GET /v2/sites/linkedin-com/actions/{action}/contract`) names its locked `version`
  and its input and output schemas. A new locked version that changes an output field is announced in scraper0's
  `NOTES.md`; additive fields may appear at any time, so parse leniently.
- Error codes (of both tables) and `limit` values listed here are stable; any code not listed in the table that
  applies (the `/v2` table for a synchronous answer, [Polled job codes](#polled-job-codes) for a polled job) is a
  `ScrapeError`. `page_budget` is a listed polled-job code, never a `ScrapeError`.

## Phase 4: the sales0 PR (built in the sales0 repo, not here)

- `linkedin_accounts.backend` gains `scraper0` and a column `scraper0_run_as` (the person's scraper0 email).
  Settings: `SALES0_SCRAPER0_BASE_URL`, `SALES0_SCRAPER0_API_KEY` (secret).
- `sales0/scraper/scraper0_backend.py`: a `Scraper0Searcher` with the `LinkedInSearcher` surface the jobs use
  (`__enter__` checks `GET /v1/runners` for the account: online, signed in, not cooling down; `scan(keyword,
  max_posts)` runs `plan_passes` and one `search_posts` call per pass, merging as `_scan_keyword` does;
  `capture_links` returns the links already captured, short links resolved; `page_loads`; `close`), plus
  `read_company_page` and `scan_profile` equivalents over `company_page_text` and `recent_activity`.
- The discovery, watch and research jobs choose the backend per account; the laptop worker path is unchanged.
- Tests against a fake scraper0 (`httpx.MockTransport`) for every row of both reaction tables (the `/v2` answers and the polled job codes, with `usage`, `partial` and
  `safety` both absent and null), and one live keyword
  on a real account through scraper0.
