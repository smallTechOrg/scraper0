"""Plan jobs on the runner (spec/local-runner.md P2.2 "On the runner", P2.8).

A plan job carries a locked lookup action plan, its normalised input and the site's base URL. The agent checks all
three again before a browser is touched (`check_plan_job`: the server is not trusted to have done it), runs the
plan in the persistent profile (`LocalBrowser.run_plan`) with zero AI, and sends back only the plan's output, the
session flag, the redacted final URL and the calls the plan declares under `capture` (`to_plan_wire`). Never HTML,
screenshots, cookies, captured headers or request bodies.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from scraper0.agent.browser import RenderError, printable
from scraper0.core import action_plans
from scraper0.core.plans import PlanError
from scraper0.core.urls import strict_url

MAX_OUTPUT_BYTES = 1_000_000      # the plan's output, encoded (A54)
MAX_CALLS = 20                    # kept calls of the site itself
MAX_CALL_BODY_BYTES = 500_000     # a kept call's body over this is sent as null
STATS_KEYS = ("outcomes", "alternatives", "targets", "retries", "ms")


@dataclass
class PlanRun:
    output: dict
    session: str | None
    final_url: str
    calls: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)


def _invalid(why: str) -> RenderError:
    return RenderError("invalid_plan", printable(why)[:400])


def check_plan_job(job: dict) -> tuple[dict, dict, str]:
    """→ (plan, input, base_url) of a plan RunnerJob, each checked on this machine. Raises
    RenderError("invalid_plan") with the reason: no plan (the version vanished between queue and claim), a plan that
    does not validate or cannot run locally (an AI or captcha step, auth fields, an upload), a base URL that is not
    one plain http(s) origin, or input the plan refuses."""
    plan = job.get("plan")
    if plan is None:
        raise _invalid("the job has no plan: its version was removed after the job was queued")
    if not isinstance(plan, dict):
        raise _invalid("the job's plan is not an object")
    try:
        action_plans.validate(plan)
    except PlanError as e:
        raise _invalid(f"the job's plan is not valid: {e}") from None
    except Exception as e:  # noqa: BLE001 — a malformed plan must never crash the loop
        raise _invalid(f"the job's plan is not valid: {type(e).__name__}") from None
    problem = action_plans.local_problem(plan)
    if problem:
        raise _invalid(f"this plan cannot run on a local runner: {problem}")

    base_url = (job.get("site") or {}).get("base_url") if isinstance(job.get("site"), dict) else None
    try:
        scheme, host, port, path, query = strict_url(base_url)
    except ValueError as e:
        raise _invalid(f"the site's base URL was refused: {e}") from None
    if path.strip("/") or query:
        raise _invalid("the site's base URL must be an origin (scheme://host[:port]) with no path or query")
    base_url = f"{scheme}://{host}:{port}" if port else f"{scheme}://{host}"

    raw_input = job.get("input")
    if raw_input is None:
        raw_input = {}
    if not isinstance(raw_input, dict):
        raise _invalid("the job's input is not an object")
    try:
        checked, _auth = action_plans.check_inputs(plan, raw_input, None)
    except PlanError as e:
        raise _invalid(f"the job's input was refused: {e}") from None
    return plan, checked, base_url


def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8", "replace"))


def _text_size(text: str | None) -> int:
    return len(text.encode("utf-8", "replace")) if text else 0


def _call(c: dict, redactor) -> dict:
    ctype = str(c.get("content_type") or "")
    response = c.get("response")
    if isinstance(response, str):
        response = redactor.body(response, ctype) if _text_size(response) <= MAX_CALL_BODY_BYTES else None
    else:
        response = None
    try:
        status = int(c.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    return {"method": str(c.get("method") or "GET")[:16], "url": redactor.url(str(c.get("url") or "")) or "",
            "status": status, "content_type": ctype[:200], "response": response}


def _stats(stats: dict) -> dict:
    out = {k: stats.get(k) for k in STATS_KEYS if k in stats}
    out["failed_step"] = None
    out["ai_calls"] = int(stats.get("ai_calls") or 0)
    return out


def to_plan_wire(run: PlanRun, redactor) -> dict:
    """PlanRun → PlanWire, every part of it redacted by the job's redactor (its exact values: the profile's session
    cookies for the site). Raises RenderError("result_too_large") when the output is over 1 MB encoded."""
    output = redactor.value(run.output if isinstance(run.output, dict) else {})
    if not isinstance(output, dict):
        output = {}
    size = _size(output)
    if size > MAX_OUTPUT_BYTES:
        raise RenderError("result_too_large", f"the plan's output is {size} bytes; the limit is {MAX_OUTPUT_BYTES}")
    calls = [_call(c, redactor) for c in list(run.calls or [])[:MAX_CALLS] if isinstance(c, dict)]
    return {"output": output, "session": "ok" if run.session == "ok" else None,
            "final_url": redactor.url(run.final_url or "") or "", "calls": calls, "stats": _stats(run.stats or {})}
