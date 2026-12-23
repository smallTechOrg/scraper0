"""v2 sites and actions: identity, schemas, seeding of code actions, serialisation, versions and the contract.

Sites, actions, versions and site items are shared across tenants (what is learned about a public site serves
everyone). Tenant-specific state is only the AI verdict cache and write records.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

import structlog
from sqlalchemy import select

from scraper0.core.urls import (  # noqa: F401 - DEFAULT_PORTS, same_site_url: importable from here
    DEFAULT_PORTS, MAX_URL_CHARS, bare_host, encodable, same_site_url, strict_url)
from scraper0.db.models import ActionVersion, Site, SiteAction, Tenant, now
from scraper0.db.session import session_scope

log = structlog.get_logger(__name__)

ACTION_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
BROKEN_AFTER = 3            # consecutive failed refreshes → action is broken
PREVIEW_ITEMS = 20


class SiteError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


# ------------------------------------------------------------------ identity

# The URL helpers live in core/urls.py (standard library only: the local runner agent imports them too). Their old
# names stay importable from here: DEFAULT_PORTS, MAX_URL_CHARS, strict_url, same_site_url, _encodable, _bare_host.
_encodable = encodable
_bare_host = bare_host

_IPV4 = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){3}")
_LABEL = re.compile(r"[a-z0-9_-]{1,63}")
_TLD = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}")
_SECOND_SCHEME = re.compile(r"https?:", re.I)
_LEADING_SCHEME = re.compile(r"https?://", re.I)
_GLUED_SCHEME = re.compile(r"[a-z0-9-]+(https?)")     # a last label with a scheme word glued on: comhttps, orghttp


def _plausible_host(host: str) -> bool:
    """An IPv4 address in dotted-decimal form, localhost, or a name of at least two labels (no empty one) whose last
    label is 2–63 letters or an IDNA `xn--` label."""
    if host == "localhost":
        return True
    if _IPV4.fullmatch(host):
        return all(int(part) <= 255 for part in host.split("."))
    labels = host.split(".")
    return (len(labels) >= 2 and all(_LABEL.fullmatch(lb) for lb in labels)
            and _TLD.fullmatch(labels[-1]) is not None)


def _second_address(url: str) -> str | None:
    """The part of a base URL from a second, pasted-on address: a `//` in what follows scheme://host[:port], or the
    text http: / https: anywhere after the leading scheme. None when there is none."""
    after = url.split("://", 1)[1] if "://" in url else url
    m = _SECOND_SCHEME.search(after)
    if m is not None:
        return after[m.start():]
    cut = min((i for i in (after.find("/"), after.find("?"), after.find("#")) if i >= 0), default=len(after))
    rest = after[cut:]
    i = rest.find("//")
    return rest[i:] if i >= 0 else None


def parse_base_url(url, page: bool = False) -> tuple[str, str, str]:
    """→ (site_id, base_url, name). site_id = the host without one leading www. (by the same-site rule), dots
    replaced by dashes, plus "-<port>" when a port is written. The shared onboarding path (POST /v2/sites, the seeds,
    recipe import, the runners page's test-action form): SiteError(422, invalid_input) naming the problem for
    1. not a string, blank, over MAX_URL_CHARS characters or not valid text;
    2. anything strict_url refuses (backslash, whitespace or control characters, userinfo, another scheme, no host,
       an IPv6 literal, an empty or invalid port);
    3. (base URLs only, not `page`) two addresses pasted together: a `//` after scheme://host[:port], or a second
       http: / https:;
    4. a host that is not a real host name (IPv4, localhost, or a dotted name with a letter TLD), or whose last
       label is a TLD with a scheme word glued on (`example.comhttps`, what is left of a doubled paste once the
       dashboard has tidied it into `https://example.comhttps/`): reported as two addresses pasted together.
    `page=True` (seed URLs, which are pages) applies rules 1, 2 and 4 only. Rule 2's message comes first, except for
    a genuine doubled paste: a URL that starts with http(s):// and carries a second address (`https:example.com`
    is a syntax error, not two addresses)."""
    if not isinstance(url, str) or not url.strip():
        raise SiteError(422, "invalid_input", "base_url is required")
    if len(url) > MAX_URL_CHARS or not encodable(url):
        raise SiteError(422, "invalid_input", f"base_url must be an http(s) URL of at most {MAX_URL_CHARS} "
                                              "characters of valid text")
    url = url.strip()
    try:
        scheme, host, port, _, _ = strict_url(url)
    except ValueError as e:
        second = None if page or not _LEADING_SCHEME.match(url) else _second_address(url)
        if second is not None and _SECOND_SCHEME.search(second):   # the clearer reason for a doubled paste
            raise SiteError(422, "invalid_input", "base_url must be one address; it looks like two were pasted "
                                                  f"together ({second})") from None
        raise SiteError(422, "invalid_input", f"base_url must be one http(s) address: {e}") from None
    if not page:
        second = _second_address(url)
        if second is not None:
            raise SiteError(422, "invalid_input", "base_url must be one address; it looks like two were pasted "
                                                  f"together ({second})")
    glued = _GLUED_SCHEME.fullmatch(host.rsplit(".", 1)[-1]) if "." in host else None
    if glued is not None:
        raise SiteError(422, "invalid_input", "base_url must be one address; it looks like two were pasted "
                                              f"together (the host {host} ends in {glued.group(1)})")
    if not _plausible_host(host):
        raise SiteError(422, "invalid_input", "base_url must have a real host name (like example.com)")
    netloc = host + (f":{port}" if port else "")
    name = bare_host(host)
    site_id = (name + (f"-{port}" if port else "")).replace(".", "-")
    return site_id, f"{scheme}://{netloc}", name


def site_id_of(url: str) -> str:
    """The site id of a page URL (a seed URL): a page may carry `//` or another address in its query."""
    return parse_base_url(url, page=True)[0]


def item_id(site_id: str, action: str, item_key: str) -> str:
    return "itm_" + hashlib.sha256(f"{site_id}|{action}|{item_key}".encode()).hexdigest()[:24]


# ------------------------------------------------------------------ schemas

_STR = {"type": "string"}
_NSTR = {"type": ["string", "null"]}
_NNUM = {"type": ["number", "null"]}
_TIME = {"type": ["string", "null"], "format": "date-time", "description": "ISO-8601 UTC"}

EVENT_DATA_SCHEMA = {
    "type": "object",
    "properties": {"name": _STR, "start_time": _TIME, "end_time": _TIME, "address": _NSTR, "link": _STR,
                   "organisation": _NSTR, "image": _NSTR,
                   "category": {"type": ["string", "null"], "description": "one of the caller's categories; null when none were sent"},
                   "description": _NSTR, "latitude": _NNUM, "longitude": _NNUM, "is_online": {"type": "boolean"},
                   "price": _NSTR, "source_url": _NSTR},
    "required": ["name", "start_time", "link"],
}

LIST_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "options": {"type": "object", "properties": {
            "event_filter": {"type": "string", "description": "AI relevance filter"},
            "category_filter": {"type": "string", "description": "extra context for the filter"},
            "categories": {"type": "array", "items": _STR, "description": "the caller's category list"},
            "include_online": {"type": "boolean", "default": False},
            "from": {"type": "string", "format": "date", "description": "default: today (Asia/Kolkata)"}}},
        "freshness_hours": {"type": "number", "default": 48},
        "timeout_s": {"type": "number", "default": 60, "maximum": 300},
    },
}


def list_output_schema(entity_schema: dict) -> dict:
    return {"type": "object", "properties": {
        "site_id": _STR, "action": _STR, "version": {"type": "integer"},
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string", "pattern": "^itm_[0-9a-f]{24}$"}, "updated_at": {"type": "string"},
            "data": entity_schema}}},
        "complete": {"type": "boolean"}, "scraped_at": _NSTR, "refresh_job_id": _NSTR,
        "health": {"enum": ["ok", "broken"]}, "ai_error": {"type": "string"}}}


# the code actions seeded at startup as locked version 1
CODE_ACTIONS = [
    ("https://www.teameverest.ngo", "fetch_events", "read", "list", "event", "TEAMEVEREST", "FETCH_EVENTS"),
    ("https://mybharat.gov.in", "fetch_events", "read", "list", "event", "MYBHARATGOVIN", "FETCH_EVENTS"),
    ("https://www.ivolunteer.in", "fetch_events", "read", "list", "event", "IVOLUNTEERIN", "FETCH_EVENTS"),
]


# action plans shipped as data (site_plans/<site_id>/<file>.json), seeded as DRAFT versions: an admin checks a
# draft and locks it before anyone can call it. (base_url, action, entity, file, run_on): a `local` plan runs on a
# person's local runner, in the Chrome profile where they signed in (spec/local-runner.md P2.7).
PLAN_ACTIONS = [
    ("https://www.smartoneblr.com", "track_issue", "issue_status", "track_issue", "cloud"),
    ("https://www.smartoneblr.com", "report_issue", "issue", "report_issue", "cloud"),
    ("https://www.linkedin.com", "read_profile", "profile", "read_profile", "local"),
    ("https://www.linkedin.com", "read_company", "company", "read_company", "local"),
    ("https://www.linkedin.com", "search_people", "person", "search_people", "local"),
    # Phase 3 (spec/local-runner.md P3.1): the reads sales0 needs
    ("https://www.linkedin.com", "search_posts", "post", "search_posts", "local"),
    ("https://www.linkedin.com", "recent_activity", "post", "recent_activity", "local"),
    ("https://www.linkedin.com", "company_page_text", "company_page", "company_page_text", "local"),
    # Phase 5 (spec/local-runner.md P5.1): a company page's scheduled posts, for content0 (two lookups, two writes)
    ("https://www.linkedin.com", "list_admin_pages", "admin_page", "list_admin_pages", "local"),
    ("https://www.linkedin.com", "list_scheduled_posts", "scheduled_post", "list_scheduled_posts", "local"),
    ("https://www.linkedin.com", "schedule_post", "scheduled_post", "schedule_post", "local"),
    ("https://www.linkedin.com", "delete_scheduled_post", "scheduled_post", "delete_scheduled_post", "local"),
]
RUN_ON = ("cloud", "local")
LONG_CALL_S = 60          # a local plan whose run_timeout_s is over this is called asynchronously (P3.7)


def local_plan_problem(plan: dict) -> str | None:
    """Why a plan cannot run on a local runner, or None: `local_write_problem` for a write plan (P5.4),
    `local_problem` for a lookup."""
    from scraper0.core import action_plans
    if isinstance(plan, dict) and plan.get("mode") == "write":
        return action_plans.local_write_problem(plan)
    return action_plans.local_problem(plan)


def _plan_kind(plan: dict) -> tuple[str, str]:
    """→ (kind, mode) of an action plan."""
    return ("write", "write") if plan["mode"] == "write" else ("read", "lookup")


# The render action (spec/local-runner.md): a lookup that renders one URL of its site on a person's local runner.
# In Phase 1 it is the only local action, and creating one is what marks it local.
RENDER_OPTIONS = {"timeout_s": 75, "block_resources": True}
MAX_RENDER_TIMEOUT_S = 300
RENDER_INPUT_SCHEMA = {
    "type": "object",
    "properties": {"url": {"type": "string", "format": "uri", "description": "a page on this site"}},
    "required": ["url"],
}
_CAPTURED_SCHEMA = {
    "type": "object",
    "properties": {
        "method": _STR, "url": _STR,
        "headers": {"type": "object", "description": "request headers; credential headers are dropped on the runner"},
        "body": _NSTR, "status": {"type": "integer"}, "content_type": _STR,
        "response": {"type": ["string", "null"], "description": "the response body; null when left out for size"},
        "secret_headers": {"type": "array", "items": _STR, "description": "names of the headers that were dropped"},
        "response_headers": {"type": "object", "description": "response headers, without Set-Cookie"}},
}
RENDER_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "html": {"type": "string", "description": "the rendered DOM"},
        "final_url": _STR,
        "requests": {"type": "array", "maxItems": 60, "items": _CAPTURED_SCHEMA,
                     "description": "every xhr/fetch the page made, any method or host"},
        "opened": {"type": "array", "maxItems": 0, "description": "always empty on the runner"},
        "dropped_responses": {"type": "integer", "description": "response bodies left out for size"}},
    "required": ["html", "final_url", "requests"],
}


def render_options(value) -> dict:
    """The options of a render action as stored in its version snapshot → {"timeout_s", "block_resources"}.
    SiteError(422) when they are not that."""
    if not isinstance(value, dict):
        raise SiteError(422, "invalid_input", "render must be an object: {\"timeout_s\", \"block_resources\"}")
    timeout_s, block = value.get("timeout_s"), value.get("block_resources")
    if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
            or not 1 <= timeout_s <= MAX_RENDER_TIMEOUT_S):
        raise SiteError(422, "invalid_input", f"render.timeout_s must be a number from 1 to {MAX_RENDER_TIMEOUT_S}")
    if not isinstance(block, bool):
        raise SiteError(422, "invalid_input", "render.block_resources must be true or false")
    return {"timeout_s": timeout_s, "block_resources": block}


def schemas_for(mode: str) -> tuple[dict, dict]:
    if mode == "list":
        return LIST_INPUT_SCHEMA, list_output_schema(EVENT_DATA_SCHEMA)
    return {"type": "object"}, {"type": "object"}


def seed_code_actions() -> int:
    """Idempotent: create the code sites/actions (locked version 1) that do not exist yet."""
    created = 0
    with session_scope() as s:
        for base, name, kind, mode, entity, conn, conn_action in CODE_ACTIONS:
            site_id, base_url, host = parse_base_url(base)
            if s.get(Site, site_id) is None:
                s.add(Site(site_id=site_id, base_url=base_url, name=host))
                s.flush()
            if s.scalar(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name)):
                continue
            ins, outs = schemas_for(mode)
            a = SiteAction(site_id=site_id, name=name, kind=kind, mode=mode, entity=entity, implementation="code",
                           connector=conn, connector_action=conn_action, seed_urls=[base_url], status="locked",
                           locked_version=1, input_schema=ins, output_schema=outs)
            s.add(a)
            s.flush()
            s.add(ActionVersion(action_id=a.id, version=1, status="locked", locked_at=now(), locked_by="system",
                                implementation_snapshot={"implementation": "code", "connector": conn,
                                                         "action": conn_action}))
            created += 1
    if created:
        log.info("code_actions_seeded", created=created)
    return created


def seed_plan_actions() -> int:
    """Idempotent: create the shipped action plans as draft actions (version 1, draft). When a release changes a
    shipped plan, the new plan is added as the action's next draft version (once: only while no stored version holds
    it). Nothing is overwritten or locked here: an admin checks the draft and locks it. → actions + versions added"""
    from scraper0 import site_plans
    from scraper0.core import action_plans
    created = added = 0
    with session_scope() as s:
        for base, name, entity, file, run_on in PLAN_ACTIONS:
            site_id, base_url, host = parse_base_url(base)
            if s.get(Site, site_id) is None:
                s.add(Site(site_id=site_id, base_url=base_url, name=host, run_on=run_on))
                s.flush()
            plan = action_plans.validate(site_plans.load(site_id, file))
            if run_on == "local":
                problem = local_plan_problem(plan)
                if problem is not None:            # a packaging error: never seed a local plan that cannot run
                    raise ValueError(f"shipped plan {site_id}/{file} cannot run on a local runner: {problem}")
            a = s.scalar(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name))
            if a is None:
                _add_plan_action(s, site_id, name, entity, plan, [base_url], None, run_on)
                created += 1
            elif a.implementation == "plan" and plan not in [
                    (v.implementation_snapshot or {}).get("plan")
                    for v in s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id))]:
                v = _add_plan_version(s, a, plan)
                log.info("shipped_plan_added_as_draft", site_id=site_id, action=name, version=v.version)
                added += 1
    if created:
        log.info("plan_actions_seeded", created=created)
    return created + added


def _add_plan_action(s, site_id: str, name: str, entity: str, plan: dict, seeds: list[str],
                     tenant_id: str | None, run_on: str = "cloud") -> SiteAction:
    from scraper0.core import action_plans
    kind, mode = _plan_kind(plan)
    ins, outs = action_plans.schemas(plan)
    a = SiteAction(site_id=site_id, name=name, kind=kind, mode=mode, entity=entity, implementation="plan",
                   run_on=run_on, seed_urls=seeds, status="draft", input_schema=ins, output_schema=outs,
                   created_by_tenant=tenant_id)
    s.add(a)
    s.flush()
    s.add(ActionVersion(action_id=a.id, version=1, status="draft",
                        implementation_snapshot={"implementation": "plan", "plan": plan}))
    return a


# ------------------------------------------------------------------ serialisation

def _iso(d: datetime | None) -> str | None:
    if d is not None and d.tzinfo is None:          # SQLite returns naive UTC
        d = d.replace(tzinfo=timezone.utc)
    return d.isoformat() if d else None


def action_public(a: SiteAction) -> dict:
    return {"site_id": a.site_id, "name": a.name, "kind": a.kind, "entity": a.entity,
            "implementation": a.implementation, "run_on": a.run_on or "cloud",
            "seed_urls": list(a.seed_urls or []), "status": a.status,
            "locked_version": a.locked_version, "input_schema": a.input_schema or {},
            "output_schema": a.output_schema or {}, "last_success_at": _iso(a.last_success_at),
            "last_failure_at": _iso(a.last_failure_at), "consecutive_failures": a.consecutive_failures or 0}


def preview_for(preview, tenant_id: str | None):
    """A version's preview as one tenant sees it (P5.7). Versions are a shared catalogue but a local write's dry
    runs are a tenant's own (who ran it, the post text, what the page showed, the evidence): they are stored per
    tenant under `dry_run_by_tenant` and the caller sees only its own entry, as `dry_run`. Another tenant's entry
    is never shown, nor an old-format shared `dry_run` (its tenant is unknown). A preview left with nothing is None,
    as before any dry run."""
    if not isinstance(preview, dict):
        return preview
    out = {k: v for k, v in preview.items() if k not in ("dry_run", "dry_run_by_tenant")}
    by = preview.get("dry_run_by_tenant")
    mine = by.get(tenant_id) if isinstance(by, dict) and isinstance(tenant_id, str) else None
    if isinstance(mine, dict):
        out["dry_run"] = mine
    if not out and ("dry_run" in preview or "dry_run_by_tenant" in preview):
        return None
    return out


def version_public(v: ActionVersion, tenant_id: str | None = None) -> dict:
    """A version for the API. `tenant_id` is the caller's: only that tenant's dry run is in the preview."""
    d = {"version": v.version, "status": v.status, "created_at": _iso(v.created_at), "locked_at": _iso(v.locked_at),
         "locked_by": v.locked_by, "preview": preview_for(v.preview, tenant_id),
         "implementation_snapshot": v.implementation_snapshot or {}, "job_id": v.job_id}
    plan = (v.implementation_snapshot or {}).get("plan")
    if isinstance(plan, dict) and plan.get("mode") == "write":      # what the lock dialog shows (P5.13)
        from scraper0.core import action_plans
        try:
            d["write_summary"] = action_plans.write_summary(plan)
        except Exception:                  # noqa: BLE001 - a malformed stored plan has no summary, never a 500
            d["write_summary"] = None
    return d


def _actions(s, site_id: str) -> list[SiteAction]:
    return list(s.scalars(select(SiteAction).where(SiteAction.site_id == site_id).order_by(SiteAction.name)))


def _action_summary(a: SiteAction) -> dict:
    return {"name": a.name, "kind": a.kind, "mode": a.mode, "status": a.status, "run_on": a.run_on or "cloud"}


def site_summary(s, site: Site, actions: list[SiteAction] | None = None) -> dict:
    actions = actions if actions is not None else _actions(s, site.site_id)
    return {"site_id": site.site_id, "base_url": site.base_url, "name": site.name, "run_on": site.run_on or "cloud",
            "actions": [_action_summary(a) for a in actions]}


def has_sign_in(s, site_id: str) -> bool:
    """A site has a sign-in when any version of any of its plan actions has a `session` step (A39). A render action
    is refused on such a site: it would return the signed-in page whole."""
    from scraper0.core import action_plans
    snaps = s.scalars(select(ActionVersion.implementation_snapshot)
                      .join(SiteAction, SiteAction.id == ActionVersion.action_id)
                      .where(SiteAction.site_id == site_id, SiteAction.implementation == "plan"))
    return any(isinstance((snap or {}).get("plan"), dict) and action_plans.has_session(snap["plan"])
               for snap in snaps)


def pacing_public(site: Site) -> dict:
    """The site's local runner pacing: the effective values and the built-in limits (spec/local-runner.md P2.5)."""
    from scraper0.services import pacing
    eff, lim = pacing.effective(site), pacing.builtin(site.site_id)
    return {"min_interval_s": eff.min_interval_s, "daily_cap": eff.daily_cap,
            "daily_page_loads": eff.daily_page_loads,
            "limits": {"min_interval_s": lim.min_interval_s, "daily_cap": lim.daily_cap,
                       "daily_page_loads": lim.daily_page_loads}}


def site_public(s, site: Site) -> dict:
    actions = _actions(s, site.site_id)
    d = site_summary(s, site, actions)
    t = s.get(Tenant, site.created_by_tenant) if site.created_by_tenant else None
    d.update({"created_at": _iso(site.created_at), "created_by_tenant": t.slug if t else None,
              "has_sign_in": has_sign_in(s, site.site_id), "pacing": pacing_public(site),
              "actions": [action_public(a) for a in actions]})
    return d


# ------------------------------------------------------------------ lookups

def get_site(s, site_id: str) -> Site:
    site = s.get(Site, site_id)
    if site is None:
        raise SiteError(404, "site_not_onboarded", f"site {site_id!r} is not onboarded")
    return site


def get_action(s, site_id: str, name: str) -> SiteAction:
    get_site(s, site_id)
    a = s.scalar(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name))
    if a is None:
        raise SiteError(404, "action_not_available", f"site {site_id!r} has no action {name!r}")
    return a


def get_locked(s, site_id: str, name: str) -> tuple[SiteAction, ActionVersion]:
    a = get_action(s, site_id, name)
    v = None
    if a.locked_version is not None:
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id,
                                                 ActionVersion.version == a.locked_version))
    if v is None:
        raise SiteError(404, "action_not_available", f"action {name!r} on {site_id!r} has no locked version")
    return a, v


# ------------------------------------------------------------------ mutations

def create_site(base_url: str, tenant_id: str | None) -> tuple[dict, bool]:
    site_id, base, name = parse_base_url(base_url)
    with session_scope() as s:
        site = s.get(Site, site_id)
        if site is not None:
            return site_public(s, site), True
        site = Site(site_id=site_id, base_url=base, name=name, created_by_tenant=tenant_id)
        s.add(site)
        s.flush()
        return site_public(s, site), False


def create_action(site_id: str, body: dict, tenant_id: str | None) -> dict:
    from scraper0.core.entities import BUILTIN_SPECS
    name = body.get("name")
    if not isinstance(name, str) or not ACTION_NAME.fullmatch(name):
        raise SiteError(422, "invalid_input", "name must be snake_case (a-z, 0-9, _; ≤ 64 characters)")
    if body.get("implementation") == "render":
        return _create_render_action(site_id, name, body, tenant_id)
    if body.get("plan") is not None:
        return _create_plan_action(site_id, name, body, tenant_id)
    if body.get("run_on", "cloud") != "cloud":
        raise SiteError(422, "invalid_input", "only lookup plans and render actions can run on a local runner; "
                                              "run_on must be cloud here")
    kind = body.get("kind", "read")
    if kind == "write":
        raise SiteError(422, "invalid_input", "a write action needs a plan (\"plan\": an action plan) or a code connector")
    if kind != "read":
        raise SiteError(422, "invalid_input", "kind must be read or write")
    entity = body.get("entity", "event")
    if entity not in BUILTIN_SPECS:
        raise SiteError(422, "invalid_input", f"entity must be one of {sorted(BUILTIN_SPECS)}")
    with session_scope() as s:
        site = get_site(s, site_id)
        seeds = body.get("seed_urls") or [site.base_url]
        if not isinstance(seeds, list) or len(seeds) > 20:
            raise SiteError(422, "invalid_input", "seed_urls must be a list of at most 20 URLs")
        for u in seeds:
            try:
                ok = site_id_of(u) == site_id
            except SiteError:
                ok = False
            if not ok:
                raise SiteError(422, "invalid_input", f"seed URL {u!r} is not on {site.base_url}")
        if s.scalar(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name)):
            raise SiteError(409, "action_exists", f"site {site_id!r} already has an action {name!r}")
        ins, outs = schemas_for("list")
        a = SiteAction(site_id=site_id, name=name, kind="read", mode="list", entity=entity, implementation="learned",
                       seed_urls=list(dict.fromkeys(seeds)), status="draft", input_schema=ins, output_schema=outs,
                       created_by_tenant=tenant_id)
        s.add(a)
        s.flush()
        return action_public(a)


def _create_render_action(site_id: str, name: str, body: dict, tenant_id: str | None) -> dict:
    """A render action: a local lookup of one page of this site. Draft version 1 is created with it; it needs no
    learning and no preview, only an admin's lock."""
    if body.get("kind", "read") != "read":
        raise SiteError(422, "invalid_input", "kind must be read for a render action")
    if body.get("run_on", "local") != "local":
        raise SiteError(422, "invalid_input", "run_on must be local for a render action")
    if body.get("plan") is not None:
        raise SiteError(422, "invalid_input", "a render action takes no plan")
    with session_scope() as s:
        site = get_site(s, site_id)
        if s.scalar(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name)):
            raise SiteError(409, "action_exists", f"site {site_id!r} already has an action {name!r}")
        if has_sign_in(s, site_id):
            raise SiteError(422, "invalid_input", f"{site_id} has a sign-in: a render action would return its "
                                                  "signed-in pages whole, so it cannot have one (use a plan action)")
        a = SiteAction(site_id=site_id, name=name, kind="read", mode="lookup", entity="page", implementation="render",
                       run_on="local", seed_urls=[site.base_url], status="draft", input_schema=RENDER_INPUT_SCHEMA,
                       output_schema=RENDER_OUTPUT_SCHEMA, created_by_tenant=tenant_id)
        s.add(a)
        s.flush()
        s.add(ActionVersion(action_id=a.id, version=1, status="draft", preview=None,
                            implementation_snapshot={"implementation": "render", "render": dict(RENDER_OPTIONS)}))
        return action_public(a)


def _checked_plan(plan) -> dict:
    from scraper0.core import action_plans
    from scraper0.core.plans import PlanError
    try:
        return action_plans.validate(plan)
    except PlanError as e:
        raise SiteError(422, "invalid_input", f"plan: {e}") from None


def _create_plan_action(site_id: str, name: str, body: dict, tenant_id: str | None) -> dict:
    """A lookup or write action from an action plan (core/action_plans.py): draft version 1 holds the plan.
    `run_on`, when not sent: a lookup plan is local when the site's run_on is local and the plan can run locally, or
    when the plan cannot run on the cloud (it signs in only on a person's machine); else cloud."""
    from scraper0.core import action_plans
    plan = _checked_plan(body["plan"])
    entity = body.get("entity") or ("record" if plan["mode"] == "lookup" else "submission")
    if not isinstance(entity, str) or not ACTION_NAME.fullmatch(entity):
        raise SiteError(422, "invalid_input", "entity must be snake_case")
    run_on = body.get("run_on")
    if run_on is not None and run_on not in RUN_ON:
        raise SiteError(422, "invalid_input", "run_on must be cloud or local")
    kind, mode = _plan_kind(plan)
    if run_on is not None:
        # a new action has no locked version yet; a write sent as local is checked now (P5.4)
        problem = run_on_problem("plan", mode, None, run_on)
        if problem is None and mode == "write" and run_on == "local":
            why = action_plans.local_write_problem(plan)
            problem = f"this plan cannot run on a local runner: {why}" if why else None
        if problem:
            raise SiteError(422, "invalid_input", problem)
    with session_scope() as s:
        site = get_site(s, site_id)
        if s.scalar(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name)):
            raise SiteError(409, "action_exists", f"site {site_id!r} already has an action {name!r}")
        if run_on is None:
            run_on = "cloud"
            if mode == "lookup" and ((site.run_on == "local" and action_plans.local_problem(plan) is None)
                                     or action_plans.cloud_problem(plan) is not None):
                run_on = "local"
            elif mode == "write" and action_plans.cloud_problem(plan) is not None:
                run_on = "local"                   # a write that uses the Phase 5 steps runs only locally (P5.4)
        return action_public(_add_plan_action(s, site_id, name, entity, plan, [site.base_url], tenant_id, run_on))


def run_on_problem(implementation: str, mode: str, plan: dict | None, run_on: str) -> str | None:
    """Why an action cannot run where `run_on` says (the table of spec/local-runner.md P2.3), or None. `plan` is the
    locked version's plan, None when there is none."""
    from scraper0.core import action_plans
    if run_on not in RUN_ON:
        return "run_on must be cloud or local"
    if implementation == "render":
        return None if run_on == "local" else "a render action runs only on a local runner"
    if implementation != "plan" or mode not in ("lookup", "write"):
        return None if run_on == "cloud" else "only lookup plans and render actions can run on a local runner"
    if plan is None:
        return None
    if run_on == "local":
        problem = local_plan_problem(plan) if mode == "write" else action_plans.local_problem(plan)
        return f"the locked version cannot run on a local runner: {problem}" if problem else None
    problem = action_plans.cloud_problem(plan)
    return f"the locked version cannot run on the cloud: {problem}" if problem else None


def _lock_problem(a: SiteAction, v: ActionVersion) -> str | None:
    """A plan version is locked only when it can run where its action runs (A41)."""
    from scraper0.core import action_plans
    if a.implementation != "plan":
        return None
    plan = (v.implementation_snapshot or {}).get("plan") or {}
    if (a.run_on or "cloud") == "local":
        problem = local_plan_problem(plan) if a.mode == "write" else action_plans.local_problem(plan)
        return f"version {v.version} cannot run on a local runner: {problem}" if problem else None
    problem = action_plans.cloud_problem(plan)
    return (f"version {v.version} cannot run on the cloud ({problem}): set run_on local first"
            if problem else None)


def _locked_plan(s, a: SiteAction) -> dict | None:
    if a.implementation != "plan" or a.locked_version is None:
        return None
    v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id,
                                             ActionVersion.version == a.locked_version))
    return (v.implementation_snapshot or {}).get("plan") if v is not None else None


_PACING_COLUMNS = {"min_interval_s": "pace_min_interval_s", "daily_cap": "pace_daily_cap",
                   "daily_page_loads": "pace_daily_page_loads",
                   "pace_min_interval_s": "pace_min_interval_s", "pace_daily_cap": "pace_daily_cap",
                   "pace_daily_page_loads": "pace_daily_page_loads"}


def patch_site(site_id: str, body) -> dict:
    """PATCH /v2/sites/{site_id}: {"run_on"?, "pacing"?} (any tenant admin, A43). run_on is the default for actions
    created later; it does not move existing ones. Pacing accepts only values stricter than the built-in limits."""
    from scraper0.services import pacing
    with session_scope() as s:
        site = get_site(s, site_id)
        if not isinstance(body, dict) or not body:
            raise SiteError(422, "invalid_input", "send run_on and/or pacing")
        unknown = sorted(set(body) - {"run_on", "pacing"})
        if unknown:
            raise SiteError(422, "invalid_input", f"unknown field(s): {', '.join(unknown)}; send run_on and/or pacing")
        if "run_on" in body and body["run_on"] not in RUN_ON:
            raise SiteError(422, "invalid_input", "run_on must be cloud or local")
        columns = pacing.check_setting(site_id, body["pacing"]) if "pacing" in body else {}
        if "run_on" in body:
            site.run_on = body["run_on"]
        for key, value in columns.items():
            setattr(site, _PACING_COLUMNS[key], value)
        s.flush()
        log.info("site_settings_changed", site_id=site_id, fields=sorted(body))
        return site_public(s, site)


def patch_action(site_id: str, name: str, body) -> dict:
    """PATCH /v2/sites/{site_id}/actions/{name}: {"run_on"} by the table of spec/local-runner.md P2.3."""
    with session_scope() as s:
        a = get_action(s, site_id, name)
        if not isinstance(body, dict) or not body:
            raise SiteError(422, "invalid_input", "send run_on")
        unknown = sorted(set(body) - {"run_on"})
        if unknown:
            raise SiteError(422, "invalid_input", f"unknown field(s): {', '.join(unknown)}; send run_on")
        problem = run_on_problem(a.implementation, a.mode, _locked_plan(s, a), body["run_on"])
        if problem:
            raise SiteError(422, "invalid_input", problem)
        a.run_on = body["run_on"]
        s.flush()
        log.info("action_run_on_changed", site_id=site_id, action=name, run_on=a.run_on)
        return action_public(a)


def add_plan_version(site_id: str, name: str, plan) -> dict:
    """A new draft version of a plan action (an edited or repaired plan). It takes effect when locked."""
    plan = _checked_plan(plan)
    with session_scope() as s:
        a = get_action(s, site_id, name)
        if a.implementation != "plan":
            raise SiteError(422, "invalid_input", "only plan actions take a plan; list actions are learned")
        if _plan_kind(plan) != (a.kind, a.mode):
            raise SiteError(422, "invalid_input", f"the plan's mode must stay {a.mode}")
        return version_public(_add_plan_version(s, a, plan))


def _add_plan_version(s, a: SiteAction, plan: dict) -> ActionVersion:
    last = s.scalar(select(ActionVersion.version).where(ActionVersion.action_id == a.id)
                    .order_by(ActionVersion.version.desc()).limit(1)) or 0
    v = ActionVersion(action_id=a.id, version=last + 1, status="draft",
                      implementation_snapshot={"implementation": "plan", "plan": plan})
    s.add(v)
    s.flush()
    return v


def start_learn(site_id: str, name: str, tenant_id: str) -> dict:
    """Create a draft version and the job that fills its preview and snapshot."""
    from scraper0.jobs import runner
    with session_scope() as s:
        a = get_action(s, site_id, name)
        if a.mode != "list":
            raise SiteError(422, "invalid_input", "only list read actions can be learned or repaired")
        last = s.scalar(select(ActionVersion.version).where(ActionVersion.action_id == a.id)
                        .order_by(ActionVersion.version.desc()).limit(1)) or 0
        j = runner.add_job(s, tenant_id, "site_learn", {"site_id": site_id, "action": name, "version": last + 1})
        s.add(ActionVersion(action_id=a.id, version=last + 1, status="draft", job_id=j.id,
                            implementation_snapshot={}))
        job_id, version = j.id, last + 1
    runner.dispatch(job_id)
    return {"job_id": job_id, "version": version}


def list_versions(site_id: str, name: str, tenant_id: str | None = None) -> list[dict]:
    """Every version, newest first, as the caller's tenant sees it (its own dry runs only, P5.7)."""
    with session_scope() as s:
        a = get_action(s, site_id, name)
        rows = s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id)
                         .order_by(ActionVersion.version.desc()))
        return [version_public(v, tenant_id) for v in rows]


def lock_version(site_id: str, name: str, version: int, locked_by: str) -> None:
    with session_scope() as s:
        a = get_action(s, site_id, name)
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id, ActionVersion.version == version))
        if v is None:
            raise SiteError(404, "not_found", f"action {name!r} has no version {version}")
        if v.status == "broken":
            raise SiteError(422, "invalid_input", f"version {version} failed to learn and cannot be locked")
        if v.preview is None and a.implementation == "learned":
            raise SiteError(422, "invalid_input", f"version {version} is still being learned")
        problem = _lock_problem(a, v)
        if problem:
            raise SiteError(422, "invalid_input", problem)
        if v.status == "locked":
            return
        for old in s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id,
                                                         ActionVersion.status == "locked")):
            old.status = "retired"
        v.status, v.locked_at, v.locked_by = "locked", now(), locked_by
        if a.implementation == "plan":                        # the contract follows the locked plan
            from scraper0.core import action_plans
            a.input_schema, a.output_schema = action_plans.schemas((v.implementation_snapshot or {})["plan"])
        a.locked_version, a.status, a.consecutive_failures = version, "locked", 0
        a.last_scraped_at, a.last_item_count = None, None      # the next read refreshes with this version


def contract(site_id: str, name: str, base: str) -> dict:
    with session_scope() as s:
        a, v = get_locked(s, site_id, name)
        poll = ""
        verb = "write" if a.kind == "write" else "read"
        endpoint = f"{base.rstrip('/')}/v2/sites/{site_id}/actions/{name}/{verb}"
        if a.mode == "list":
            body = {"options": {}, "freshness_hours": 48, "timeout_s": 60}
            extra = ""
        elif a.implementation == "plan":
            from scraper0.core import action_plans
            plan = (v.implementation_snapshot or {})["plan"]
            body = {"input": action_plans.example_input(plan)}
            if (plan.get("auth") or {}).get("fields"):
                body["auth"] = {f: f"<{f}>" for f in plan["auth"]["fields"]}
            if a.mode == "write":
                body["force"] = False
            if (a.run_on or "cloud") == "local":              # runs as a person, on their runner
                body["run_as"] = "<member email>"
            body["timeout_s"] = 300 if a.mode == "write" else 60
            run_timeout = plan.get("run_timeout_s")
            if ((a.run_on or "cloud") == "local" and isinstance(run_timeout, int)
                    and not isinstance(run_timeout, bool) and run_timeout > LONG_CALL_S):
                # a long call, a read or a write: submit, then follow the job (P3.7, P5.5)
                body["timeout_s"] = 0
                answer = ("{\"data\": {\"status\": \"running\", \"idempotency_key\": \"…\", \"job_id\": \"job_…\", "
                          "\"replayed\": false}}" if a.mode == "write" else "{\"data\": {\"job_id\": \"job_…\"}}")
                poll = (f"\n# → 202 {answer}: follow the job until it ends"
                        + (" (or send the same Idempotency-Key again: the stored outcome)" if a.mode == "write"
                           else "")
                        + f"\ncurl -sS '{base.rstrip('/')}/v1/jobs/<job_id>' -H \"X-API-Key: $SCRAPER0_API_KEY\"")
            extra = " \\\n  -H 'Idempotency-Key: <your-unique-key>'" if a.mode == "write" else ""
        elif a.implementation == "render":                    # a page of this site, rendered on a local runner
            body = {"input": {"url": f"{s.get(Site, site_id).base_url}/"}, "run_as": "<member email>", "timeout_s": 60}
            extra = ""
        elif a.mode == "lookup":                              # a code lookup or write: its schema says the input
            body = {"input": {}, "timeout_s": 60}
            extra = ""
        else:
            body = {"input": {}, "force": False, "timeout_s": 300}
            extra = " \\\n  -H 'Idempotency-Key: <your-unique-key>'"
        run_on = a.run_on or "cloud"
        curl = (f"curl -sS -X POST '{endpoint}' \\\n  -H \"X-API-Key: $SCRAPER0_API_KEY\" \\\n"
                f"  -H 'Content-Type: application/json'{extra} \\\n  -d '{json.dumps(body)}'{poll}")
        return {"site_id": site_id, "action": name, "kind": a.kind, "version": v.version, "run_on": run_on,
                "input_schema": a.input_schema or {}, "output_schema": a.output_schema or {},
                "endpoint": endpoint, "curl": curl}
