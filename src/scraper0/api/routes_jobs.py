"""Jobs (history + live progress), scheduled sources (schedules on site actions), stored items + change feed."""
from __future__ import annotations

import base64
import binascii
import json
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Body, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from scraper0.api.deps import APIError, require_admin, resolve
from scraper0.db.models import Job, JobEvent, Source, now
from scraper0.db.session import session_scope
from scraper0.jobs import runner, scheduler
from scraper0.services import entities as entity_svc
from scraper0.services import items as item_svc
from scraper0.services.sites import SiteError

router = APIRouter(prefix="/v1")
SSE_MAX_S = 55 * 60


def _own_job(s, tenant_id: str, job_id: str) -> Job:
    j = s.get(Job, job_id)
    if j is None or j.tenant_id != tenant_id:
        raise APIError(404, "not_found", "job not found")
    return j


@router.post("/jobs")
def create_job(request: Request, body: dict | None = Body(None)):
    """Jobs aren't submitted directly: every scrape runs through an onboarded site and its locked action."""
    resolve(request)
    raise APIError(422, "invalid_input",
                   "ad-hoc jobs are not supported: onboard the site (POST /v2/sites), lock an action, then read it "
                   "(POST /v2/sites/{site_id}/actions/{name}/read) or refresh it "
                   "(POST /v2/sites/{site_id}/actions/{name}/refresh)")


@router.get("/jobs")
def list_jobs(request: Request, status: str | None = None, kind: str | None = None, limit: int = 50,
              before: str | None = None, source_id: str | None = None):
    p = resolve(request)
    with session_scope() as s:
        q = select(Job).where(Job.tenant_id == p.tenant_id)
        if status:
            q = q.where(Job.status == status)
        if kind:
            q = q.where(Job.kind == kind)
        if source_id:
            q = q.where(Job.source_id == source_id)
        if before:
            try:
                q = q.where(Job.created_at < datetime.fromisoformat(before))
            except ValueError:
                raise APIError(422, "invalid_input", "before must be an ISO timestamp")
        rows = s.scalars(q.order_by(Job.created_at.desc()).limit(max(1, min(limit, 200)))).all()
        return {"data": [runner.job_public(j, include_result=False) for j in rows]}


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request):
    p = resolve(request)
    with session_scope() as s:
        local = _own_job(s, p.tenant_id, job_id).runner_user_id is not None
    if local:          # a poller sees runner_offline / runner_busy / runner_lost without waiting for the tick (P3.7)
        from scraper0.services import runners
        with session_scope() as s:
            runners._expire(s, job_id)
    with session_scope() as s:
        return {"data": runner.job_public(_own_job(s, p.tenant_id, job_id))}


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request):
    p = resolve(request)
    with session_scope() as s:
        j = _own_job(s, p.tenant_id, job_id)
        queued_local = j.runner_user_id is not None and j.status == "queued"
    runner.request_cancel(job_id)
    if queued_local:   # a local job cancelled before any runner claimed it opened nothing: refund its page loads
        from scraper0.services import runners
        with session_scope() as s:
            j = s.get(Job, job_id)
            if j is not None and j.status == "cancelled" and j.started_at is None:
                runners._refund(s, job_id)
    with session_scope() as s:
        return {"data": runner.job_public(s.get(Job, job_id))}


@router.get("/jobs/{job_id}/events")
def job_events(job_id: str, request: Request):
    p = resolve(request)
    with session_scope() as s:
        _own_job(s, p.tenant_id, job_id)
    try:
        last = int(request.headers.get("last-event-id") or request.query_params.get("after") or 0)
    except ValueError:
        last = 0

    def stream():
        nonlocal last
        started = time.monotonic()
        yield "retry: 2000\n\n"
        while time.monotonic() - started < SSE_MAX_S:
            with session_scope() as s:
                # failure evidence (P5.9) is never streamed: it has its own endpoint
                evs = s.scalars(select(JobEvent).where(JobEvent.job_id == job_id, JobEvent.id > last,
                                                       JobEvent.type != "evidence")
                                .order_by(JobEvent.id).limit(200)).all()
                rows = [(e.id, e.type, e.data) for e in evs]
                status = s.scalar(select(Job.status).where(Job.id == job_id))
            for eid, etype, data in rows:
                last = eid
                yield f"id: {eid}\nevent: {etype}\ndata: {json.dumps(data, default=str)}\n\n"
                if etype == "done":
                    return
            if status in runner.TERMINAL and not rows:
                yield f"event: done\ndata: {json.dumps({'status': status})}\n\n"
                return
            yield ": keepalive\n\n"
            time.sleep(1.0)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ failure evidence of local writes (P5.9)

EVIDENCE_GONE = "no evidence for this job, or it is older than 14 days"


def _evidence(request: Request, job_id: str) -> dict:
    from scraper0.services import runners
    p = resolve(request)
    with session_scope() as s:
        _own_job(s, p.tenant_id, job_id)
        ev = s.scalar(select(JobEvent).where(JobEvent.job_id == job_id, JobEvent.type == runners.EVIDENCE_EVENT)
                      .order_by(JobEvent.id.desc()).limit(1))
        created = ev.created_at if ev is not None else None
        data = dict(ev.data or {}) if ev is not None else None
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if data is None or created < now() - scheduler.EVENT_RETENTION:
        raise APIError(404, "not_found", EVIDENCE_GONE)
    return data


@router.get("/jobs/{job_id}/evidence")
def job_evidence(job_id: str, request: Request):
    """The failure evidence of a local write or a dry run: step, code, message, page, quoted text, DOM excerpt, and
    where its screenshot is (tenant members and API keys, as GET /v1/jobs/{id})."""
    d = _evidence(request, job_id)
    shot = d.get("screenshot") if isinstance(d.get("screenshot"), dict) else None
    return {"data": {"step": d.get("step"), "code": d.get("code"), "message": d.get("message"), "url": d.get("url"),
                     "title": d.get("title"), "page_text": d.get("page_text"), "dom_excerpt": d.get("dom_excerpt"),
                     "dom_truncated": bool(d.get("dom_truncated")),
                     "screenshot": None if shot is None else {
                         "mime": shot.get("mime"), "width": shot.get("width"), "height": shot.get("height"),
                         "bytes": shot.get("bytes"), "url": f"/v1/jobs/{job_id}/evidence/screenshot"},
                     "screenshot_omitted": d.get("screenshot_omitted"), "captured_at": d.get("captured_at")}}


@router.get("/jobs/{job_id}/evidence/screenshot")
def job_evidence_screenshot(job_id: str, request: Request):
    d = _evidence(request, job_id)
    shot = d.get("screenshot") if isinstance(d.get("screenshot"), dict) else None
    try:
        raw = base64.b64decode(shot["data_b64"], validate=True) if shot else b""
    except (binascii.Error, ValueError, TypeError):
        raw = b""
    if not raw.startswith(b"\xff\xd8\xff"):
        raise APIError(404, "not_found", "this job's evidence has no screenshot")
    return Response(content=raw, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"})


# ------------------------------------------------------------------ sources

def _source(s, src: Source) -> dict:
    last = s.get(Job, src.last_job_id) if src.last_job_id else None
    if last is not None and last.tenant_id != src.tenant_id:     # joined another tenant's refresh: status only
        last_view = {"id": None, "kind": last.kind, "status": last.status,
                     "finished_at": last.finished_at.isoformat() if last.finished_at else None}
    else:
        last_view = runner.job_public(last, include_result=False) if last else None
    return {"id": src.id, "name": src.name, "site_id": src.site_id, "action": src.action,
            "interval_minutes": src.interval_minutes, "enabled": src.enabled,
            "next_run_at": src.next_run_at.isoformat() if src.next_run_at else None,
            "last_job": last_view, "created_at": src.created_at.isoformat()}


def _check_source(p, body: dict, partial: bool) -> dict:
    from scraper0.services import sites as sites_svc
    out = {}
    if not partial or "name" in body:
        name = str(body.get("name") or "").strip()
        if not name:
            raise APIError(422, "invalid_input", "name is required")
        out["name"] = name[:200]
    if not partial or "site_id" in body or "action" in body:
        site_id, action = str(body.get("site_id") or "").strip(), str(body.get("action") or "fetch_events").strip()
        if not site_id:
            raise APIError(422, "invalid_input", "site_id is required (an onboarded site)")
        with session_scope() as s:
            try:
                a, _v = sites_svc.get_locked(s, site_id, action)
            except sites_svc.SiteError as e:
                raise APIError(e.status, e.code, e.message, e.extra) from None
            if a.mode != "list":
                raise APIError(422, "invalid_input", f"{action} is a {a.mode} action; schedules refresh list actions")
        out["site_id"], out["action"] = site_id, action
    if "interval_minutes" in body or not partial:
        try:
            iv = int(body.get("interval_minutes", 1440))
        except (TypeError, ValueError):
            raise APIError(422, "invalid_input", "interval_minutes must be an integer")
        if iv < scheduler.MIN_INTERVAL:
            raise APIError(422, "invalid_input", f"interval_minutes must be ≥ {scheduler.MIN_INTERVAL}")
        out["interval_minutes"] = iv
    if "enabled" in body:
        out["enabled"] = bool(body["enabled"])
    return out


@router.get("/sources")
def list_sources(request: Request):
    p = resolve(request)
    with session_scope() as s:
        rows = s.scalars(select(Source).where(Source.tenant_id == p.tenant_id).order_by(Source.created_at)).all()
        return {"data": [_source(s, x) for x in rows]}


@router.post("/sources", status_code=201)
def create_source(request: Request, body: dict = Body(...)):
    p = resolve(request)
    require_admin(p, allow_service=True)
    fields = _check_source(p, body, partial=False)
    with session_scope() as s:
        src = Source(tenant_id=p.tenant_id, next_run_at=now(), **fields)
        s.add(src)
        s.flush()
        return {"data": _source(s, src)}


def _own_source(s, p, sid) -> Source:
    src = s.get(Source, sid)
    if src is None or src.tenant_id != p.tenant_id:
        raise APIError(404, "not_found", "source not found")
    return src


@router.patch("/sources/{sid}")
def patch_source(sid: str, request: Request, body: dict = Body(...)):
    p = resolve(request)
    require_admin(p, allow_service=True)
    fields = _check_source(p, body, partial=True)
    with session_scope() as s:
        src = _own_source(s, p, sid)
        for k, v in fields.items():
            setattr(src, k, v)
        return {"data": _source(s, src)}


@router.delete("/sources/{sid}", status_code=204)
def delete_source(sid: str, request: Request):
    p = resolve(request)
    require_admin(p, allow_service=True)
    with session_scope() as s:
        s.delete(_own_source(s, p, sid))
    return Response(status_code=204)


@router.post("/sources/{sid}/run", status_code=202)
def run_source(sid: str, request: Request):
    p = resolve(request)
    with session_scope() as s:
        _own_source(s, p, sid)
    require_admin(p, allow_service=True)
    try:
        job_id = scheduler.run_source(sid, force=True)
    except SiteError as e:
        raise APIError(e.status, e.code, e.message, e.extra) from None
    if job_id is None:
        raise APIError(503, "dispatch_failed", "the refresh could not be started; try again")
    with session_scope() as s:
        j = s.get(Job, job_id)
        if j is None or j.tenant_id != p.tenant_id:
            return {"data": {"id": None, "kind": "site_refresh", "status": j.status if j else "queued"}}
        return {"data": runner.job_public(j)}


# ------------------------------------------------------------------ items + change feed

def _entity_key(tenant_id: str, entity: str | None) -> str | None:
    if not entity:
        return None
    try:
        return entity_svc.resolve(tenant_id, entity).key
    except ValueError as e:
        raise APIError(422, "invalid_entity", str(e))


@router.get("/items")
def items(request: Request, entity: str | None = None, q: str | None = None, site: str | None = None,
          action: str | None = None, sort: str = "last_seen", limit: int = 50, offset: int = 0):
    """Stored items (shared by every tenant), filtered by entity, site, action or text."""
    p = resolve(request)
    if sort not in item_svc.SORTS:
        raise APIError(422, "invalid_input", f"sort must be one of {', '.join(item_svc.SORTS)}")
    rows, total = item_svc.list_items(_entity_key(p.tenant_id, entity), q,
                                      max(1, min(limit, 500)), max(0, offset), site_id=site or None,
                                      action=action or None, sort=sort)
    return {"data": rows, "total": total}


@router.get("/items/sites")
def item_sites(request: Request):
    """Sites holding items, with counts (for filters)."""
    resolve(request)
    return {"data": item_svc.site_filter_options()}


@router.get("/items/changes")
def item_changes(request: Request, entity: str | None = None, cursor: int = 0, limit: int = 500):
    p = resolve(request)
    rows, nxt, more = item_svc.changes(_entity_key(p.tenant_id, entity), max(0, cursor),
                                       max(1, min(limit, 2000)))
    return {"data": rows, "next_cursor": nxt, "has_more": more}
