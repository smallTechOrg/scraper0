"""Sources = a tenant's schedules on onboarded site actions → site refreshes. `tick()` is called by Cloud Scheduler
(POST /internal/tick) or, locally, by a thread."""
from __future__ import annotations

import threading
from datetime import timedelta

import structlog
from sqlalchemy import or_, select

from scraper0.db.models import Source, Tenant, now
from scraper0.db.session import session_scope
from scraper0.jobs import runner

log = structlog.get_logger(__name__)
MIN_INTERVAL = 15


def run_source(source_id: str, force: bool = False) -> str | None:
    """Refresh the source's site action now (joins a running refresh). → job id, or None when nothing ran
    (e.g. a broken action inside its hourly retry limit). The next run is scheduled either way."""
    from scraper0.services import site_calls
    with session_scope() as s:
        src = s.get(Source, source_id)
        tenant_id, site_id, action, interval = src.tenant_id, src.site_id, src.action, src.interval_minutes
        src.next_run_at = now() + timedelta(minutes=max(interval, MIN_INTERVAL))
        trigger = {"by": "schedule", "via": "scheduler", "source": src.name, "source_id": source_id}
    job_id = site_calls.refresh_now(tenant_id, site_id, action, force=force, trigger=trigger)
    if job_id:
        with session_scope() as s:
            s.get(Source, source_id).last_job_id = job_id
    return job_id


EVENT_RETENTION = timedelta(days=14)


def purge_old_events() -> int:
    """Progress events are only for live viewing; keep two weeks."""
    from sqlalchemy import delete

    from scraper0.db.models import JobEvent
    with session_scope() as s:
        return s.execute(delete(JobEvent).where(JobEvent.created_at < now() - EVENT_RETENTION)).rowcount


def tick() -> dict:
    from scraper0.services import runners
    try:   # local jobs whose caller went away: unclaimed past the deadline, or claimed with no heartbeat
        swept = runners.sweep()
    except Exception as e:
        swept = {"unclaimed_failed": 0, "lost_failed": 0}
        log.warning("runner_sweep_failed", error=str(e))
    stale = runner.fail_stale_jobs()
    try:
        purged = purge_old_events()
    except Exception as e:
        purged = 0
        log.warning("purge_failed", error=str(e))
    with session_scope() as s:
        due = s.scalars(select(Source.id).join(Tenant, Tenant.id == Source.tenant_id).where(
            Source.enabled.is_(True), Tenant.status == "active",
            or_(Source.next_run_at.is_(None), Source.next_run_at <= now()))).all()
    started = []
    for sid in due:
        try:
            job_id = run_source(sid)
            if job_id:
                started.append(job_id)
        except Exception as e:
            log.warning("source_run_failed", source_id=sid, error=str(e))
    if due or stale or any(swept.values()):
        log.info("tick", due=len(due), started=len(started), stale_failed=stale, **swept)
    return {"due": len(due), "started": started, "stale_failed": stale, "events_purged": purged, "runners": swept}


_stop = threading.Event()


def start_local_scheduler(interval_s: int = 60) -> threading.Thread:
    def loop():
        while not _stop.wait(interval_s):
            try:
                tick()
            except Exception:
                log.exception("tick_failed")
    t = threading.Thread(target=loop, name="scheduler", daemon=True)
    t.start()
    return t


def stop_local_scheduler():
    _stop.set()
