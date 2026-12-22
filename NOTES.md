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
