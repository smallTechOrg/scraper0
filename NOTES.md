# NOTES — scraper0

Working notes on how the current system behaves and why. The contracts are in `spec/`.

## Model

- **Onboarding is the only way in.** Sites → actions → versions → lock. Callers use `site_id` + action only.
  Learned actions are reads of the built-in `event` entity. The event sites (teameverest.ngo, mybharat.gov.in, ivolunteer.in) ship as learned recipes in `site_plans/`; no site runs as code.
- **One recipe format: plans** ([spec/recipes.md](spec/recipes.md)), frozen into each version. Learning uses a crawler
  with in-memory scratch knowledge for that run only: layout rules, link hints, page cache. Nothing learned outlives
  the run except the plan.
- **Minimum AI.** AI is used to learn and repair, and at run time only in plan steps that declare it (`ai`,
  `captcha`). Each such step is accounted per step. A refresh of a plan without them makes zero AI calls; a test
  asserts this.
- **One item store,** shared by every tenant, keyed (site, action, item_key) → `itm_…` ids. Every refresh bumps
  `last_seen_at`; `updated_at` moves only on content changes. Image links are not content.
- **Images are links only.** Copying images is the caller's job. Signed links carry `image_expires_at`, and a read
  rescrapes first when stored links expire within 10 minutes.

## Behaviour worth knowing

- **The preview is a cold run.** A learn ends by running its plans with no browser and no AI. The preview is that
  output, so a draft shows exactly what refreshes will produce. If that run yields nothing, the version is `broken`.
- **Failures:** a failed refresh (a step error, a failed `expect`) keeps the
  stored items and counts toward `consecutive_failures`. A run whose events have all ended, or that finds nothing usable after the
  list step passed, is a success: the stored items it no longer sees drop out of reads. A recipe whose list step
  has `expect.min_items` fails when the list itself is empty; the three shipped event recipes do not have it, so a
  site with no events is an empty success for them. A paged list
  that ends short of the API's reported total (a 403, an empty page) fails as incomplete, unless it is within an item
  or two (or 10%), which a live list drifts by while it is paged. After 3 the action is `broken`, and a repair learns a
  new draft for an admin to lock.
- **Server-rendered sites:** the plan's link patterns come from the detail pages that produced items while learning.
  `entry.navigate` records the home-page link to the list page, so a moved list page is found again (the run stats
  then say `entry: navigate`).
- **Search APIs (POST):** the request body is kept as captured, except that confirmed paging parameters become
  `{page.value}` and a date equal to today becomes `{today}` (only when changing it changes the results). Credential
  headers are never stored. A needed token is captured at run time from the response it came from, and if it can't
  be found the site isn't learned.
- **Cloud Tasks deadline is 30 min** (< the 60-min Cloud Run timeout). The request keeps running, and the retry finds
  the job already claimed. Background jobs therefore get about 60 min.
- **Captcha:** the vision AI reads it (`core/captcha.py`); a plan's captcha step sets the prompt, the image cleanup
  and which characters to keep. EasyOCR was removed with the BBMP connector (2026-12-03): it was never enabled.
- **Shipped event recipes (SMA-227).** The three event sites were code connectors; their `fetch_events` is now a recipe
  scraper0 learned itself (staging, 2026-11-28, checked by an admin), kept in `site_plans/<site>/fetch_events.json`.
  `seed_shipped_recipes` locks it on a fresh database and converts a leftover code action in place (same action row, so
  item ids hold), once; after that the action is the admins'. Migration `0006` deletes the experimental
  `fetch_events_learned` actions. The recipes are slower than the connectors were (the first refresh of teameverest.ngo
  takes about a minute: it reads up to 60 event pages, one second apart). Differences from the connectors, checked on
  staging 2026-12-17 (same minute, same site data):
  - MyBharat: 102 to 113 events against 104 for the connector (the numbers move with the day). The recipe asks only for
    Upcoming events (`event_from_date > today`); the connector also read the Ongoing tab. A default read returns events
    starting today or later, so Ongoing events that started earlier never reached callers with either; events starting
    *today* are the one case not proven equal. Addresses are built like the old code (address or address_1, district,
    state, pincode). The old fallbacks for a missing organiser or link are not needed on today's data (0 of 135 records).
  - iVolunteer: 20 against 20. The recipe reads the first result page only (50 of 55 events), has no `end_time` (the
    endpoint it learned does not send `endDate`). An event without an image of its own gets the site's logo, as the
    connector gave it: the engine drops an image repeated across items as a stand-in, so the recipe carries
    `"defaults": {"image": <the logo>}`, applied after that (migration `0007` adds it to an action that had already
    converted). It stores no coordinates, like
    the connector: the learned mapping read the single `"lat,lon"` string into both fields and stored a wrong number in
    each, so the mapping was removed. `LocationType: Virtual` now means online (a boolean field reads "virtual" and
    "online" as true).

## Schema

Alembic: the baseline (`migrations/versions/0001_baseline.py`) and `0002_router0_only` (AI providers that call router0
become kind `router0`; any other provider is disabled). A database built from an older history than the baseline must
be reset before deploying.

## Sign-in: Google via Zer0 only

Like every Zer0 agent (tools0, sales0, cloud0, router0, chatbot0): OIDC code + PKCE against zer0.smalltech.in, ID token
verified against Zer0's JWKS, then scraper0's own `s0_session`. No passwords, no invite links, no bootstrap admin:
platform admins are the people with the Zer0 role `admin` for scraper0 (synced at every sign-in), `editor` keeps the
person's scraper0 tenant memberships, `viewer` is read-only. Migration `0003_zer0_sign_in` cleared every password hash,
ended every session and turned pending invites into memberships; users are linked to Zer0 by verified email at their
first sign-in. Migration `0005_drop_password_hash` dropped the unused `users.password_hash` column.

## MCP for Zer0

`POST /mcp` (api/mcp.py, tools in services/mcp_tools.py; spec/api.md "MCP for Zer0"): bearer `SCRAPER0_MCP_TOKEN` plus a
verified `X-Zer0-Identity` on every tool call, read tools only. Job inputs are never returned: they can hold encrypted
portal logins and complaint payloads.

## Monitoring dashboard

`GET /v2/monitoring`, the Monitoring page and the MCP tool `monitoring` (services/monitoring.py): counted at request time from the
jobs table, per site / action / version, platform-wide (every tenant's runs; same for everyone). A refresh job's input
holds the `version` it ran, so failed runs count against the right version; its result holds `stored.created/updated/
unchanged`. New jobs also carry `input.trigger` (`by`, `via`, API key label + prefix): routes pass
`monitoring.trigger_from(principal, by)`, the scheduler passes `schedule`/`scheduler`. Runs from before it shipped have no
trigger. A reader that joins a refresh already running records nothing (only the run's starter is known).

## Analytics

`GET /v2/analytics`, the Analytics page (`/app/analytics`) and services/analytics.py. Counted at request time from jobs, like
Monitoring. Cards are named from each action's entity and kind (`Events · read`); nothing about events, issues or any other
entity is typed into the code. Errors are `jobs.error` verbatim, grouped by message with numbers collapsed. Attributes missing
are recorded per run: a refresh writes `result.attributes` (`site_runs.attribute_report`: optional attributes stored empty,
required ones dropped, from the entity's fields and the engine's drop counts). Runs from before that have no such record and
are left out; the page says how many runs report. AI spend is deliberately not shown (the numbers live in `ai_usage`, priced
from the provider's per-million-token prices, which default to 0).

## AI: router0 only

Every LLM call goes through router0 (`core/llm.py`). Groq, Anthropic and arbitrary OpenAI-compatible endpoints were
removed; a provider row is a router0 key plus router0 model names, and rows of another kind are never used.

## Running the checks

```bash
uv run pytest                     # offline, SQLite
SCRAPER0_TEST_POSTGRES_URL=postgresql+psycopg://scraper0:pw@127.0.0.1:55432/scraper0 uv run pytest   # Postgres, 3-connection limit
uv run pytest -m network          # live portal checks
uv run ruff check src tests
cd frontend && npx tsc --noEmit && npm run lint && npm run build
```

`playwright install chromium` may remove older Chromium builds from `~/Library/Caches/ms-playwright`, which other
repos on the same machine may need.


## Learner gaps closed (2026-11-28)

After the first learned-vs-connector comparison, these generic mechanisms were added (`spec/recipes.md` has the
detail; `tests/test_learner_gaps.py` has an offline fake site for each):

- **Values beyond visible text:** rules read attributes, meta tags, encoded values and inline JSON (`decode`).
- **Templates, not URL patterns:** rules are shared across URL patterns of one template; the AI budget is per
  template and pattern; detail pages go to the AI one at a time.
- **Why learning cost 30 AI calls before:** a static site was rendered page by page once one page had been
  rendered, and every rendered page asked the AI to map its analytics calls. Both are fixed.
- **Paging:** stops at the API's total; caps are settings and reported when hit; page size is raised; unstable
  order gets a confirmed tiebreaker or is swept.
- **Links:** the item's own URL key, script URLs, or click-and-see in the browser, verified by a GET.
- **Listing discovery:** a thin seed gives way to the site's listing page.
- **Placeholder images** count as no image.
- **AI answers:** unbalanced JSON is repaired; site chrome (logos, header images) is not offered as a picture.

Not covered: values that exist only after a script computes them (a derived end time), and sites whose listing
has no link that names it.

## Action plans: browser steps, sessions, captcha, writes (2026-11-28)

- `core/action_plans.py` runs lookups and writes from data in a browser: `browser`, `session`, `captcha`, `extract`,
  `expect`, `any_of`, with `commit` and `verify` for writes. List plans (`core/plans.py`) are unchanged; `plans.validate`
  routes `"kind": "action"` plans to the new module.
- `Renderer.session(fn)` runs a whole browser session on the existing browser thread, with the same SSRF guard.
  Sessions are serial with renders: a long write holds the browser while it runs.
- The BBMP connector is translated into two plans (`site_plans/smartoneblr-com/`), seeded as draft actions
  `track_issue_plan` and `report_issue_plan`. The code connectors stay until the plans are locked and proven.
- Checked against the real portal, read-only: the track plan returns the same output as the code connector for a
  real complaint number, and the report plan's login-modal targets all match. **The report plan has never been run
  past the login modal on the real portal** (it files real complaints, and there are no credentials here).
- The captcha solver still lives in `connectors/bbmp/captcha.py`; move it to `core/` when the connector goes.
  (Done 2026-12-03: see below.)
- Browser tests are marked `browser` (run with `uv run pytest -m browser`); they use `tests/fake_portal.py`.

## SmartOne BLR runs on plans only (2026-12-03)

- Both plans were proven on staging: `report_issue_plan` v2 filed complaint 21319962 (#local issue 1013) and
  `track_issue_plan` v1 matched the code connector on real complaint numbers. The code connector (`connectors/bbmp/`)
  is removed.
- The plans now carry the plain names `track_issue` and `report_issue`, so #local's calls reach them unchanged.
  Migration 0004 deletes the code actions and renames the `*_plan` actions, keeping their versions and lock, and moves
  idempotency records with them (on a clash the record that knows more wins, so a filed complaint still replays).
- `report_issue.json` is staging's v2: the description must be letters and spaces (SmartOne's rule), checked twice:
  by the input pattern and by an `expect` on SmartOne's alert. Its captcha step spells out the prompt, cleanup and
  kept characters, which `core/captcha.py` reads (EasyOCR is gone).
- Startup adds a changed shipped plan as the next draft version, never locked: production gets v2 as a draft to lock.
- The dashboard lets admins lock write drafts, with a warning that writes submit for real. The API still lets any
  workspace admin lock any shared action; restricting write locks to platform admins is a follow-up.

## Local runner: spec written (2026-12-22, SMA-187)

Spec only so far; nothing is built. Contract: `spec/local-runner.md`; phases and slices: `spec/roadmap.md`; AI use:
`spec/agent.md`.

- A local job is an ordinary job with `runner_user_id` set. It is claimed by the named person's runner over HTTPS
  polling and never dispatched to a worker. Deadlines (claim 20 s, heartbeat 60 s) are enforced inside requests.
- Phase 1 has one local action type, `implementation: "render"`, so the transport can be tested on example.com and
  a local demo page with no site-specific logic.
- The agent polls every 3 s instead of holding a long-poll: a request held open whenever a runner is online would
  keep the Cloud Run instance billed and never let it scale to zero.

Harness friction met while writing the spec (0shot spec-writer on an existing repo):

- The spec-writer role describes a fresh build (`spec/capabilities/`, `data.md`, `ui.md`, a scaffold phase). For a
  capability added to an existing spec it was adapted: one capability file (`spec/local-runner.md`), pointer
  sections in the existing files, and "Scaffold: not applicable" with a baseline check in the roadmap.
- Three tests in `tests/test_api.py` fail on `main` (`test_api_keys_and_isolation`,
  `test_refresh_items_and_change_feed`, `test_ai_unavailable_is_reported_not_silent`), so "the suite is green" is
  not a usable gate. The roadmap's gate deselects exactly those three and must otherwise exit 0.
- `tests/conftest.py` builds the schema with `Base.metadata.create_all`, so pytest never runs a migration. The gate
  runs `alembic upgrade head` and `alembic check` on a fresh database as its own step.
- Dashboard sign-in needs Zer0, so a live-server smoke test cannot click through `/app`. The spec adds
  `scraper0 create-runner-pairing` so the smoke can pair a runner without a browser session, and an API key cannot
  onboard a site or lock an action, so the smoke sets those up through the service functions.
- The frontend has no test runner. The spec does not add one (no new frameworks); the UI is gated by lint,
  type-check and build plus the human test.

## Local runner: Phase 1 built and audited, spec reconciled (2026-12-22, SMA-187)

The spec now states what the build and its audits decided; each is a numbered `Assumed` (A24 to A37) in
`spec/local-runner.md`.

- **Same-site rule.** Comparing `site_id`s was not enough: the id is lossy, and Python and Chrome parse some URLs
  differently (`https://evil.org\@example.com/` is `example.com` to Python and `evil.org` to Chrome). The rule is
  now strict syntax plus host, scheme and port against `base_url`, and the server queues the URL it rebuilt.
- **Redirects.** Playwright's route handler is not called for redirected requests in Chromium. The runner guards
  them with CDP `Fetch` interception and fails a top-level navigation that leaves the site (`off_site_redirect`).
  The cloud `Renderer` has the same gap and is a deferred follow-up in `spec/roadmap.md`.
- **Accepted limits:** a popup's first request is unguarded; DNS rebinding between the guard's lookup and
  Chrome's; the pair rate limit is per instance and keyed on a client-supplied header; `runner_busy` is also shown
  for a runner stopped less than the online window ago.
- **Open before Phase 2 (LinkedIn):** captured bodies, URLs and HTML leave the machine unfiltered (only headers
  are filtered). Decide the redaction or allow-list first. Also: revoke a removed member's runners.
- **Online window:** the agent polls every 3 s and heartbeats every 10 s whatever the window is. Short windows
  (tests, the smoke's 2 s) need `--long-poll`; a deployment should stay at 30 s or more.
- **Postgres gate without Docker:** a throwaway `initdb`/`pg_ctl` instance on `127.0.0.1:55432` (Homebrew
  PostgreSQL) works as well as the `postgres:16` container; the roadmap gives both.
- The three `tests/test_api.py` failures on `main` are still there and still deselected (date-dependent fixtures
  suspected, not investigated).

## Local runner: final reconciliation after the agent fixes (2026-12-22, SMA-187)

- **Popups (corrects the note above).** A popup's first request is now guarded, by a context-wide route held for
  the render. What remains open is only a redirect hop of a popup's first navigation, before the CDP guard is
  attached to the new tab.
- **The runner's window is the runner's.** Every tab that appears during a render is closed when it ends, a tab
  the person opened by hand included.
- **WebSocket guard has a cost.** Playwright's `route_web_socket` replaces `window.WebSocket` with a mock in job
  tabs, which a site can detect. Fine for Phase 1; it is on the Phase 2 entry gate to evaluate before LinkedIn.
- **Hang recovery kills only its own.** On a timeout the agent SIGKILLs the browser processes it started on its
  profile and clears Chrome's Singleton lock files only when nothing runs on the profile. It relies on `ps`, so
  on Windows nothing is killed.
- **"No AI on the runner" means no AI client.** `scraper0/core/__init__.py` imports the crawler eagerly, so the
  agent still loads `core.llm_extract` (a prompt builder, no client, no key), `bs4` and `curl_cffi`. Making that
  `__init__` lazy is a deferred follow-up in `spec/roadmap.md`.
- **`cancelled` is decided by the server's flag.** A runner that reports `cancelled` on a job with no cancel flag
  gets status `failed` with `error_code = "cancelled"`.
- `runner_online_window_s` minimums (A34) are guidance; `config.py` accepts any value from 1.

## Local runner: Phase 2 specified (2026-12-22, SMA-187)

Spec only; nothing of Phase 2 is built yet. Contract: `spec/local-runner.md` "Phase 2" (P2.1 to P2.13, A38 to A54);
slices, gate and human test: `spec/roadmap.md` "Phase 2".

- **Strip on the machine (the user's decision at the Phase 1 gate).** `core/redact.py` (stdlib only) removes tokens
  by secret name, value shape (`ajax:…`, `AQE…`, JWT, Bearer), name-value pairs, hidden inputs and meta tags, and the
  exact values of the profile's own session cookies. The agent applies it per job, again at the client's door, and
  to every stderr line; the server re-checks failure reports and plan outputs. Plans return only their output;
  render actions are refused on signed-in sites.
- **Local plans** reuse `core/action_plans.py` with small additions (`{site.base_url}`, input `normalize`, goto
  `encode`, session `sign_in`, extract `each`, `run_in_context`). URLs are built from `{site.base_url}` so the same
  plan runs against LinkedIn and the test fixture `tests/fake_linkedin.py`. Nobody contacts LinkedIn during the
  build; selectors may need adjusting at the human gate (an edited shipped plan becomes the next draft on restart).
- **Needs login is reported, never fixed by the runner.** `agent login <site_id>` takes the sign-in page from
  `GET /v1/runner/sites/{site_id}/sign-in` (locked local plans, else the shipped ones) and needs `agent run`
  stopped (one process per Chrome profile). No fail-fast at submit on a stale `logged_out`.
- **Pacing** is per person and site in a `runner_pacing` table, one conditional `UPDATE` (safe on SQLite and
  Postgres); LinkedIn 20 s and 80 a day are limits admins can only tighten.
- **Base URL bug** (`https://example.comhttps://example.com` became site `example.comhttps`): `parse_base_url` now
  refuses pasted-together addresses, empty ports and hosts without a real TLD; the junk row stays in the local DB.
- Also: removed members' runners are revoked; `runner_busy` only when a job is running; `scraper0.core` is lazy and
  the URL/SSRF helpers live in `core/urls.py`, so the agent no longer loads the crawler, `curl_cffi` or `bs4` at
  import; the WebSocket guard is kept (watch for LinkedIn security checks at the human gate).

## 2026-12-23 — Phase 2 human gate (root session)
- **Google sign-in blocked in the runner's Chrome.** Symptom: "Couldn't sign you in — This browser or app may not be secure" on "Continue with Google". Cause: Playwright-driven Chrome. Fix: `agent login` signs in through a plain Chrome on the same profile with Playwright's keychain switches. Lesson: any flow where a person signs in by hand must not run under automation; the build's fake LinkedIn could never show this.
- **Selectors written from knowledge failed on the real site** (no `h1`, generated classes). Fixed at the gate by inspecting the real pages and anchoring on `data-testid` / `componentkey` / structure. Lesson: for a third-party site, budget a live selector pass at the gate; the synthetic fixture proves the engine, not the selectors.
- A plan file's fixed waits are capped at 2 s by a test; a 2.5 s settle had to come down to 2 s.

## Local runner: Phase 3 specified, roadmap re-planned (2026-12-23, SMA-187)

Spec only; nothing of Phase 3 is built yet. Contract: `spec/local-runner.md` "Phase 3" (P3.1 to P3.14, A56 to A74);
slices, gate and human test: `spec/roadmap.md` "Phase 3"; sales0's contract: `spec/sales0-integration.md`.

- **The user's decisions at the Phase 2 gate:** LinkedIn only (X moved to "Deferred (not planned)"); sales0 first,
  keeping its laptop worker and gaining scraper0 as a second backend (Phase 4, in the sales0 repo); posting later
  and only as a LinkedIn company page the person administers (Phase 5); learn/repair/queue moves to Phase 6.
- **New reads:** `search_posts` (one pass: keyword, date filter, sort; scroll, "see more", "Copy link to post"),
  `recent_activity`, `company_page_text`. Outputs are sales0's `ScrapedPost`/`raw_card`/`KeywordScrapeResult`, field
  for field; pass planning, triage and merging stay in sales0.
- **Collector, not steps:** post cards are read by `core/collectors/feed_posts.py`, ported from sales0's live-proven
  scraper; every selector is in the plan JSON and the module holds no LinkedIn literal (a test scans it). The
  engine gives it pace, safety checks, deadline and usage counters.
- **Page load = one navigation** (sales0's unit). LinkedIn: 20 s between calls, 2000 page loads and 2000 calls a
  day per person, reserved at submit and settled from the runner's `usage`. Scrolls, "see more" and menus are
  capped per call and reported, not counted.
- **Safety stops** (sales0's `detection.py` as a plan `safety` block): `site_rate_limited`, `site_captcha`,
  `site_checkpoint`, `runner_needs_login`, `runner_session_missing`, 503 with the posts read so far; the server
  pauses that person's site for 15 min (rate limit, captcha) or 5 min (checkpoint, sign-out). sales0's
  `architecture.md` says 60/15 but its `config.py` defaults are 15/5; the spec follows the code.
- **Long calls:** `timeout_s: 0` submits; `GET /v1/jobs/{id}` now enforces deadlines when polled. One call in
  flight per person (a runner runs one job at a time).
- **Short links:** LinkedIn's "Copy link to post" now copies `lnkd.in/p/…`; the runner never follows it (no
  off-site request from the person's machine) and returns it in `raw_card.copied_url` for sales0 to resolve.
- **Old agents** are refused level-2 plans at claim (`runner_outdated`), so no checkout can run a LinkedIn plan
  while ignoring its pace and safety rules. Migration `0011_page_budget`.

## Local runner: Phase 5 (content0) re-scoped to scheduled posts (2026-12-23, SMA-187)

Spec only, outline level; Phase 3 untouched. `spec/roadmap.md` "Phase 5", `spec/local-runner.md` "Later phases".
- **The user's decision:** for content0, in this order: `list_scheduled_posts` (text, scheduled time, author if
  shown, media, post id / edit link), `schedule_post` (scheduled for a future time; publishing now is secondary),
  `delete_scheduled_post` (by id; needed to clean up test posts). Replaces the `create_company_post`/page-admin
  outline. Rescheduling/editing not planned until content0 asks; personal posting stays Deferred.
- **Page is configurable per call** (`page`: slug or numeric id), checked against the pages the person administers
  (`not_page_admin` otherwise; `list_admin_pages` lists them). smallTech's page is the first user.
- **Blocked:** the user's LinkedIn account is not yet an admin of smallTech's page, so the live gate waits on that
  access (recorded as the Phase 5 gate precondition); the fixture-based build and tests do not.

## Local runner: Phase 5 specified (2026-12-23, SMA-187)

Spec only; nothing of Phase 5 is built yet. Contract: `spec/local-runner.md` "Phase 5" (P5.1 to P5.16, A75 to
A93); slices W, F, A, S, L, U, E and the gate: `spec/roadmap.md` "Phase 5".
- **Four plans:** `list_admin_pages`, `list_scheduled_posts` (lookups), `schedule_post`, `delete_scheduled_post`
  (the first local writes). Every per-page plan opens `/company/{page}/admin/` first; no admin view or no
  create-post control → `not_page_admin` (422, nothing done). `publish_now` is deferred.
- **Level 3, not 2:** a Phase 3 agent would silently ignore the new extract options, so the agent now claims
  `plan_level: 3` (protocol stays 1).
- **Commit handshake:** progress `submit_started` → the server stores it and answers `commit: true`; only then the
  click. Runner `committed: false` → `failed`; after the click, or silence after the handshake → `outcome_unknown`.
  A local write past its `timeout_s` answers 202 `running` (cloud writes keep 409). Verify happens inside the run.
- **Dry run:** `POST …/versions/{n}/dry-run` (admin's own runner, or an API key with `run_as`), stored as the
  version's `preview.dry_run`; locking does not require it.
- **Limits:** writes share LinkedIn's read limits and add 10 writes a day per person. Scheduler window assumed
  60 min to 90 days ahead on quarter hours (not checked live).
- **No migration:** evidence (viewport JPEG ≤ 400 KB, redacted DOM excerpt ≤ 64 KB, page text) is a `job_events`
  row of type `evidence`, purged at 14 days; `GET /v1/jobs/{id}/evidence[/screenshot]`.
- **Blocked live:** the account is not yet an admin of smallTech's page; every selector is fixture-proven only
  (riskiest: the admin redirect, the scheduled-posts view and its row ids, the scheduler fields).

## Local runner: Phase 5 spec reconciled with the build's reviewed decisions (2026-12-23, SMA-187)

Spec only; no code touched. `spec/local-runner.md` P5.1–P5.7, P5.11–P5.14, P5.16, A80, A82, A83, A88, A92 and new A94 to
A96; `spec/roadmap.md` "Phase 5" test lists.
- **Plans (slice L):** `edit_url` reads the href without `url: true` (it dropped the query, so every row's link was
  the same; a relative href now stays relative, A94). `post_id` is one `from: "html"` regex over the row (one
  field has one `attr`). `runner_utc_offset` comes from a `zone` datetime step on `{today}`. Each write's verify
  first waits (required, 15 s) for its dialog to close, so `server_500` / `hang` end `verify_failed`;
  `schedule_post`'s verify has no `expand` (no `click` `all` inside verify; `prefix` covers truncation). A delete's
  dry-run `shown` is the confirm dialog's words. Files may add alternatives beyond the spec (a superset).
  Second fix pass (P5.11, P5.14, A92): `post_id` takes the post URN (`share`/`ugcPost`/`activity`) wherever it is
  in the row, else a delete-valid id that is not an organization/member URN or `com.linkedin.*` key (the fixture's
  rows now open with the page's organization URN); `schedule_post` checks identity in the author element
  (`identity_shown`, `identity`, then `identity_dialog` only when none shows) and scopes date/time to the dialog;
  `delete_scheduled_post` refuses two rows with the id (`one_row`) before any click and ties every menu alternative
  to that row; fixture knob `restored_draft`.
  Third fix pass (P5.1, P5.11, P5.14, A92; replaces the second pass's id fallback and three identity steps):
  `post_id` is ONLY a post URN, no fallback (its id order, its identity `in` scope and delete's link forms are
  superseded by the fourth pass below). Row selectors take top-level rows only (`each` and the loaded/reloaded waits). Every
  list read adds `unidentified` + an `absent` pick: an id-less row fails the list ("the scheduled post shows no
  id"), stops a delete before any click (never `already_absent`; `no_id` has no `when`; also `no_id_after` before
  `gone`), and makes `schedule_post`'s verify `verify_failed` when the new post's own row has no id (`mine_no_id`).
  `schedule_post` identity is ONE expect (`identity_mismatch`, 15 s, no `when`), never in, inside or around the
  editor. `delete_scheduled_post`: `one_row` refuses a second row carrying the id before any click; `menu` has four
  alternatives (own-attribute row / `one_row` row, each control-menu then 'more'). Fixture knob `row_key`.
  Fourth fix pass (P5.1, P5.11, P5.14, P5.16, A92; supersedes the third pass's id order, identity scope and link
  forms): a scheduled post is unpublished, so a `/feed/update/` link in its row is always another post's and never
  an id. `post_id` = the row's own-tag `data-urn`/`componentkey` post URN, else the first nested one only if the
  row shows no other post URN (after `data-urn="`, `componentkey="` or `/feed/update/`, URL-encoded included, a
  longer id starting with it counted as different), else none; attributes read token by token, so text or another
  attribute's value is never taken; `no_id` is the exact complement `^(?=(<))(?!…)`. Identity: no `in`; three
  `visible` CSS alternatives with exact, case-sensitive `:text-is("{name}")`: the author element itself, inside it,
  or (only with no author element) any dialog element but editor parts and controls (button, menu, menuitem(radio),
  listbox, option, combobox, select; being, inside or holding one); a name with `"` fails safe. `one_row`/`menu`:
  no href forms; a row only linking to the id never matches. Fixture knob `urn_on_row` (li carries the URN); a
  post linking a LinkedIn post shows it in its link card. Live gate adds: how rows carry their URN, which identity
  alternative matches, and whether the list lazy-loads (delete does not scroll). Decision kept: delete's input pattern stays `^[A-Za-z0-9:_\-.]{1,200}$` (contract unchanged); a
  non-URN id never matches a row and the id checks stop the delete before any click.
- **Engine (slice W):** `commit_words` is the lock dialog's commit line and `would_commit`. A typed datetime var
  needs a step reading exactly one `{input.x}`; every literal of a typed format counts toward the 20-character
  cap. `regex` applies to what `css`/`page`/`json` read at level 3 only; below it the old meaning holds. A plan stop
  code inside verify is `verify_failed`; a skipped commit skips verify. The image cap is enforced while downloading.
- **Server (slice S):** dry-run previews are per tenant (`preview.dry_run_by_tenant`, A95). A write's replay is
  answered before the scheduler window check (A96). A cancel landing during the handshake wins; handshake and
  finalize lock job then record.
- **Exception:** one stale assertion in `tests/test_action_plans_local.py` (Phase 3's site-id-with-port hint) was
  updated during Phase 5.

## 2026-12-23 — Phase 3 live gate (root session)
- `search_posts` ("looking for AI trainer", past-month, max_posts 5, 2 permalinks), `recent_activity` (a profile and a company) and `company_page_text` (microsoft) all worked first time on a real signed-in account: real posts with author, headline, time and text; 1 page load per call; no `li_at`/`JSESSIONID`/`ajax:`/csrf/`bcookie` in any stored job. The sales0-ported collector (structure anchors, not classes) held up where Phase 2's from-knowledge selectors had not.
- Every "Copy link to post" capture was an `lnkd.in/p/…` short link. Resolving it adds `rcm=<sharer member id>` in the query: sales0 must keep the path only.
- `recent_activity` on a company page includes reposts by others (e.g. an executive's post); sales0's own-posts filter handles that, as documented.

## 2026-12-23 — merge of main into the runner branch (root session)
- main had moved on (#33 MCP server, #35 learned-recipes-only event sites, #36 calendar-relative test dates, #37 iVolunteer logo) and added its own migrations 0005–0008 while this branch had 0005–0007. Revision ids collided, so this branch's migrations were renumbered **0009_local_runners → 0010_local_plans → 0011_page_budget**, chained after main's 0008 (production is at 0008). Spec references were renamed; older text that says "revises 0004/0005/0006" means the previous migration in this chain.
- Conflicts: `api/app.py` (both the MCP router + `/health` and the runner routes + claim-poll logging kept) and `tests/test_api.py` (main's calendar-relative dates taken).
