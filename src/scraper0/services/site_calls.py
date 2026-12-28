"""v2 calls: read (list with freshness + shared store + per-tenant AI filter; lookup) and idempotent writes.

Request-side only: jobs do the scraping (services/site_runs.py). No DB session is held while waiting or
while calling the AI.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from datetime import date, datetime, timedelta, timezone

import structlog
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from scraper0.core.dates import IST
from scraper0.core.signed_urls import expires_at, expires_at_iso
from scraper0.db.models import ActionVersion, AIVerdict, Item, Job, SiteAction, WriteRecord, new_id, now
from scraper0.db.session import session_scope
from scraper0.jobs import runner
from scraper0.services import sites as sites_svc
from scraper0.services.sites import SiteError

log = structlog.get_logger(__name__)

DEFAULT_FRESHNESS_H = 48
DEFAULT_READ_TIMEOUT_S = 60
MAX_READ_TIMEOUT_S = 300
DEFAULT_WRITE_TIMEOUT_S = 300
MAX_WRITE_TIMEOUT_S = 600
BROKEN_RETRY = timedelta(hours=1)    # a broken action re-tries its refresh at most this often
QUEUED_TOO_LONG = timedelta(minutes=15)   # a refresh still queued after this was lost (never dispatched)
# Stored items keep the site's image links, and signed ones (Airtable, S3…) expire within hours. A read whose
# items' images expire within IMAGE_EXPIRY_MARGIN rescrapes first, as if the data were stale, so callers get
# links they can still copy. MIN_IMAGE_RESCRAPE stops a loop on sites whose links outlive a scrape by less.
IMAGE_EXPIRY_MARGIN = timedelta(minutes=10)
MIN_IMAGE_RESCRAPE = timedelta(minutes=10)
AI_BATCH = 8
PROMPT_VERSION = 1
MAX_CATEGORIES = 100


def _aware(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


def _iso(d: datetime | None) -> str | None:
    d = _aware(d)
    return d.isoformat() if d else None


def today_ist() -> date:
    return datetime.now(IST).date()


def _num(v, name: str, default: float, lo: float, hi: float | None = None) -> float:
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise SiteError(422, "invalid_input", f"{name} must be a number")
    if v < lo or (hi is not None and v > hi):
        raise SiteError(422, "invalid_input", f"{name} must be between {lo:g} and {hi:g}" if hi is not None
                        else f"{name} must be ≥ {lo:g}")
    return float(v)


# ------------------------------------------------------------------ options

def parse_options(o) -> dict:
    if o is None:
        o = {}
    if not isinstance(o, dict):
        raise SiteError(422, "invalid_input", "options must be an object")
    out = {}
    for k in ("event_filter", "category_filter"):
        v = o.get(k) or ""
        if not isinstance(v, str):
            raise SiteError(422, "invalid_input", f"options.{k} must be a string")
        out[k] = v.strip()[:2000]
    cats = o.get("categories") or []
    if not isinstance(cats, list) or not all(isinstance(c, str) and c.strip() for c in cats) or len(cats) > MAX_CATEGORIES:
        raise SiteError(422, "invalid_input", f"options.categories must be a list of at most {MAX_CATEGORIES} strings")
    out["categories"] = list(dict.fromkeys(c.strip()[:100] for c in cats))
    inc = o.get("include_online", False)
    if not isinstance(inc, bool):
        raise SiteError(422, "invalid_input", "options.include_online must be true or false")
    out["include_online"] = inc
    frm = o.get("from")
    if frm is None:
        out["from"] = today_ist()
    else:
        try:
            if not isinstance(frm, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", frm):
                raise ValueError
            out["from"] = date.fromisoformat(frm)
        except ValueError:
            raise SiteError(422, "invalid_input", "options.from must be a date (YYYY-MM-DD)") from None
    return out


def options_hash(o: dict) -> str:
    basis = {"v": PROMPT_VERSION, "event_filter": o["event_filter"], "category_filter": o["category_filter"],
             "categories": o["categories"]}
    return hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()


# ------------------------------------------------------------------ refresh: start or join (one per site+action)

def images_expiring(s, site_id: str, name: str, seq: int) -> bool:
    """Does any item of the last scrape carry an image link that expires within IMAGE_EXPIRY_MARGIN?"""
    if not seq:
        return False
    soon = now() + IMAGE_EXPIRY_MARGIN
    for data in s.scalars(select(Item.data).where(Item.site_id == site_id, Item.action == name,
                                                   Item.seen_seq == seq)):
        exp = image_expiry(data)
        if exp is not None and exp <= soon:
            return True
    return False


def image_expiry(data: dict | None) -> datetime | None:
    """From the stored field, or read off the link itself (items stored before the field existed)."""
    data = data or {}
    return _aware(_parse_iso(data.get("image_expires_at"))) or expires_at(data.get("image"))


def _parse_iso(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
    except ValueError:
        return None


def ensure_refresh(site_id: str, name: str, tenant_id: str, version: int, freshness_h: float,
                   force: bool = False, trigger: dict | None = None) -> str | None:
    """→ id of the refresh job to wait for (started now or already running), or None when the data is fresh.
    Fresh means scraped within freshness_h *and* no stored image link about to expire."""
    cutoff = now() - timedelta(hours=freshness_h)
    start = None
    with session_scope() as s:
        a = sites_svc.get_action(s, site_id, name)
        scraped = _aware(a.last_scraped_at)
        if scraped is not None and scraped >= cutoff:
            if scraped > now() - MIN_IMAGE_RESCRAPE or not images_expiring(s, site_id, name, a.scrape_seq or 0):
                return None
            log.info("rescrape_for_expiring_images", site_id=site_id, action=name)
        if a.refresh_job_id:
            j = s.get(Job, a.refresh_job_id)
            if j is not None and j.status == "queued" and _aware(j.created_at) < now() - QUEUED_TOO_LONG:
                j.status, j.error, j.finished_at = "failed", "never started (dispatch lost)", now()
            if j is not None and j.status not in runner.TERMINAL:
                return j.id                                     # join the running refresh
            s.execute(update(SiteAction).where(SiteAction.id == a.id, SiteAction.refresh_job_id == a.refresh_job_id)
                      .values(refresh_job_id=None))             # left over by a crashed worker
        if (not force and a.status == "broken" and a.last_failure_at
                and _aware(a.last_failure_at) > now() - BROKEN_RETRY):
            return None
        jid = new_id()
        claimed = s.execute(update(SiteAction).where(SiteAction.id == a.id, SiteAction.refresh_job_id.is_(None))
                            .values(refresh_job_id=jid)).rowcount
        if claimed:
            runner.add_job(s, tenant_id, "site_refresh", {"site_id": site_id, "action": name, "version": version,
                                                          **({"trigger": trigger} if trigger else {})}, job_id=jid)
            start = jid
        else:
            s.expire_all()
            other = s.scalar(select(SiteAction.refresh_job_id).where(SiteAction.id == a.id))
            return other
    try:
        runner.dispatch(start)
    except Exception as e:          # e.g. Cloud Tasks unreachable: don't leave a claim nobody will run
        log.warning("refresh_dispatch_failed", site_id=site_id, action=name, error=str(e)[:200])
        with session_scope() as s:
            s.execute(update(Job).where(Job.id == start, Job.status == "queued").values(
                status="failed", error=f"dispatch failed: {str(e)[:200]}", finished_at=now()))
            s.execute(update(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name,
                                               SiteAction.refresh_job_id == start).values(refresh_job_id=None))
        return None
    return start


def refresh_now(tenant_id: str, site_id: str, name: str, force: bool = True, trigger: dict | None = None) -> str | None:
    """Refresh a locked list action now, ignoring freshness (dashboard "Refresh now", scheduled sources).
    Joins a refresh that is already running. `force=False` (schedules) keeps a broken action's hourly retry
    limit. → the job id, or None when nothing was started."""
    with session_scope() as s:
        a, v = sites_svc.get_locked(s, site_id, name)
        if a.mode != "list":
            raise SiteError(422, "invalid_input", f"{name} is a {a.mode} action; only list actions refresh")
        version = v.version
    return ensure_refresh(site_id, name, tenant_id, version, 0, force=force, trigger=trigger)


def wait_job(job_id: str, timeout_s: float) -> str | None:
    """Poll until the job ends or the timeout passes → its final status, or None if still running."""
    deadline = time.monotonic() + timeout_s
    delay = 0.05
    while True:
        with session_scope() as s:
            st = s.scalar(select(Job.status).where(Job.id == job_id))
        if st is None or st in runner.TERMINAL:
            return st or "failed"
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        time.sleep(min(delay, left))
        delay = min(delay * 1.5, 1.0)


# ------------------------------------------------------------------ AI filter + categories (cached per tenant)

_PROMPT = """You review events scraped from a website for one client. Decide for each event whether it matches the
client's relevance filter{cat_task}.
Relevance filter: {event_filter}
Additional context: {category_filter}
{categories}Respond ONLY with a JSON array, one object per event: [{{"index": 0, "select": true{cat_field}}}]
Events:
{listing}"""


def _prompt(o: dict, batch: list[dict]) -> str:
    cats = o["categories"]
    listing = "\n".join(
        f"[{j}] {d.get('name') or ''} | {d.get('organisation') or ''} | {d.get('address') or ''} | "
        f"{d.get('start_time') or ''} | {(d.get('description') or '')[:300]}" for j, d in enumerate(batch))
    return _PROMPT.format(
        cat_task=", and pick exactly one category from the client's list" if cats else "",
        event_filter=o["event_filter"] or "(none: select every event)",
        category_filter=o["category_filter"] or "(none)",
        categories=f"Categories (pick exactly one, verbatim): {', '.join(cats)}\n" if cats else "",
        cat_field=', "category": "<one of the categories>"' if cats else "",
        listing=listing)


def _loads(text: str):
    t = text.strip().strip("`")
    t = re.sub(r"^json\s*", "", t)
    m = re.search(r"\[.*\]", t, re.S)
    return json.loads(m.group(0) if m else t)


def _truthy(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "1")
    return bool(v)


def _pick_category(v, cats: list[str]) -> str | None:
    if not cats:
        return None
    if isinstance(v, str):
        exact = next((c for c in cats if c == v.strip()), None) or \
            next((c for c in cats if c.lower() == v.strip().lower()), None)
        if exact:
            return exact
    return next((c for c in cats if c.upper() == "OTHER"), cats[-1])


def ai_verdicts(tenant_id: str, rows: list[dict], o: dict) -> tuple[dict[str, tuple[bool, str | None]], str | None]:
    """rows = [{id, content_hash, data}] → ({item id: (selected, category)}, ai_error)."""
    from scraper0.core.llm import LLMError
    from scraper0.services.ai import AIClient, BudgetExceeded, NoProvider
    if not (o["event_filter"] or o["category_filter"] or o["categories"]):
        return {r["id"]: (True, None) for r in rows}, None
    oh = options_hash(o)
    out: dict[str, tuple[bool, str | None]] = {}
    with session_scope() as s:
        ids = [r["id"] for r in rows]
        cached = {}
        for i in range(0, len(ids), 500):
            for v in s.scalars(select(AIVerdict).where(AIVerdict.tenant_id == tenant_id, AIVerdict.options_hash == oh,
                                                       AIVerdict.item_id.in_(ids[i:i + 500]))):
                cached[(v.item_id, v.content_hash)] = (v.selected, v.category)
    todo = []
    for r in rows:
        hit = cached.get((r["id"], r["content_hash"]))
        if hit is not None:
            out[r["id"]] = hit
        else:
            todo.append(r)
    error = None
    client = AIClient(tenant_id)
    filtering = bool(o["event_filter"] or o["category_filter"])
    for n in range(0, len(todo), AI_BATCH):
        batch = todo[n:n + AI_BATCH]
        try:
            res = _loads(client.text(_prompt(o, [r["data"] for r in batch]), purpose="filter"))
            if not isinstance(res, list):
                raise ValueError("AI answer is not a JSON array")
            by_index = {}
            for v in res:
                if isinstance(v, dict) and str(v.get("index", "")).strip().isdigit():
                    by_index[int(str(v["index"]).strip())] = v
        except (NoProvider, BudgetExceeded) as e:      # nothing more will work this request
            error = str(e)
            for r in todo[n:]:
                out[r["id"]] = (True, None)
            break
        except (LLMError, ValueError, Exception) as e:
            error = f"AI filter failed: {str(e)[:300]}"
            for r in batch:
                out[r["id"]] = (True, None)
            continue
        fresh = []
        for j, r in enumerate(batch):
            v = by_index.get(j)
            if v is None:
                error = error or "AI returned no verdict for some items"
                out[r["id"]] = (True, None)
                continue
            verdict = (_truthy(v.get("select", True)) if filtering else True, _pick_category(v.get("category"), o["categories"]))
            out[r["id"]] = verdict
            fresh.append(AIVerdict(tenant_id=tenant_id, item_id=r["id"], content_hash=r["content_hash"],
                                   options_hash=oh, selected=verdict[0], category=verdict[1]))
        if fresh:
            try:
                with session_scope() as s:
                    for f in fresh:
                        s.merge(f)
            except IntegrityError:                     # a concurrent read cached the same verdicts first
                pass
    return out, error


# ------------------------------------------------------------------ read: list

def _starts_on_or_after(d: dict, day: date) -> bool:
    st = d.get("start_time")
    if not st:
        return False
    try:
        t = datetime.fromisoformat(str(st).replace("Z", "+00:00"))
    except ValueError:
        return False
    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return t.astimezone(IST).date() >= day


def read_list(tenant_id: str, site_id: str, name: str, body: dict, trigger: dict | None = None) -> dict:
    o = parse_options(body.get("options"))
    freshness = _num(body.get("freshness_hours"), "freshness_hours", DEFAULT_FRESHNESS_H, 0)
    timeout = _num(body.get("timeout_s"), "timeout_s", DEFAULT_READ_TIMEOUT_S, 0, MAX_READ_TIMEOUT_S)
    with session_scope() as s:
        a, v = sites_svc.get_locked(s, site_id, name)
        if a.mode != "list":
            raise SiteError(422, "invalid_input", f"{name} is a {a.mode} action: "
                            + ("send input" if a.mode == "lookup" else f"POST …/{name}/write"))
        version = v.version
    job_id = ensure_refresh(site_id, name, tenant_id, version, freshness, trigger=trigger)
    complete = True
    if job_id:
        complete = wait_job(job_id, timeout) is not None
    with session_scope() as s:
        a = sites_svc.get_action(s, site_id, name)
        seq, health, scraped_at = a.scrape_seq or 0, "broken" if a.status == "broken" else "ok", _iso(a.last_scraped_at)
        rows = [] if seq == 0 else [
            {"id": i.id, "updated_at": _iso(i.updated_at), "content_hash": i.content_hash, "data": dict(i.data)}
            for i in s.scalars(select(Item).where(Item.site_id == site_id, Item.action == name,
                                                  Item.seen_seq == seq))]
    rows = [r for r in rows if _starts_on_or_after(r["data"], o["from"])
            and (o["include_online"] or not r["data"].get("is_online"))]
    rows.sort(key=lambda r: (r["data"].get("start_time") or "9999", r["data"].get("name") or "", r["id"]))
    verdicts, ai_error = ai_verdicts(tenant_id, rows, o)
    items = []
    for r in rows:
        sel, cat = verdicts.get(r["id"], (True, None))
        if sel:
            data = {**r["data"], "category": cat}
            if "image_expires_at" not in data:
                data["image_expires_at"] = expires_at_iso(data.get("image"))
            items.append({"id": r["id"], "updated_at": r["updated_at"], "data": data})
    out = {"site_id": site_id, "action": name, "version": version, "items": items, "complete": complete,
           "scraped_at": scraped_at, "refresh_job_id": job_id, "health": health}
    if ai_error:
        out["ai_error"] = ai_error
    return out


# ------------------------------------------------------------------ read: lookup (input → output)

def _check_plan_input(plan: dict, inp: dict, auth: dict | None) -> None:
    from scraper0.core import action_plans
    from scraper0.core.plans import PlanError
    try:
        action_plans.check_inputs(plan, inp, auth)
    except PlanError as e:
        raise SiteError(422, "invalid_input", str(e)) from None


def _checked_key(idem_key: str | None) -> str | None:
    """An Idempotency-Key header → the key, or None when none was sent."""
    if idem_key is None:
        return None
    idem_key = idem_key.strip()
    if not idem_key or len(idem_key) > 200 or not sites_svc._encodable(idem_key):
        raise SiteError(422, "invalid_input", "Idempotency-Key must be 1–200 characters")
    return idem_key


def read_lookup(tenant_id: str, site_id: str, name: str, body: dict, caller_email: str | None = None,
                trigger: dict | None = None, idem_key: str | None = None) -> tuple[int, dict]:
    """A lookup read. `caller_email` is the signed-in person of a dashboard call (None for an API key): the default
    `run_as` of a local action. On a cloud action `run_as` and `idem_key` are ignored: only their shape is checked.
    `trigger` is what started the call (recorded on a cloud job; see services/monitoring.py)."""
    idem_key = _checked_key(idem_key)
    timeout = _num(body.get("timeout_s"), "timeout_s", DEFAULT_READ_TIMEOUT_S, 0, MAX_READ_TIMEOUT_S)
    inp, auth = body.get("input"), body.get("auth")
    if not isinstance(inp, dict):
        raise SiteError(422, "invalid_input", "input must be an object")
    if auth is not None and not isinstance(auth, dict):
        raise SiteError(422, "invalid_input", "auth must be an object")
    run_as = body.get("run_as")
    if run_as is not None and not isinstance(run_as, str):
        raise SiteError(422, "invalid_input", "run_as must be a string: the sign-in email of the person to run as")
    with session_scope() as s:
        a, v = sites_svc.get_locked(s, site_id, name)
        if a.mode != "lookup":
            raise SiteError(422, "invalid_input", f"{name} is not a lookup action")
        version, conn, conn_action = v.version, a.connector, a.connector_action
        plan = (v.implementation_snapshot or {}).get("plan") if a.implementation == "plan" else None
        local = (a.run_on or "cloud") == "local"
        implementation, snapshot = a.implementation, dict(v.implementation_snapshot or {})
        base_url = sites_svc.get_site(s, site_id).base_url
    if local:                              # the browser work happens on a person's local runner
        return _read_local(tenant_id, site_id, base_url, name, version, implementation, snapshot, inp, auth, run_as,
                           caller_email, timeout, idem_key)
    if plan is not None:                   # an action plan: checked before anything touches the site
        _check_plan_input(plan, inp, auth)
        job = {"site_id": site_id, "action": name, "version": version, "data": inp}
        kind = "site_lookup"
    else:
        job = {"connector": conn, "action": conn_action, "data": inp, "site_id": site_id, "site_action": name}
        kind = "connector"
    if auth:
        job["auth"] = auth
    if trigger:
        job["trigger"] = trigger
    job_id = runner.submit(tenant_id, kind, job)
    runner.dispatch(job_id)
    st = wait_job(job_id, timeout)
    if st is None:
        return 202, {"job_id": job_id}
    with session_scope() as s:
        j = s.get(Job, job_id)
        if j.status != "succeeded":
            raise SiteError(422, "action_failed", j.error or "the action failed")
        return 200, {"site_id": site_id, "action": name, "version": version, "output": (j.result or {}).get("data")}


# ------------------------------------------------------------------ read: lookup on a local runner

def _local_url(site_id: str, base_url: str, inp: dict) -> str:
    """input.url of a render action → its canonical form, checked to be an http(s) page of the action's own site
    (`sites.same_site_url`: strict syntax, at most 8192 characters of valid text, host, scheme and port compared
    with the site's base_url; https is accepted for an http site, never the reverse). This is the only thing
    that keeps a caller from opening other sites in a person's signed-in browser. No DNS here: the runner applies
    the SSRF guard with its own DNS (spec/local-runner.md "SSRF")."""
    url = inp.get("url")
    if not isinstance(url, str) or not url:
        raise SiteError(422, "invalid_input", "input.url is required: a page on this site")
    try:
        sites_svc.strict_url(base_url)
    except ValueError:
        raise SiteError(422, "invalid_input", f"site {site_id!r} has an address a local runner cannot open "
                                              f"({base_url})") from None
    try:
        return sites_svc.same_site_url(url, base_url)
    except ValueError as e:
        raise SiteError(422, "invalid_input", f"input.url must be an http(s) page on this site ({base_url}): {e}") \
            from None


def _run_timeout(plan: dict, default: int) -> int:
    """A plan's run_timeout_s (P3.4) → the job's options.timeout_s; the default when it has none."""
    from scraper0.services import runners
    v = plan.get("run_timeout_s")
    if isinstance(v, bool) or not isinstance(v, int):
        return default
    return max(runners.MIN_RUN_TIMEOUT_S, min(v, runners.MAX_RUN_TIMEOUT_S))


def _local_plan(site_id: str, base_url: str, name: str, version: int, snapshot: dict, inp: dict) -> tuple[dict, dict]:
    """A locked lookup plan called on a local runner → (the normalised input, the job's "local" block, with
    `plan_level`, `options.timeout_s` from the plan's run_timeout_s and `page_loads`: the run's upper bound of page
    loads, reserved at submit and replaced by `budget`). Checked in the order of spec/local-runner.md P2.2, before
    anything is queued: the plan can run locally (else 422 action_failed, reason plan_not_local: a version locked
    before the rule existed), the input passes the plan's inputs, and every goto URL the server can work out from
    the input is a page of the site."""
    from scraper0.core import action_plans
    from scraper0.core.plans import PlanError
    from scraper0.services import runners
    plan = snapshot.get("plan")
    problem = action_plans.local_problem(plan) if isinstance(plan, dict) else "the version holds no plan"
    if problem:
        raise SiteError(422, "action_failed", f"version {version} of {name} cannot run on a local runner ({problem}): "
                                              "lock a version that can", reason="plan_not_local")
    try:
        data, _ = action_plans.check_inputs(plan, inp, None)
    except PlanError as e:
        raise SiteError(422, "invalid_input", str(e)) from None
    try:
        sites_svc.strict_url(base_url)
    except ValueError:
        raise SiteError(422, "invalid_input", f"site {site_id!r} has an address a local runner cannot open "
                                              f"({base_url})") from None
    try:
        urls = action_plans.static_goto_urls(plan, data, {"base_url": base_url})
    except PlanError as e:
        raise SiteError(422, "invalid_input", str(e)) from None
    for url in urls:
        try:
            sites_svc.same_site_url(url, base_url)
        except ValueError:
            raise SiteError(422, "invalid_input", f"the input makes the plan open a page outside {base_url}") from None
    try:
        n = action_plans.nav_upper_bound(plan, data, {"base_url": base_url})
    except PlanError as e:
        raise SiteError(422, "invalid_input", str(e)) from None
    n = n if isinstance(n, int) and not isinstance(n, bool) and n >= 1 else 1
    return data, {"type": "plan", "options": {"timeout_s": _run_timeout(plan, runners.LOCAL_PLAN_TIMEOUT_S)},
                  "base_url": base_url, "plan_level": action_plans.plan_level(plan), "page_loads": n}


def _local_render(site_id: str, base_url: str, name: str, version: int, snapshot: dict,
                  inp: dict) -> tuple[dict, dict]:
    """A locked render action → ({"url": canonical URL}, the job's "local" block). Refused on a site that has a
    sign-in (A39): it would return the signed-in page whole."""
    with session_scope() as s:
        signed_in = sites_svc.has_sign_in(s, site_id)
    if signed_in:
        raise SiteError(422, "action_failed", f"{site_id} has a sign-in: a render action cannot run on it, because it "
                                              "would return the signed-in page whole (use a plan action)",
                        reason="signed_in_site")
    url = _local_url(site_id, base_url, inp)
    try:
        options = sites_svc.render_options(snapshot.get("render"))
    except SiteError as e:                 # never a silent fall-back to defaults: the locked version is wrong
        raise SiteError(422, "action_failed", f"version {version} of {name} has invalid render options "
                                              f"({e.message}): lock a corrected version",
                        reason="invalid_render_options") from None
    return {"url": url}, {"type": "render", "options": options}


def _read_job(tenant_id: str, idem_hash: str) -> dict | None:
    """The job a local read with this key queued before, or None."""
    with session_scope() as s:
        j = s.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idem_hash == idem_hash))
        return None if j is None else {"id": j.id, "input": dict(j.input or {})}


def _read_again(tenant_id: str, idem_hash: str, email: str, version: int, data: dict) -> dict | None:
    """The job of an earlier call with the same Idempotency-Key, or None. A key names one call: sent with another
    person or input it is refused, so that nobody gets the answer to a different question. (Inputs are compared
    within one version of the action: a new version may fill in other defaults.)"""
    job = _read_job(tenant_id, idem_hash)
    if job is None:
        return None
    was = job["input"]
    if str(was.get("run_as") or "").lower() != email or (was.get("version") == version and was.get("data") != data):
        raise SiteError(422, "invalid_input", "this Idempotency-Key was already used for a call with another run_as or "
                                              "input: send a new key", job_id=job["id"])
    return job


def _read_local(tenant_id: str, site_id: str, base_url: str, name: str, version: int, implementation: str,
                snapshot: dict,
                inp: dict, auth: dict | None, run_as: str | None, caller_email: str | None,
                timeout: float, idem_key: str | None = None) -> tuple[int, dict]:
    """Queue the lookup for the named person's runner and wait for it. Everything is checked before anything is
    queued, in this order: the call (auth refused), the action's own checks (plan or render), a job already queued
    with this Idempotency-Key (answered as it stands: no runner, no pacing, no second job), run_as → a paired,
    online runner (404 runner_not_found | 503 runner_offline), then pacing (429 runner_rate_limited). A missing or
    offline runner, or a caller going too fast, is refused at once with no job (fail fast), and leaves the key free."""
    from scraper0.services import pacing
    from scraper0.services import runners      # runners imports services.sites: never import it at module top there
    if auth is not None:                       # even an empty one: credentials are never sent to a runner (A28)
        raise SiteError(422, "invalid_input", "a local action takes no auth: the runner uses its own browser profile")
    if implementation == "plan":
        data, local = _local_plan(site_id, base_url, name, version, snapshot, inp)
    elif implementation == "render":
        data, local = _local_render(site_id, base_url, name, version, snapshot, inp)
    else:
        raise SiteError(422, "invalid_input", f"{name} cannot run on a local runner: only lookup plans and render "
                                              "actions can")
    if isinstance(run_as, str) and (len(run_as) > runners.MAX_EMAIL_CHARS or not sites_svc._encodable(run_as)):
        raise SiteError(422, "invalid_input", f"run_as must be a sign-in email: valid text of at most "
                                              f"{runners.MAX_EMAIL_CHARS} characters")
    email = (run_as or "").strip().lower() or (caller_email or "").strip().lower()
    if not email:
        raise SiteError(422, "invalid_input", "run_as is required for a local action: the sign-in email of the "
                                              "person whose local runner runs it")
    idem_hash = None
    if idem_key is not None:
        idem_hash = hashlib.sha256(f"{site_id}|{name}|{idem_key}".encode()).hexdigest()
        prior = _read_again(tenant_id, idem_hash, email, version, data)
        if prior is not None:
            return _follow_local(site_id, name, prior["id"], timeout, replayed=True)
    account = runners.resolve_account(tenant_id, email)       # 404 runner_not_found | 503 runner_offline; no job
    with session_scope() as s:
        limits = pacing.effective(sites_svc.get_site(s, site_id))
    n = local.pop("page_loads", 1)       # a render is one page load
    # 429 runner_rate_limited (cooldown | page_loads | daily | interval); no job
    try:
        budget = pacing.reserve(account["user_id"], site_id, limits, page_loads=n)
    except SiteError as e:
        # the same call sent twice at once: the other one reserved first and is queuing its job right now
        if idem_hash is None or e.extra.get("limit") != "interval":
            raise
        deadline = time.monotonic() + CONCURRENT_WAIT_S
        while (prior := _read_again(tenant_id, idem_hash, email, version, data)) is None:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
        return _follow_local(site_id, name, prior["id"], timeout, replayed=True)
    # the budget the runner enforces and the server settles. A render job carries it only while queued, so that one
    # never claimed (runner_offline at its deadline, cancelled while queued) gets its page load back; the claim
    # takes it off (the runner is handed the Phase 2 render job, and a claimed render stays charged its one load)
    local["budget"] = budget
    job = {"site_id": site_id, "action": name, "version": version, "data": data, "run_as": account["email"],
           "local": local}
    try:
        job_id = runners.submit_local(tenant_id, account["user_id"], "site_lookup", job, idem_hash)   # never dispatched
    except Exception as e:
        with session_scope() as s:         # nothing was queued: the reserved page loads go back
            pacing.settle(s, account["user_id"], site_id, budget, 0)
        prior = (_read_again(tenant_id, idem_hash, email, version, data)
                 if idem_hash is not None and isinstance(e, IntegrityError) else None)
        if prior is None:
            raise
        return _follow_local(site_id, name, prior["id"], timeout, replayed=True)      # the same call got there first
    return _follow_local(site_id, name, job_id, timeout, replayed=None if idem_hash is None else False)


def _follow_local(site_id: str, name: str, job_id: str, timeout: float, replayed: bool | None) -> tuple[int, dict]:
    """Wait for a local read's job → its /v2 answer, or 202 when it is still running at the timeout. `replayed` (a
    call sent with an Idempotency-Key) says whether an earlier call queued the job."""
    from scraper0.services import runners
    mark = {} if replayed is None else {"replayed": replayed}
    st = runners.wait_local(job_id, timeout)        # timeout_s 0: one check of the deadlines, then 202 (P3.7)
    if st is None:
        return 202, {"job_id": job_id, **mark}
    with session_scope() as s:
        j = s.get(Job, job_id)
        status, code, error = (j.status, j.error_code, j.error) if j is not None else ("failed", None, None)
        result, call = ((j.result or {}), dict(j.input or {})) if j is not None else ({}, {})
    status, out = _local_answer(site_id, name, call.get("version"), job_id, call.get("run_as"), status, code, error, result)
    return status, {**out, **mark}


_NO_CAPTURE = object()


def _local_answer(site_id: str, name: str, version: int, job_id: str, run_as: str, status: str, code: str | None,
                  error: str | None, result: dict, capture=_NO_CAPTURE) -> tuple[int, dict]:
    """A finished local job → the /v2 answer (P3.5, P3.11): 200 with `usage`; 503 for the runner, its sign-in and
    the site's safety pages, with `safety` (and its `retry_after_s`), `partial` and `usage`; 429 page_loads for a
    run stopped by its page budget; 422 action_failed otherwise, with `partial` when one is stored."""
    from scraper0.services import pacing, runners
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else None
    if status == "succeeded":
        out = {"site_id": site_id, "action": name, "version": version, "output": result.get("data"),
               "job_id": job_id, "run_as": run_as}
        if usage is not None:              # the runner reported its usage (an agent from Phase 3 on)
            out["usage"] = usage
        calls = (result.get("plan_run") or {}).get("calls") if isinstance(result.get("plan_run"), dict) else None
        if calls:                          # only when the plan declares capture and some calls were kept
            out["calls"] = calls
        return 200, out
    partial = result.get("partial") if isinstance(result.get("partial"), dict) else None
    extras: dict = {"job_id": job_id, "partial": partial, "usage": usage}
    if capture is not _NO_CAPTURE:             # a local write or a dry run: every error body carries it (P5.5)
        extras["capture"] = capture
    if code in runners.UNAVAILABLE_503:                       # the runner, its sign-in or a safety page: 503
        safety = result.get("safety") if isinstance(result.get("safety"), dict) else None
        message = error or runners.MESSAGES.get(code) or "the local runner is unavailable"
        if safety is not None:
            safety = dict(safety)
            until = _parse_iso(safety.get("cooldown_until"))
            left = math.ceil((_aware(until) - now()).total_seconds()) if until is not None else 0
            safety["retry_after_s"] = left if left > 0 else None
            if left > 0:                   # the server appends the pause (P3.5)
                message = f"{message.rstrip()} ({pacing.paused_text(site_id, _aware(until))})"
        extras["safety"] = safety
        raise SiteError(503, code, message, **extras)
    if code == "page_budget":                                 # the run reached its page budget (P3.5)
        raise SiteError(429, "runner_rate_limited", error or "the call reached its page budget",
                        limit="page_loads", **extras)
    raise SiteError(422, "action_failed", error or "the action failed", reason=code or status, **extras)


# ------------------------------------------------------------------ write (idempotent)

def default_key(tenant_id: str, site_id: str, name: str, inp: dict) -> str:
    canon = json.dumps(inp, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{tenant_id}|{site_id}|{name}|{canon}".encode()).hexdigest()


def _reconcile(s, rec: WriteRecord) -> None:
    """A record still 'running' whose job is gone or ended without finalising (worker crash)."""
    if rec.status != "running" or not rec.job_id:
        return
    j = s.get(Job, rec.job_id)
    if j is not None and j.status not in runner.TERMINAL:
        return
    if j is not None and j.status == "succeeded":
        rec.status, rec.output = "succeeded", (j.result or {}).get("data")
    else:
        rec.status = "outcome_unknown" if rec.submit_started else "failed"
        rec.error = (j.error if j else None) or "the write job ended without a result"
    rec.updated_at = now()


def _snap(rec: WriteRecord) -> dict:
    return {"status": rec.status, "output": rec.output, "idem_key": rec.idem_key, "job_id": rec.job_id,
            "error": rec.error}


def _answer(rec: dict, replayed: bool) -> tuple[int, dict]:
    """Called after the session closed (raising inside it would roll back the reconcile)."""
    if rec["status"] == "succeeded":
        return 200, {"status": "succeeded", "output": rec["output"], "idempotency_key": rec["idem_key"],
                     "job_id": rec["job_id"], "replayed": replayed}
    if rec["status"] == "running":
        return 202, {"status": "running", "idempotency_key": rec["idem_key"], "job_id": rec["job_id"],
                     "replayed": replayed}
    if rec["status"] == "outcome_unknown":
        raise SiteError(409, "outcome_unknown", (rec["error"] or "the write may have been submitted")
                        + " — check the site; retry only with force: true or a new Idempotency-Key",
                        job_id=rec["job_id"])
    raise SiteError(422, "action_failed", rec["error"] or "the write failed")


def write(tenant_id: str, site_id: str, name: str, body: dict, idem_key: str | None,
          caller_email: str | None = None, trigger: dict | None = None) -> tuple[int, dict]:
    """An idempotent write. A plan write whose action runs on a local runner goes to _write_local (P5.5);
    `caller_email` is the signed-in person of a dashboard call (the default `run_as`)."""
    with session_scope() as s:
        a = sites_svc.get_action(s, site_id, name)
        local = a.kind == "write" and a.implementation == "plan" and (a.run_on or "cloud") == "local"
    if local:
        return _write_local(tenant_id, site_id, name, body, idem_key, caller_email)
    timeout = _num(body.get("timeout_s"), "timeout_s", DEFAULT_WRITE_TIMEOUT_S, 0, MAX_WRITE_TIMEOUT_S)
    inp, auth, force = body.get("input"), body.get("auth"), body.get("force", False)
    if not isinstance(inp, dict):
        raise SiteError(422, "invalid_input", "input must be an object")
    if auth is not None and not isinstance(auth, dict):
        raise SiteError(422, "invalid_input", "auth must be an object")
    if not isinstance(force, bool):
        raise SiteError(422, "invalid_input", "force must be true or false")
    if idem_key is not None:
        idem_key = idem_key.strip()
        if not idem_key or len(idem_key) > 200:
            raise SiteError(422, "invalid_input", "Idempotency-Key must be 1–200 characters")
    with session_scope() as s:
        a, v = sites_svc.get_locked(s, site_id, name)
        if a.kind != "write":
            raise SiteError(422, "invalid_input", f"{name} is a read action: POST …/{name}/read")
        conn, conn_action, version = a.connector, a.connector_action, v.version
        plan = (v.implementation_snapshot or {}).get("plan") if a.implementation == "plan" else None
    if plan is not None:
        _check_plan_input(plan, inp, auth)
    key = idem_key or default_key(tenant_id, site_id, name, inp)
    job_id = record_id = replay = None
    for attempt in range(2):
        try:
            with session_scope() as s:
                rec = s.scalar(select(WriteRecord).where(WriteRecord.tenant_id == tenant_id, WriteRecord.site_id == site_id,
                                                         WriteRecord.action == name, WriteRecord.idem_key == key))
                if rec is not None and not force:
                    _reconcile(s, rec)
                    if rec.status != "failed":
                        replay = _snap(rec)
                        break
                if rec is None:
                    rec = WriteRecord(tenant_id=tenant_id, site_id=site_id, action=name, idem_key=key, status="running")
                    s.add(rec)
                    s.flush()
                job = {"site_id": site_id, "site_action": name, "connector": conn, "connector_action": conn_action,
                       "version": version, "data": inp, "write_record_id": rec.id, "idempotency_key": key}
                if auth:
                    job["auth"] = auth
                if trigger:
                    job["trigger"] = trigger
                j = runner.add_job(s, tenant_id, "site_write", job)
                rec.status, rec.job_id, rec.submit_started, rec.output, rec.error, rec.updated_at = \
                    "running", j.id, False, None, None, now()
                job_id, record_id = j.id, rec.id
            break
        except IntegrityError:          # a concurrent call with the same key created the record first
            if attempt:
                raise
    if replay is not None:
        return _answer(replay, replayed=True)
    runner.dispatch(job_id)
    st = wait_job(job_id, timeout)
    with session_scope() as s:
        if st is None:                  # timed out: it may have been submitted, never retried automatically
            s.execute(update(WriteRecord).where(WriteRecord.id == record_id, WriteRecord.job_id == job_id,
                                                WriteRecord.status == "running").values(
                status="outcome_unknown", error=f"the write did not finish within {timeout:g}s", updated_at=now()))
        rec = s.get(WriteRecord, record_id)
        s.refresh(rec)
        _reconcile(s, rec)
        snap = _snap(rec)
    return _answer(snap, replayed=False)


# ------------------------------------------------------------------ write on a local runner (P5.5 to P5.8)

def _local_call_body(body: dict, max_timeout: float, default_timeout: float) -> tuple[dict, float, str | None]:
    """The body checks of a local write or dry run (P5.5 step 1, in its order) → (input, timeout_s, run_as)."""
    from scraper0.services import runners
    inp = body.get("input")
    if not isinstance(inp, dict):
        raise SiteError(422, "invalid_input", "input must be an object")
    if body.get("auth") is not None:           # even an empty one: credentials are never sent to a runner (A28)
        raise SiteError(422, "invalid_input", "a local action takes no auth: the runner uses its own browser profile")
    timeout = _num(body.get("timeout_s"), "timeout_s", default_timeout, 0, max_timeout)
    run_as = body.get("run_as")
    if run_as is not None and (not isinstance(run_as, str) or len(run_as) > runners.MAX_EMAIL_CHARS
                               or not sites_svc._encodable(run_as)):
        raise SiteError(422, "invalid_input", f"run_as must be a sign-in email: valid text of at most "
                                              f"{runners.MAX_EMAIL_CHARS} characters")
    return inp, timeout, run_as


def _write_plan(site_id: str, base_url: str, name: str, version: int, plan, inp: dict) -> tuple[dict, dict]:
    """P5.5 step 2 for a write version → (the canonical input, the job's "local" block with `page_loads`). The
    version passes local_write_problem (else 422 action_failed, reason plan_not_local), the input passes the plan's
    inputs with the server's clock (the scheduler window, P5.2), and every goto URL the server can work out is a
    page of the site."""
    from scraper0.core import action_plans
    from scraper0.core.plans import PlanError
    from scraper0.services import runners
    problem = action_plans.local_write_problem(plan) if isinstance(plan, dict) else "the version holds no plan"
    if problem:
        raise SiteError(422, "action_failed", f"version {version} of {name} cannot run on a local runner ({problem}): "
                                              "lock a version that can", reason="plan_not_local")
    try:
        data, _ = action_plans.check_inputs(plan, inp, None, now=now())
    except PlanError as e:
        raise SiteError(422, "invalid_input", str(e)) from None
    try:
        sites_svc.strict_url(base_url)
    except ValueError:
        raise SiteError(422, "invalid_input", f"site {site_id!r} has an address a local runner cannot open "
                                              f"({base_url})") from None
    try:
        urls = action_plans.static_goto_urls(plan, data, {"base_url": base_url})
        n = action_plans.nav_upper_bound(plan, data, {"base_url": base_url})
    except PlanError as e:
        raise SiteError(422, "invalid_input", str(e)) from None
    for url in urls:
        try:
            sites_svc.same_site_url(url, base_url)
        except ValueError:
            raise SiteError(422, "invalid_input", f"the input makes the plan open a page outside {base_url}") from None
    n = n if isinstance(n, int) and not isinstance(n, bool) and n >= 1 else 1
    return data, {"type": "plan", "options": {"timeout_s": _run_timeout(plan, runners.LOCAL_PLAN_TIMEOUT_S)},
                  "base_url": base_url, "plan_level": max(3, action_plans.plan_level(plan)), "page_loads": n}


def _replay_input(plan, inp: dict) -> dict | None:
    """The canonical input for the replay key (P5.5 step 3) WITHOUT the scheduler window's clock: the same shape
    checks and canonical values as check_inputs (a `datetime_window` value parsed, on its step, made canonical
    UTC), but no "at least 60 minutes ahead / at most 90 days ahead" rule, so a caller that lost its 202 and
    replays a write scheduled near (or now past) the floor still gets the stored outcome. None when the input is
    not even well formed (step 2 then answers the 422) or the version is not a runnable plan."""
    from scraper0.core import action_plans
    from scraper0.core import when as _when
    from scraper0.core.plans import PlanError
    if not isinstance(plan, dict) or action_plans.local_write_problem(plan):
        return None
    inputs = plan.get("inputs") if isinstance(plan.get("inputs"), dict) else {}
    windows = {k: spec["datetime_window"] for k, spec in inputs.items()
               if isinstance(spec, dict) and isinstance(spec.get("datetime_window"), dict)}
    relaxed = {**plan, "inputs": {k: ({kk: vv for kk, vv in spec.items() if kk != "datetime_window"}
                                      if k in windows else spec) for k, spec in inputs.items()}}
    try:
        data, _ = action_plans.check_inputs(relaxed, inp, None, now=now())
        for k, window in windows.items():
            if isinstance(data.get(k), str):
                at = _when.parse_iso(data[k])          # its own instant as "now", the floor taken off: shape only
                data[k] = _when.check_window(data[k], window, at, grace_s=int(window.get("min_ahead_s") or 0))
    except (PlanError, ValueError, TypeError):
        return None
    return data


def _run_as_email(run_as: str | None, caller_email: str | None) -> str:
    email = (run_as or "").strip().lower() or (caller_email or "").strip().lower()
    if not email:
        raise SiteError(422, "invalid_input", "run_as is required for a local action: the sign-in email of the "
                                              "person whose local runner runs it")
    return email


def _job_view(job_id: str | None) -> dict:
    """What a local write's answer needs of its job: status, code, error, result, run_as."""
    from scraper0.services import runners
    if not job_id:
        return {"status": None, "code": None, "error": None, "result": {}, "run_as": None}
    with session_scope() as s:
        runners._expire(s, job_id)              # a replay of a running write sees its deadlines enforced
    with session_scope() as s:
        j = s.get(Job, job_id)
        if j is None:
            return {"status": None, "code": None, "error": None, "result": {}, "run_as": None}
        return {"status": j.status, "code": j.error_code, "error": j.error, "result": dict(j.result or {}),
                "run_as": (j.input or {}).get("run_as")}


def _local_write_answer(rec: dict, replayed: bool) -> tuple[int, dict]:
    """A local write record (reconciled) and its job → the /v2 answer of P5.5 step 7 (called with no session
    open). Every error body carries `capture` (the P5.9 summary, or null)."""
    job = _job_view(rec["job_id"])
    result = job["result"]
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else None
    capture = result.get("capture") if isinstance(result.get("capture"), dict) else None
    base = {"idempotency_key": rec["idem_key"], "job_id": rec["job_id"], "replayed": replayed}
    if rec["status"] == "succeeded":
        out = {"status": "succeeded", "output": rec["output"], **base, "run_as": job["run_as"]}
        if usage is not None:
            out["usage"] = usage
        if isinstance(result.get("write"), dict):
            out["write"] = result["write"]
        return 200, out
    if rec["status"] == "running":
        return 202, {"status": "running", **base}
    partial = result.get("partial") if isinstance(result.get("partial"), dict) else None
    if rec["status"] == "outcome_unknown":
        safety = _safety_view(result)
        message = ((rec["error"] or job["error"] or "the write may have been submitted")
                   + " — check the site; retry only with force: true or a new Idempotency-Key")
        raise SiteError(409, "outcome_unknown", message, job_id=rec["job_id"], reason=job["code"] or "outcome_unknown",
                        safety=safety, partial=partial, usage=usage, capture=capture, idempotency_key=rec["idem_key"])
    # failed: the read mapping (503 runner / safety, 429 page budget, else 422 action_failed with reason)
    status = job["status"] if job["status"] in ("failed", "cancelled") else "failed"
    _local_answer("", "", 0, rec["job_id"] or "", job["run_as"] or "", status, job["code"],
                  job["error"] or rec["error"], result, capture=capture)
    raise AssertionError("unreachable")       # pragma: no cover


def _safety_view(result: dict) -> dict | None:
    """The job's safety block with its retry_after_s (the cool-down still in force), or None."""
    safety = result.get("safety") if isinstance(result.get("safety"), dict) else None
    if safety is None:
        return None
    safety = dict(safety)
    until = _parse_iso(safety.get("cooldown_until"))
    left = math.ceil((_aware(until) - now()).total_seconds()) if until is not None else 0
    safety["retry_after_s"] = left if left > 0 else None
    return safety


def _write_local(tenant_id: str, site_id: str, name: str, body: dict, idem_key: str | None,
                 caller_email: str | None) -> tuple[int, dict]:
    """A write on a person's local runner (P5.5). Checked in this order before anything is queued: the body, then
    the replay of a stored record (no runner, no pacing, no job; its key from the input checked for shape, not
    against the scheduler window's clock), then the version and the input with the server's clock, then run_as → a
    paired, online runner, then pacing (an interval refusal caused by a same-key call answers that call's record),
    then in ONE transaction the daily write cap, the write record and the job. Never retried, never queued for
    later: the job runs now or fails."""
    from scraper0.services import pacing, runners
    inp, timeout, run_as = _local_call_body(body, MAX_WRITE_TIMEOUT_S, DEFAULT_WRITE_TIMEOUT_S)
    force = body.get("force", False)
    if not isinstance(force, bool):
        raise SiteError(422, "invalid_input", "force must be true or false")
    if idem_key is not None:
        idem_key = idem_key.strip()
        if not idem_key or len(idem_key) > 200 or not sites_svc._encodable(idem_key):
            raise SiteError(422, "invalid_input", "Idempotency-Key must be 1–200 characters")
    with session_scope() as s:
        a, v = sites_svc.get_locked(s, site_id, name)
        if a.kind != "write":
            raise SiteError(422, "invalid_input", f"{name} is a read action: POST …/{name}/read")
        version = v.version
        plan = (v.implementation_snapshot or {}).get("plan")
        base_url = sites_svc.get_site(s, site_id).base_url

    # 3. replay first: a stored outcome answers with no runner, no pacing and no job. The key comes from the
    # canonical input checked for shape only (no scheduler window): a replay of a write scheduled near the floor
    # still answers its stored outcome; the window (step 2) applies before a NEW job is queued.
    # A version that cannot run locally or a malformed input skips this and gets step 2's 422.
    canon = _replay_input(plan, inp) if not force else None
    if canon is not None:
        replay = _stored_record(tenant_id, site_id, name, idem_key or default_key(tenant_id, site_id, name, canon))
        if replay is not None:
            return _local_write_answer(replay, replayed=True)
    data, local = _write_plan(site_id, base_url, name, version, plan, inp)
    key = idem_key or default_key(tenant_id, site_id, name, data)

    # 4. run_as → a paired, online runner (404 runner_not_found | 503 runner_offline)
    account = runners.resolve_account(tenant_id, _run_as_email(run_as, caller_email))
    # 5. pacing (429 cooldown | page_loads | daily | interval)
    with session_scope() as s:
        limits = pacing.effective(sites_svc.get_site(s, site_id))
    n = local.pop("page_loads", 1)
    try:
        budget = pacing.reserve(account["user_id"], site_id, limits, page_loads=n)
    except SiteError as e:
        # a concurrent call with the same key (P5.5 step 6) that reserved first makes this one's interval refusal:
        # this call answers the other's record (replayed) like the loser on the unique constraint
        if force or e.status != 429 or e.extra.get("limit") != "interval":
            raise
        replay = _concurrent_record(tenant_id, site_id, name, key)
        if replay is None:
            raise
        return _local_write_answer(replay, replayed=True)
    local["budget"] = budget
    local["write"] = {"dry_run": False}

    def refund():
        with session_scope() as s:
            pacing.settle(s, account["user_id"], site_id, budget, 0)

    # 6. one transaction: the write cap, the record (created or reused), the job
    job_id = None
    replay = None
    try:
        with session_scope() as s:
            pacing.check_write_cap(s, account["user_id"], site_id)        # first statement: it takes the lock
            rec = s.scalar(select(WriteRecord).where(WriteRecord.tenant_id == tenant_id,
                                                     WriteRecord.site_id == site_id, WriteRecord.action == name,
                                                     WriteRecord.idem_key == key))
            if rec is not None and not force:
                _reconcile(s, rec)
                if rec.status != "failed":       # a concurrent call with the same key got here first
                    replay = _snap(rec)
            if replay is None:
                if rec is None:
                    rec = WriteRecord(tenant_id=tenant_id, site_id=site_id, action=name, idem_key=key,
                                      status="running", submit_started=False)
                    s.add(rec)
                    s.flush()
                job = {"site_id": site_id, "site_action": name, "action": name, "version": version, "data": data,
                       "run_as": account["email"], "write_record_id": rec.id, "idempotency_key": key, "local": local}
                j = runners.add_local_job(s, tenant_id, account["user_id"], "site_write", job)   # never dispatched
                rec.status, rec.job_id, rec.submit_started, rec.output, rec.error, rec.updated_at = \
                    "running", j.id, False, None, None, now()
                job_id = j.id
    except IntegrityError:                     # the concurrent call inserted the record first: answer its record
        replay = _stored_record(tenant_id, site_id, name, key)
        if replay is None:
            refund()
            raise
    except Exception:
        refund()                               # nothing was queued: the reserved page loads go back
        raise
    if replay is not None:
        refund()
        return _local_write_answer(replay, replayed=True)
    log.info("local_write_queued", job_id=job_id, tenant_id=tenant_id, page_loads=n)

    # 7. wait: still running at timeout_s (0 included) → 202, the record stays running
    runners.wait_local(job_id, timeout)
    with session_scope() as s:
        rec = s.scalar(select(WriteRecord).where(WriteRecord.tenant_id == tenant_id, WriteRecord.site_id == site_id,
                                                 WriteRecord.action == name, WriteRecord.idem_key == key))
        _reconcile(s, rec)
        snap = _snap(rec)
    return _local_write_answer(snap, replayed=False)


CONCURRENT_WAIT_S = 0.5      # how long an interval-refused write looks for a same-key call's record


def _concurrent_record(tenant_id: str, site_id: str, name: str, key: str) -> dict | None:
    """The record of a same-key call that is queuing its job right now (it reserved pacing first and inserts the
    record in its step-6 transaction), polled for up to CONCURRENT_WAIT_S → its reconciled snapshot, or None."""
    deadline = time.monotonic() + CONCURRENT_WAIT_S
    while True:
        rec = _stored_record(tenant_id, site_id, name, key)
        if rec is not None or time.monotonic() >= deadline:
            return rec
        time.sleep(0.05)


def _stored_record(tenant_id: str, site_id: str, name: str, key: str) -> dict | None:
    """The write record for this key, reconciled, unless there is none or it is `failed` (which may run again)."""
    from scraper0.services import runners
    with session_scope() as s:
        rec = s.scalar(select(WriteRecord).where(WriteRecord.tenant_id == tenant_id, WriteRecord.site_id == site_id,
                                                 WriteRecord.action == name, WriteRecord.idem_key == key))
        job_id = rec.job_id if rec is not None else None
    if rec is None:
        return None
    if job_id:
        with session_scope() as s:
            runners._expire(s, job_id)         # a write whose runner went away is finalised before the replay
    with session_scope() as s:
        rec = s.get(WriteRecord, rec.id)
        _reconcile(s, rec)
        return None if rec.status == "failed" else _snap(rec)


# ------------------------------------------------------------------ dry run of a local write version (P5.7)

DEFAULT_DRY_RUN_TIMEOUT_S = 25
MAX_DRY_RUN_TIMEOUT_S = 300


def dry_run(tenant_id: str, site_id: str, name: str, version: int, body: dict, caller_email: str | None,
            caller_is_admin: bool) -> tuple[int, dict]:
    """Run a version (draft or locked) of a local write action up to, never into, its commit step (A83): a tenant
    admin on their own runner (another person's run_as is 403), or an API key of the tenant with run_as. No write
    record, no replay, no write cap; pacing counts it like a read. → (200, the dry run) | (202, {"job_id"})."""
    from scraper0.services import pacing, runners
    if not caller_is_admin:
        raise SiteError(403, "forbidden", "only a tenant admin can dry-run a write")
    if not isinstance(body, dict):
        raise SiteError(422, "invalid_input", "the body must be an object")
    inp, timeout, run_as = _local_call_body(body, MAX_DRY_RUN_TIMEOUT_S, DEFAULT_DRY_RUN_TIMEOUT_S)
    if caller_email:                           # a person in the dashboard: their own runner only
        own = caller_email.strip().lower()
        if run_as is not None and run_as.strip().lower() not in ("", own):
            raise SiteError(403, "forbidden", "a dry run runs on your own runner")
        email = own
    else:                                      # an API key: it names the person
        if not isinstance(run_as, str) or not run_as.strip():
            raise SiteError(422, "invalid_input", "run_as is required: the sign-in email of the person whose local "
                                                  "runner runs the dry run")
        email = run_as.strip().lower()
    if isinstance(version, bool) or not isinstance(version, int):
        raise SiteError(404, "not_found", f"action {name!r} has no version {version}")
    with session_scope() as s:
        a = sites_svc.get_action(s, site_id, name)
        if a.kind != "write" or a.implementation != "plan" or (a.run_on or "cloud") != "local":
            raise SiteError(422, "invalid_input", f"{name} is not a local write action: only those can be dry-run")
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id, ActionVersion.version == version))
        if v is None:
            raise SiteError(404, "not_found", f"action {name!r} has no version {version}")
        plan = (v.implementation_snapshot or {}).get("plan")
        base_url = sites_svc.get_site(s, site_id).base_url
    data, local = _write_plan(site_id, base_url, name, version, plan, inp)
    account = runners.resolve_account(tenant_id, email)
    with session_scope() as s:
        limits = pacing.effective(sites_svc.get_site(s, site_id))
    n = local.pop("page_loads", 1)
    budget = pacing.reserve(account["user_id"], site_id, limits, page_loads=n)
    local["budget"] = budget
    local["write"] = {"dry_run": True}
    job = {"site_id": site_id, "site_action": name, "action": name, "version": version, "data": data,
           "run_as": account["email"], "local": local}
    try:
        job_id = runners.submit_local(tenant_id, account["user_id"], "site_write", job)
    except Exception:
        with session_scope() as s:
            pacing.settle(s, account["user_id"], site_id, budget, 0)
        raise
    st = runners.wait_local(job_id, timeout)
    if st is None:
        return 202, {"job_id": job_id}
    with session_scope() as s:
        j = s.get(Job, job_id)
        status, code, error = (j.status, j.error_code, j.error) if j is not None else ("failed", None, None)
        result = dict(j.result or {}) if j is not None else {}
    capture = result.get("capture") if isinstance(result.get("capture"), dict) else None
    if status == "succeeded":
        out = {"job_id": job_id, "version": version, "run_as": account["email"], "status": "succeeded",
               "dry_run": result.get("data")}
        out["usage"] = result.get("usage") if isinstance(result.get("usage"), dict) else None
        if capture is not None:
            out["capture"] = capture
        return 200, out
    return _local_answer(site_id, name, version, job_id, account["email"], status, code, error, result,
                         capture=capture)
