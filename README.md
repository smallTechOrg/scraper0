# scraper0

Turn the websites you rely on into structured data. scraper0 is a multi-tenant scraping service built around
**onboarded sites and locked actions**: an admin onboards a site, scraper0 learns an action on it once (with AI only
where it must), the admin checks the preview and locks it, and every read after that
runs the locked version's **plan**, a recipe stored as data, without AI. hashtaglocal is the first tenant.

## What it does

| | |
|---|---|
| **Any entity type** | `event` is built in. Define others (jobs, NGOs, products…) as data: fields + types + required. |
| **Learn once** | Learning a site reads it with the cheapest route first: structured data (JSON-LD, microdata, ICS, RSS) → heuristics → AI. Each page layout costs at most one AI call, and the result is turned into CSS rules. |
| **JavaScript and search-API sites** | Pages that are empty until scripts run are rendered in headless Chromium, and every call the page makes (GET or POST, any host) is captured. The one holding the entity is mapped, replayed without the browser, and its paging, tokens and date filters are confirmed by replay. |
| **Plans** | What was learned is stored as a plan ([spec/recipes.md](spec/recipes.md)): request, paging, detail pages, lookups, retries, expectations, fallbacks. A locked plan runs with no browser and no AI. AI can run only in steps that declare it, and is counted per step. |
| **Sites and actions** | Onboard a site (shared by every tenant), learn or attach an action, lock a version: that is the contract callers use (`POST /v2/sites/{site}/actions/{action}/read`). Three failed refreshes mark an action broken; repair learns a new draft to lock. |
| **Shipped event recipes** | teameverest.ngo, mybharat.gov.in and ivolunteer.in (events) ship as learned recipes in `site_plans/`, locked at startup. No code connector stands behind them. |
| **Action plans** | Lookups and writes as data, run in a browser: login with session reuse, AI-read captcha, forms, one commit step, verify. SmartOne BLR (BBMP complaints: `track_issue`, `report_issue`) ships as plans, seeded as drafts for an admin to lock. |
| **Local runner** | For sites that cannot be reached or acted on from the cloud: a person pairs their machine (`scraper0 agent`), and a locked local action called with `run_as` renders in a dedicated Chrome profile there. No AI runs on the machine, and its cookies never leave it ([spec/local-runner.md](spec/local-runner.md)). |
| **Jobs** | History of every learn, refresh and write, with live progress over SSE and cancel; Cloud Tasks on Cloud Run. |
| **Schedules** | `/v1/sources` refresh a locked site action on an interval; admins can also "Refresh now". |
| **Stored results + change feed** | One item store per site + action, shared by every tenant; `GET /v1/items/changes?cursor=` returns only what is new or changed. |
| **Multi-tenant** | Invite-only tenants, API keys, roles, per-tenant AI budget; sign-in is Google via Zer0, like every Zer0 agent; every AI call goes through router0 (smallTech's LLM gateway), with a router0 key shared by the platform admin or the tenant's own. |
| **Dashboard** | Next.js app in `frontend/`: landing page with request-access form, tenant dashboard, platform admin. |

## Quickstart (local)

```bash
cp .env.example .env              # Zer0 sign-in settings (see below)
uv sync
uv run playwright install chromium   # for JavaScript sites and action plans (SmartOne BLR)
uv run scraper0 serve             # http://127.0.0.1:5001 · OpenAPI docs: /api/docs
cd frontend && npm install && npm run dev    # http://localhost:3000 — Sign in with Google (via Zer0)
```

**Sign-in.** People sign in with Google through Zer0 (`https://zer0.smalltech.in`), exactly like the other Zer0
agents; there are no passwords. Their scraper0 role in Zer0 decides what they get: `admin` = platform admin,
`editor` = their tenants (memberships are kept in scraper0; tenant admins add people by email), `viewer` = read-only.
Set `SCRAPER0_ZER0_ISSUER`, `_CLIENT_ID`, `_CLIENT_SECRET` and `_TENANT`; the redirect URI
`$SCRAPER0_FRONTEND_URL/auth/zer0/callback` must be registered for the client in Zer0 (`ZER0_OIDC_CLIENTS`; http is
allowed only for localhost). Without them the API still runs locally (API keys work), but nobody can sign in to the
dashboard. Production: https://scraper0.smalltech.in. Details: [spec/api.md](spec/api.md) "Sign-in".

AI is configured in the dashboard, not in env: **Admin → Shared AI providers** holds a router0 key and router0 model
names (every LLM call goes to router0, `https://api.router0.smalltech.in/v1`; no other provider is supported; keys are
encrypted at rest). A tenant can also add its own router0 key under **AI**.

The local database is SQLite under `./data`. Jobs run in a local worker pool, and a scheduler thread ticks schedules every minute.

```bash
uv run pytest                     # offline suite (no network, no AI)
uv run pytest -m network          # live portal checks
uv run ruff check src tests
uv run scraper0 --help            # migrate | tick | create-tenant | create-api-key | create-runner-pairing | gen-secret-key | reencrypt-secrets | agent
```

## Using the API

```bash
KEY=s0_...   # dashboard → API keys
# onboard the site and lock an action in the dashboard (Sites), then read it with the contract's curl:
curl -X POST $API/v2/sites/karmana-in/actions/fetch_events/read -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"options":{"include_online":false},"freshness_hours":48,"timeout_s":60}'
# only new/changed events since last time
curl "$API/v1/items/changes?entity=event&cursor=$CURSOR" -H "X-API-Key: $KEY"
```

Full contract: [spec/api-v2.md](spec/api-v2.md) (sites and actions) and [spec/api.md](spec/api.md) (auth, jobs history,
schedules, items). Plans: [spec/recipes.md](spec/recipes.md). Design: [spec/architecture.md](spec/architecture.md) and
[spec/sites-and-actions.md](spec/sites-and-actions.md). Deploying to Cloud Run: [docs/deploy.md](docs/deploy.md).

## Local runner (browser jobs on your own machine)

The agent runs from a checkout of this repository on the person's machine (macOS or Linux, with Google Chrome; without
Chrome it falls back to Playwright's Chromium, installed once with `uv run playwright install chromium`). It needs no
`.env` and no database. Run these from the repository root:

```bash
uv sync
uv run playwright install chromium   # only when Google Chrome is not installed (the fallback browser)
uv run scraper0 agent pair K7M2Q-9XPTD --server https://scraper0.smalltech.in   # the code: dashboard → Local runners → Add local runner
uv run scraper0 agent run          # opens Chrome on a dedicated profile and takes jobs until Ctrl-C
uv run scraper0 agent status       # who this machine is paired as, and what the server says (exit 0 ok, 1 not paired, 2 rejected)
uv run scraper0 agent unpair       # revoke the runner and remove its token; the Chrome profile is kept
uv run scraper0 agent login linkedin-com   # sign the runner's Chrome profile in to a site, by hand (stop `agent run` first)
```

**Updating.** Phase 2 (local plans, sign-in state, stripping tokens on the machine) is in the agent as well as the
server. A runner started from an older checkout fails plan jobs as `unsupported_job` and does not strip tokens, so
update the checkout and restart it: `git pull && uv sync`, then `uv run scraper0 agent run` again. The pairing and the
Chrome profile are kept. Phase 3's LinkedIn reads use a newer plan language (pacing, safety stops, a page budget): an
agent from an older checkout is never handed them, and the call fails at once as `runner_outdated` until the checkout
is updated and the agent restarted. Phase 5's company-page plans use the next level (typing, the commit handshake, dry
runs, failure evidence) and are refused to an older agent the same way.

**Signing in (`agent login`).** A local plan for a signed-in site (LinkedIn's `read_profile`, `read_company`,
`search_people`, `search_posts`, `recent_activity`, `company_page_text` and the company-page plans below) reads as the person signed in to the runner's own Chrome profile; the runner never types a password.
`uv run scraper0 agent login <site_id>` opens that profile's window on the site: if it is already signed in it says
so, otherwise it opens the site's sign-in page and waits (`--timeout`, default 600 s) while you sign in by hand. It then
tells scraper0 only the site id and "signed in". Exit codes: 0 signed in; 1 not paired, unknown site or a sign-in
address that is not on the site; 2 token rejected or server unreachable; 3 browser unavailable (also while
`agent run` has the profile open); 4 not signed in in time. When a read finds the profile signed out, the job fails
`runner_needs_login` and `agent run` prints the same hint: sign in in the runner's window, or stop it and run
`agent login`. A profile with no LinkedIn session at all fails `runner_session_missing` before anything is opened.

**What a LinkedIn read does in your window.** The LinkedIn reads run in the runner's own Chrome window, one at a time,
as the person signed in there, with zero AI:
- `search_posts` opens one keyword search of posts (`keywords`, `date_posted`, `sort`, `max_posts` up to 80), scrolls
  until no new posts appear (at most `max_scrolls`, 20), clicks each post's "see more" (at most `max_expands`, 40) and,
  for up to `max_permalinks` (15) posts without a link, opens the post's menu and clicks "Copy link to post". During
  this permalink capture the runner intercepts the page's copy calls (`navigator.clipboard.writeText`/`write` and
  `document.execCommand('copy')`) and records the link inside the page instead, so LinkedIn's "Copy link" does not
  reach your computer's clipboard, and the clipboard is never read. This is an in-page hook: a page script could in
  principle bypass it. A short `lnkd.in` link is returned as it is, never followed.
- `recent_activity` opens a person's (`profile`) or a company's (`company`) recent posts and reads them the same way,
  without opening any menu.
- `company_page_text` opens a company page, scrolls once and returns its visible text.

Every page action is paced like a person (a random 3 to 9 s wait before each, shorter before "see more" and the menu),
and the runner counts page loads (navigations): 2000 per person per day on LinkedIn (admins can only lower it), with
at least 20 s between calls. When LinkedIn shows a rate limit, a captcha, a security check or a sign-in page, the read
stops at once with nothing more done on the page, returns the posts read so far, and `agent run` prints why; scraper0
then pauses that person's LinkedIn reads (15 min after a rate limit or captcha, 5 min after a security check or a
sign-out; `agent login` ends a sign-out pause early). Resolve a captcha or security check by hand in the runner's
window. A long read (a search can take several minutes) shows its progress in the job's events. Cancelling a read
(or a read the server gives up on) reaches the runner with its next heartbeat, within about 10 s, and the window stops
acting at its next check (each wait is checked at least every quarter second), returning the posts read so far.

**What a LinkedIn page write does in your window.** *Not in use: dropped from scope on 2026-12-24. content0 posts
through a posting service instead, these four actions stay unlocked, and they have never run on the real LinkedIn.*
Four plans act on a LinkedIn **company page** (any page given per
call by its slug, its numeric id or its URL) as the page, from the runner of a person who administers it, with zero
AI: `list_admin_pages` (the pages you administer) and `list_scheduled_posts` (its scheduled posts, with times in your
machine's time zone) only read; `schedule_post` and `delete_scheduled_post` are writes. Every one first opens the
page's admin view and stops with `not_page_admin` (nothing done) unless you administer it with posting rights.
`schedule_post` opens the page's composer, checks it is posting as the page (else `identity_mismatch`), types the
text from the call (never text read from the page) the way a person does, with any `@mention` or `#hashtag`
suggestion dismissed rather than picked, attaches at most one image (downloaded by the runner itself, through the same
address guard as the pages, with no cookie or credential sent; only a JPEG, PNG, GIF or WebP whose content matches its
type, up to 5 MB by default; kept in `~/.scraper0/agent/tmp/` and deleted when the run ends), sets the scheduled date
and time (at least 60 minutes and at most 90 days ahead, on a quarter hour; the runner allows 45 minutes, so a job
claimed a little late still runs), and then asks scraper0 before it clicks **Schedule**: the runner clicks only after
the server confirms (`commit: true`); if the job was cancelled, or no confirmation comes within 10 s (3 tries), it
stops with nothing clicked (`cancelled` / `commit_unconfirmed`). After the click it re-reads the scheduled list to
find the post (a cancel no longer stops it); a failure after the click is reported as "may have happened"
(`outcome_unknown` on the server, never retried by itself). `delete_scheduled_post` deletes one post by id, and
deleting one that is already gone clicks nothing. A **dry run** (Dry run in the dashboard, or the API) goes up to the
Schedule or Delete click and stops there without asking or clicking, shows what it would do, and discards the draft.
Writes share the reads' pacing, page budget and pauses, plus at most 10 writes per person a day on LinkedIn.

**What leaves your machine.** Only what a job returns, after the runner strips login tokens and session data from it:
for a plan, the plan's output, whether the sign-in check passed, the final URL, the network calls the plan declares and
how many pages, scrolls, "see more" clicks and menus the run used; never HTML (except each post card's own HTML, at
most 20,000 characters and stripped of tokens like the rest), screenshots, cookies, request headers or request bodies.
A read stopped early sends the output it had gathered, stripped the same way. The one exception is the evidence of a
page **write** (never of a read): when a write fails after its first page load, and at a dry run's stop, the runner
sends a screenshot of the window's visible area (JPEG, at most 400 KB; overlays such as the messaging panel hidden
first), the page's title and address, the visible text (2,000 characters) and the HTML (64 KB, with scripts, styles
and `data:` URLs removed) of the composer dialog or the page's main area, all stripped of tokens on your machine as
below (a screenshot itself cannot be stripped: tokens are never drawn on a page). scraper0 keeps it 14 days and shows
it on the job's page. Before anything is sent (a result, a
failure message and its evidence, a progress message) and before any log line is printed, the runner replaces with
`[redacted]` the values of cookies, `Authorization` and CSRF headers, token-like URL parameters and form fields,
hidden inputs and meta tags with secret names, bearer tokens, JWTs and LinkedIn's session values, and the exact
values of the profile's session cookies for the job's site (read on the machine, never sent or stored). The pairing
token goes only in the `Authorization` header of the runner's own calls to scraper0.

`pair` writes the runner token to `~/.scraper0/agent/config.json` (mode `0600`); the Chrome profile is
`~/.scraper0/agent/chrome-profile/`. `--home DIR` or `SCRAPER0_AGENT_HOME` moves both, and `SCRAPER0_AGENT_SERVER` sets
the default `--server` (for a local server: `--server http://localhost:3000`). `run` also takes `--headless`,
`--browser auto|chrome|chromium`, `--once`, `--long-poll` and `--pace-scale X` (0.01 to 1: shortens a plan's pace waits
for tests and demos, and only for `--allow-host` sites on `localhost` or a loopback or private IP address; a public
host such as LinkedIn is always paced in full, even when it is given as an `--allow-host`, and the flag says so when
it starts); `login` takes `--timeout`, `--browser`, `--allow-host`. A `--home` directory the agent creates is private
(`0700`); one that already exists is used only if it already is, and its mode is never changed.

A page that hangs the browser past the job's deadline fails that job (`job_timeout`); the agent then force-quits the
runner's own Chrome (only the one it started on its dedicated profile, never another Chrome on the machine) and starts
a fresh one on the same profile for the next job. Tabs opened in the runner's window during a job are closed when the
job ends, and a page that ends on another host than the one asked for is refused (`off_site_redirect`).

The runner only opens public addresses. To try it against a page on your own machine:

```bash
uv run scraper0 agent demo-page                           # a test page on http://127.0.0.1:8765
uv run scraper0 agent run --allow-host 127.0.0.1:8765     # lets exactly that address through, with a warning
```

Without the dashboard (an operator, on the server): `uv run scraper0 create-runner-pairing <tenant_slug> <email>` prints
a pairing code. Details: [spec/local-runner.md](spec/local-runner.md).

## Backing up what was learned

Locked recipes live in the database. Keep a copy as files (for example in a git repository):

```bash
uv run scraper0 export-recipes ./recipes            # <site_id>/<action>.json per locked action + index.json
uv run scraper0 import-recipes ./recipes --lock     # after losing the database: recreate sites, actions, versions
```

Set `SCRAPER0_RECIPE_EXPORT_DIR` to have every lock write its file there. Details: [spec/recipes.md](spec/recipes.md).

## Layout

```
src/scraper0/
  api/          FastAPI routes (public, tenant, jobs, admin, v2 sites and actions) + auth
  jobs/         runner (claim/run/progress/cancel), execute (per kind), scheduler, cloud_tasks
  services/     sites, site_runs (learn/refresh/write), site_calls (reads, writes), items (change feed), ai, auth
  agent/        the local runner (`scraper0 agent`): pairing store, protocol client, Chrome profile, loop, plan jobs
  core/         plans (schema + runner), plan_learn, crawler (learning only), recipes (layout rules),
                json_extract (JSON mapping), fetch (SSRF/robots), render (headless Chromium), llm, signed_urls
  events/       event engine, extractors, classify, dedupe
  connectors/   the connector contract (base.py); no site connector remains
  db/           SQLAlchemy models + session (capped pool)
migrations/     Alembic (one baseline)
frontend/       Next.js dashboard + landing page
deploy/         Cloud Run deploy script
```
