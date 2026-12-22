"""v2 sites and actions: identity, schemas, seeding of code actions, serialisation, versions and the contract.

Sites, actions, versions and site items are shared across tenants (what is learned about a public site serves
everyone). Tenant-specific state is only the AI verdict cache and write records.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import structlog
from sqlalchemy import select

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

MAX_URL_CHARS = 8192


def _encodable(url: str) -> bool:
    """False for a string that cannot be stored or sent: a lone surrogate (U+D800..U+DFFF, which JSON can carry as
    "\\ud800") or anything else that is not UTF-8 text."""
    if any(0xD800 <= ord(c) <= 0xDFFF for c in url):
        return False
    try:
        url.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _bare_host(host: str) -> str:
    """The host without one leading "www.", kept when what remains has no dot (www.com is not com)."""
    rest = host.removeprefix("www.")
    return rest if "." in rest else host


def parse_base_url(url: str) -> tuple[str, str, str]:
    """→ (site_id, base_url, name). site_id = host without www., dots replaced by dashes."""
    if not isinstance(url, str) or not url.strip():
        raise SiteError(422, "invalid_input", "base_url is required")
    if len(url) > MAX_URL_CHARS or not _encodable(url):
        raise SiteError(422, "invalid_input", f"base_url must be an http(s) URL of at most {MAX_URL_CHARS} "
                                              "characters of valid text")
    try:
        p = urlsplit(url.strip())
        port = p.port                       # ValueError: not a number, or out of range
    except ValueError:
        raise SiteError(422, "invalid_input", "base_url must be an http(s) URL with a valid host and port") from None
    if p.scheme not in ("http", "https") or not p.hostname:
        raise SiteError(422, "invalid_input", "base_url must be an http(s) URL")
    host = p.hostname.lower()
    netloc = host + (f":{port}" if port else "")
    name = _bare_host(host)
    site_id = (name + (f"-{port}" if port else "")).replace(".", "-")
    return site_id, f"{p.scheme}://{netloc}", name


DEFAULT_PORTS = {"http": 80, "https": 443}
_STRICT_URL = re.compile(r"(https?)://([^/?#]*)([^?#]*)(?:\?([^#]*))?(?:#.*)?", re.I | re.S)
_STRICT_NETLOC = re.compile(r"([^:@\[\]]+)(?::([0-9]{1,5}))?")


def strict_url(url) -> tuple[str, str, int | None, str, str]:
    """Parse an http(s) URL so that this reading and a browser's (WHATWG URL) cannot differ.
    → (scheme, host, port, path, query): host lower-cased and IDNA-normalised (ASCII), port None when not written,
    path starting with "/", fragment dropped. ValueError (with the reason) for anything else: not a string, longer
    than MAX_URL_CHARS, a lone surrogate (not UTF-8 text), a backslash, whitespace or a control character anywhere,
    userinfo, another scheme, no host, an IPv6 literal, a port that is not 1–65535."""
    if not isinstance(url, str) or not url:
        raise ValueError("it must be a string")
    if len(url) > MAX_URL_CHARS:                    # before anything scans it
        raise ValueError(f"it must be at most {MAX_URL_CHARS} characters")
    if not _encodable(url):
        raise ValueError("it must be valid text (no lone surrogate)")
    if "\\" in url:
        raise ValueError("it must not contain a backslash")
    if any(c.isspace() or ord(c) < 0x21 or 0x7f <= ord(c) <= 0x9f for c in url):
        raise ValueError("it must not contain spaces or control characters")
    m = _STRICT_URL.fullmatch(url)
    if m is None:
        raise ValueError("it must be an http(s) URL")
    scheme, netloc, path, query = m.group(1).lower(), m.group(2), m.group(3), m.group(4) or ""
    if "@" in netloc:
        raise ValueError("it must not carry a user name or password")
    n = _STRICT_NETLOC.fullmatch(netloc)
    if n is None:
        raise ValueError("it must have a host name and, at most, a numeric port")
    try:
        host = n.group(1).lower().encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError("its host name is not valid") from None
    if not host:
        raise ValueError("it must have a host name")
    port = int(n.group(2)) if n.group(2) else None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("its port must be from 1 to 65535")
    return scheme, host, port, path or "/", query


def same_site_url(url, base_url: str) -> str:
    """`url` checked to be a page of the site at `base_url` → its canonical form
    (scheme://host[:port]/path[?query]). ValueError (with the reason) when it is not.

    Same site = the same host, scheme and port, compared against the site's base_url (never its site_id):
    - host: equal after dropping one leading "www." on each side, and only when what remains still has a dot
      (www.com is not com); no other subdomain.
    - base_url written with a port: the URL's scheme and port (its scheme's default when not written) must both
      equal the base_url's.
    - base_url without a port: the URL must be on the default port of its own scheme, and its scheme must be the
      base_url's, except that https is always accepted for an http site. Upgrade allowed, downgrade never: an
      http URL of an https site would send the signed-in profile's non-Secure cookies in clear text."""
    scheme, host, port, path, query = strict_url(url)
    site_scheme, site_host, site_port, _, _ = strict_url(base_url)
    if _bare_host(host) != _bare_host(site_host):
        raise ValueError("it is on another host")
    default = DEFAULT_PORTS[scheme]
    port = port or default
    if site_port is not None:
        if scheme != site_scheme:
            raise ValueError(f"it must use {site_scheme}, as the site does")
        if port != site_port:
            raise ValueError("it is on another port")
    else:
        if scheme != site_scheme and not (site_scheme == "http" and scheme == "https"):
            raise ValueError(f"it must use {site_scheme}, as the site does")
        if port != default:
            raise ValueError("it is on another port")
    return f"{scheme}://{host}" + ("" if port == default else f":{port}") + path + (f"?{query}" if query else "")


def site_id_of(url: str) -> str:
    return parse_base_url(url)[0]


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
# draft and locks it before anyone can call it
PLAN_ACTIONS = [
    ("https://www.smartoneblr.com", "track_issue", "issue_status", "track_issue"),
    ("https://www.smartoneblr.com", "report_issue", "issue", "report_issue"),
]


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
        for base, name, entity, file in PLAN_ACTIONS:
            site_id, base_url, host = parse_base_url(base)
            if s.get(Site, site_id) is None:
                s.add(Site(site_id=site_id, base_url=base_url, name=host))
                s.flush()
            plan = action_plans.validate(site_plans.load(site_id, file))
            a = s.scalar(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name))
            if a is None:
                _add_plan_action(s, site_id, name, entity, plan, [base_url], None)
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
                     tenant_id: str | None) -> SiteAction:
    from scraper0.core import action_plans
    kind, mode = _plan_kind(plan)
    ins, outs = action_plans.schemas(plan)
    a = SiteAction(site_id=site_id, name=name, kind=kind, mode=mode, entity=entity, implementation="plan",
                   seed_urls=seeds, status="draft", input_schema=ins, output_schema=outs, created_by_tenant=tenant_id)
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


def version_public(v: ActionVersion) -> dict:
    return {"version": v.version, "status": v.status, "created_at": _iso(v.created_at), "locked_at": _iso(v.locked_at),
            "locked_by": v.locked_by, "preview": v.preview, "implementation_snapshot": v.implementation_snapshot or {},
            "job_id": v.job_id}


def _actions(s, site_id: str) -> list[SiteAction]:
    return list(s.scalars(select(SiteAction).where(SiteAction.site_id == site_id).order_by(SiteAction.name)))


def _action_summary(a: SiteAction) -> dict:
    return {"name": a.name, "kind": a.kind, "mode": a.mode, "status": a.status, "run_on": a.run_on or "cloud"}


def site_summary(s, site: Site, actions: list[SiteAction] | None = None) -> dict:
    actions = actions if actions is not None else _actions(s, site.site_id)
    return {"site_id": site.site_id, "base_url": site.base_url, "name": site.name,
            "actions": [_action_summary(a) for a in actions]}


def site_public(s, site: Site) -> dict:
    actions = _actions(s, site.site_id)
    d = site_summary(s, site, actions)
    t = s.get(Tenant, site.created_by_tenant) if site.created_by_tenant else None
    d.update({"created_at": _iso(site.created_at), "created_by_tenant": t.slug if t else None,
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
    if body.get("run_on", "cloud") != "cloud":
        raise SiteError(422, "invalid_input", "only a render action (\"implementation\": \"render\") can run on a "
                                              "local runner; run_on must be cloud here")
    if body.get("plan") is not None:
        return _create_plan_action(site_id, name, body, tenant_id)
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
    """A lookup or write action from an action plan (core/action_plans.py): draft version 1 holds the plan."""
    plan = _checked_plan(body["plan"])
    entity = body.get("entity") or ("record" if plan["mode"] == "lookup" else "submission")
    if not isinstance(entity, str) or not ACTION_NAME.fullmatch(entity):
        raise SiteError(422, "invalid_input", "entity must be snake_case")
    with session_scope() as s:
        site = get_site(s, site_id)
        if s.scalar(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name)):
            raise SiteError(409, "action_exists", f"site {site_id!r} already has an action {name!r}")
        return action_public(_add_plan_action(s, site_id, name, entity, plan, [site.base_url], tenant_id))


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


def list_versions(site_id: str, name: str) -> list[dict]:
    with session_scope() as s:
        a = get_action(s, site_id, name)
        rows = s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id)
                         .order_by(ActionVersion.version.desc()))
        return [version_public(v) for v in rows]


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
            body["timeout_s"] = 300 if a.mode == "write" else 60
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
                f"  -H 'Content-Type: application/json'{extra} \\\n  -d '{json.dumps(body)}'")
        return {"site_id": site_id, "action": name, "kind": a.kind, "version": v.version, "run_on": run_on,
                "input_schema": a.input_schema or {}, "output_schema": a.output_schema or {},
                "endpoint": endpoint, "curl": curl}
