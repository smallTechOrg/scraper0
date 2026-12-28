"""v2: sites and actions (spec/api-v2.md). Sites are shared across tenants; reads and writes run as the caller's tenant."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Body, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, or_, select

from scraper0.api.deps import APIError, Principal, error_response, require_admin, require_platform_admin, resolve
from scraper0.db.models import Site
from scraper0.db.session import session_scope
from scraper0.services import analytics as analytics_svc
from scraper0.services import monitoring as monitoring_svc
from scraper0.services import recipe_export, site_calls
from scraper0.services import sites as sites_svc
from scraper0.services.sites import SiteError

router = APIRouter(prefix="/v2")


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except SiteError as e:
        raise APIError(e.status, e.code, e.message, e.extra) from None


def _viewer(request: Request) -> Principal:
    p = resolve(request, need_tenant=False)
    if p.is_platform_admin:
        return p
    if p.tenant is None:
        raise APIError(400, "no_tenant", "you are not a member of any tenant")
    if p.tenant.status != "active":
        raise APIError(403, "tenant_suspended", "this tenant is suspended")
    return p


def _admin(request: Request) -> Principal:
    p = _viewer(request)
    require_admin(p)            # tenant admin, or platform admin
    return p


def _who(p: Principal) -> str:
    return p.user.email if p.user else f"api_key:{p.tenant.slug if p.tenant else '?'}"


def _base(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0]
    return f"{proto}://{host.strip()}"


# ------------------------------------------------------------------ export (all locked recipes)

@router.get("/export")
def export_all(request: Request):
    require_platform_admin(request)
    return {"data": recipe_export.bundle()}


# ------------------------------------------------------------------ sites

def _window_args(days: int, from_: str | None, to: str | None) -> tuple[date | None, date | None]:
    """Validate a window the dashboards take: `days` (0 = all history) or an IST `from`..`to` range (both included)."""
    if not 0 <= days <= monitoring_svc.MAX_DAYS:
        raise APIError(422, "invalid_input", f"days must be 0 (all) to {monitoring_svc.MAX_DAYS}")
    dates = []
    for name, raw in (("from", from_), ("to", to)):
        try:
            dates.append(date.fromisoformat(raw) if raw else None)
        except ValueError:
            raise APIError(422, "invalid_input", f"{name} must be a date like 2026-12-01") from None
    start, end = dates
    if start and end and start > end:
        raise APIError(422, "invalid_input", "from must not be after to")
    if start and end and (end - start).days >= monitoring_svc.MAX_DAYS:
        raise APIError(422, "invalid_input", f"the date range can be at most {monitoring_svc.MAX_DAYS} days")
    return start, end


def _site_ids(site_id: list[str]) -> list[str]:
    return [x.strip() for raw in site_id for x in raw.split(",") if x.strip()]


@router.get("/monitoring")
def monitoring(request: Request, site_id: list[str] = Query(default=[]), days: int = 30,
               from_: str | None = Query(default=None, alias="from"), to: str | None = None):
    """What scraper0 did on each site, by version (runs, events created, what started them). Platform-wide: every
    signed-in caller sees the same numbers. `site_id` may repeat or be comma-separated (none = every site). The
    window is `from`..`to` (YYYY-MM-DD, IST days, both included, either may be left out), else the last `days`
    (0 = all history)."""
    _viewer(request)
    start, end = _window_args(days, from_, to)
    return {"data": monitoring_svc.build(site_ids=_site_ids(site_id), days=days or None, start=start, end=end)}


@router.get("/analytics")
def analytics(request: Request, action: str | None = None, site_id: list[str] = Query(default=[]), version: int | None = None,
              days: int = 30, from_: str | None = Query(default=None, alias="from"), to: str | None = None):
    """What was done (named from each action's entity and kind), the exact errors, and the attributes that came back
    missing. Platform-wide, like /v2/monitoring. `action` is an action name or `learn` (learning and repair);
    `version` narrows to one version of it."""
    _viewer(request)
    start, end = _window_args(days, from_, to)
    return {"data": analytics_svc.build(action=action or None, site_ids=_site_ids(site_id), version=version,
                                        days=days or None, start=start, end=end)}


@router.get("/sites")
def list_sites(request: Request, q: str | None = None):
    _viewer(request)
    with session_scope() as s:
        query = select(Site)
        if q and q.strip():
            like = f"%{q.strip().lower()}%"
            query = query.where(or_(func.lower(Site.site_id).like(like), func.lower(Site.base_url).like(like),
                                    func.lower(Site.name).like(like)))
        return {"data": [sites_svc.site_summary(s, site) for site in s.scalars(query.order_by(Site.site_id))]}


@router.post("/sites")
def create_site(request: Request, response: Response, body: dict = Body(...)):
    p = _admin(request)
    data, existing = _call(sites_svc.create_site, body.get("base_url"), p.tenant.id if p.tenant else None)
    response.status_code = 200 if existing else 201
    return {"data": data, "existing": existing}


@router.get("/sites/{site_id}")
def get_site(site_id: str, request: Request):
    _viewer(request)
    with session_scope() as s:
        return {"data": sites_svc.site_public(s, _call(sites_svc.get_site, s, site_id))}


@router.patch("/sites/{site_id}")
def patch_site(site_id: str, request: Request, body=Body(None)):
    """{"run_on"?: "cloud" | "local", "pacing"?: {"min_interval_s"?, "daily_cap"?, "daily_page_loads"?}} (tenant
    admin, A43; P3.6)."""
    _admin(request)
    return {"data": _call(sites_svc.patch_site, site_id, body)}


# ------------------------------------------------------------------ actions

@router.post("/sites/{site_id}/actions", status_code=201)
def create_action(site_id: str, request: Request, body: dict = Body(...)):
    p = _admin(request)
    return {"data": _call(sites_svc.create_action, site_id, body, p.tenant.id if p.tenant else None)}


@router.get("/sites/{site_id}/actions/{name}")
def get_action(site_id: str, name: str, request: Request):
    _viewer(request)
    with session_scope() as s:
        return {"data": sites_svc.action_public(_call(sites_svc.get_action, s, site_id, name))}


@router.patch("/sites/{site_id}/actions/{name}")
def patch_action(site_id: str, name: str, request: Request, body=Body(None)):
    """{"run_on": "cloud" | "local"} (tenant admin): where calls of this action run (spec/local-runner.md P2.3)."""
    _admin(request)
    return {"data": _call(sites_svc.patch_action, site_id, name, body)}


@router.get("/sites/{site_id}/actions/{name}/items")
def action_items(site_id: str, name: str, request: Request, q: str | None = None, sort: str = "last_seen",
                 limit: int = 50, offset: int = 0):
    """Everything stored for this site + action (shared items), whichever run scraped it."""
    from scraper0.services import items as item_svc
    _viewer(request)
    with session_scope() as s:
        _call(sites_svc.get_action, s, site_id, name)
    if sort not in item_svc.SORTS:
        raise APIError(422, "invalid_input", f"sort must be one of {', '.join(item_svc.SORTS)}")
    rows, total = item_svc.list_items(None, q, max(1, min(limit, 500)), max(0, offset), site_id=site_id,
                                      action=name, sort=sort)
    return {"data": rows, "total": total}


def _learn(site_id: str, name: str, request: Request, response: Response, by: str = "learn"):
    p = _admin(request)
    if p.tenant is None:
        raise APIError(400, "no_tenant", "pick a tenant (X-Tenant) to run the learn job as")
    response.status_code = 202
    return {"data": _call(sites_svc.start_learn, site_id, name, p.tenant.id, trigger=monitoring_svc.trigger_from(p, by))}


@router.post("/sites/{site_id}/actions/{name}/learn")
def learn(site_id: str, name: str, request: Request, response: Response):
    return _learn(site_id, name, request, response)


@router.post("/sites/{site_id}/actions/{name}/repair")
def repair(site_id: str, name: str, request: Request, response: Response):
    return _learn(site_id, name, request, response, by="repair")


@router.post("/sites/{site_id}/actions/{name}/refresh")
def refresh(site_id: str, name: str, request: Request, response: Response):
    """Refresh the locked version now, ignoring freshness (replaces "run connector" from the dashboard).
    Joins a refresh that is already running for this site + action."""
    p = _admin(request)
    if p.tenant is None:
        raise APIError(400, "no_tenant", "pick a tenant (X-Tenant) to run the refresh as")
    from scraper0.db.models import Job, now
    t0 = now()
    job_id = _call(site_calls.refresh_now, p.tenant.id, site_id, name, trigger=monitoring_svc.trigger_from(p, "refresh_now"))
    if job_id is None:
        raise APIError(503, "dispatch_failed", "the refresh could not be started; try again")
    with session_scope() as s:
        j = s.get(Job, job_id)
        created = site_calls._aware(j.created_at) if j is not None else None
        joined = created is not None and created < site_calls._aware(t0)
        visible = j is not None and j.tenant_id == p.tenant.id     # GET /v1/jobs/{id} works for this tenant
    response.status_code = 202
    return {"data": {"job_id": job_id, "joined": joined, "visible": visible}}


@router.get("/sites/{site_id}/actions/{name}/versions")
def versions(site_id: str, name: str, request: Request):
    p = _viewer(request)
    tenant_id = p.tenant.id if p.tenant is not None else None     # its own dry runs only (P5.7)
    return {"data": _call(sites_svc.list_versions, site_id, name, tenant_id)}


@router.post("/sites/{site_id}/actions/{name}/versions", status_code=201)
def add_version(site_id: str, name: str, request: Request, body: dict = Body(...)):
    """A new draft version of a plan action: {"plan": <action plan>}."""
    _admin(request)
    return {"data": _call(sites_svc.add_plan_version, site_id, name, body.get("plan"))}


@router.post("/sites/{site_id}/actions/{name}/versions/{n}/lock")
def lock(site_id: str, name: str, n: int, request: Request):
    p = _admin(request)
    _call(sites_svc.lock_version, site_id, name, n, _who(p))
    recipe_export.export_on_lock(site_id, name)
    return {"data": _call(sites_svc.contract, site_id, name, _base(request))}


@router.get("/sites/{site_id}/actions/{name}/export")
def export_action(site_id: str, name: str, request: Request):
    """The locked version as a recipe document (the same JSON `scraper0 export-recipes` writes)."""
    _admin(request)
    return {"data": _call(recipe_export.export_action, site_id, name)}


@router.get("/sites/{site_id}/actions/{name}/contract")
def contract(site_id: str, name: str, request: Request):
    _viewer(request)
    return {"data": _call(sites_svc.contract, site_id, name, _base(request))}


# ------------------------------------------------------------------ calls

def _retry_after(e: SiteError) -> int | None:
    """The seconds of a 429 or 503 that carries `retry_after_s` (at the top, or in `safety` for a safety stop with
    a cool-down, P3.5), else None."""
    if e.status not in (429, 503):
        return None
    for holder in (e.extra, e.extra.get("safety")):
        v = holder.get("retry_after_s") if isinstance(holder, dict) else None
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return None


def _local_call(response: Response, fn, *a, **kw):
    """A call that may run on a local runner → {"data"} with its status; a SiteError with a wait (a pace, a budget,
    a cool-down, the write cap) also carries it as a Retry-After header."""
    try:
        status, data = fn(*a, **kw)
    except SiteError as e:
        wait = _retry_after(e)
        if wait is not None:
            r: JSONResponse = error_response(e.status, e.code, e.message, e.extra)
            r.headers["Retry-After"] = str(wait)
            return r
        raise APIError(e.status, e.code, e.message, e.extra) from None
    response.status_code = status
    return {"data": data}


@router.post("/sites/{site_id}/actions/{name}/read")
def read(site_id: str, name: str, request: Request, response: Response, body: dict | None = Body(None)):
    p = resolve(request)
    body = body or {}
    with session_scope() as s:
        mode = _call(sites_svc.get_action, s, site_id, name).mode
    if mode == "lookup":
        return _local_call(response, site_calls.read_lookup, p.tenant_id, site_id, name, body,
                           caller_email=p.user.email if p.user else None, trigger=monitoring_svc.trigger_from(p, "lookup"),
                           idem_key=request.headers.get("idempotency-key"))
    return {"data": _call(site_calls.read_list, p.tenant_id, site_id, name, body,
                          trigger=monitoring_svc.trigger_from(p, "read"))}


@router.post("/sites/{site_id}/actions/{name}/write")
def write(site_id: str, name: str, request: Request, response: Response, body: dict | None = Body(None)):
    p = resolve(request)
    return _local_call(response, site_calls.write, p.tenant_id, site_id, name, body or {},
                       request.headers.get("idempotency-key"), caller_email=p.user.email if p.user else None,
                       trigger=monitoring_svc.trigger_from(p, "write"))


@router.post("/sites/{site_id}/actions/{name}/versions/{n}/dry-run")
def dry_run(site_id: str, name: str, n: int, request: Request, response: Response, body=Body(None)):
    """Run version n of a local write action up to, never into, its commit step (spec/local-runner.md P5.7): a
    tenant admin on their own runner, or an API key of the tenant with run_as."""
    p = resolve(request)
    require_admin(p, allow_service=True)
    if body is not None and not isinstance(body, dict):
        raise APIError(422, "invalid_input", "the body must be a JSON object")
    return _local_call(response, site_calls.dry_run, p.tenant_id, site_id, name, n, body or {},
                       p.user.email if p.user and p.via == "session" else None, True)
