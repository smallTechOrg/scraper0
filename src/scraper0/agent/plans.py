"""Plan jobs on the runner (spec/local-runner.md P2.2 "On the runner", P2.8).

A plan job carries a locked lookup action plan, its normalised input and the site's base URL. The agent checks all
three again before a browser is touched (`check_plan_job`: the server is not trusted to have done it), runs the
plan in the persistent profile (`LocalBrowser.run_plan`) with zero AI, and sends back only the plan's output, the
session flag, the redacted final URL and the calls the plan declares under `capture` (`to_plan_wire`). Never HTML,
screenshots, cookies, captured headers or request bodies.

Phase 3 (P3.8, P3.9): the output passes `Redactor.output` (a string under `outer_html` or a key ending in `_html`
through `html()`, the rest as `value()`); a plan with a `collect` step may return up to 6 MB, trimmed to fit by
dropping `raw_card.outer_html`, then `raw_card.inner_text`, of the largest cards first; the output a stopped run had
gathered goes back as `partial` (`to_partial_wire`), redacted and trimmed the same way. `usage` (four counters)
travels beside the result.

Phase 5 (P5.10): a `site_write` job carries a locked local **write** plan. `check_plan_job` holds it to
`local_write_problem` (instead of `local_problem`) and checks its input again with `grace_s=900` (a scheduled time
that slipped under the 45 minutes the runner allows stops as `plan_failed` before anything is typed); `write_of`
reads the job's `write` block (`{"dry_run": bool}`).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from scraper0.agent.browser import RenderError, printable
from scraper0.core import action_plans
from scraper0.core.plans import PlanError
from scraper0.core.urls import strict_url

MAX_OUTPUT_BYTES = 1_000_000      # the plan's output, encoded (A54)
MAX_COLLECT_OUTPUT_BYTES = 6_000_000      # a plan with a collect step (A68, P3.9)
USAGE_KEYS = ("page_loads", "scrolls", "expands", "menus")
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
    usage: dict = field(default_factory=dict)     # P3.6: page_loads, scrolls, expands, menus
    collect: bool = False                         # the plan has a collect step: the 6 MB output limit and trimming
    capture: dict | None = None                   # P5.9: a dry run's evidence (redacted on this machine)


def has_collect(plan) -> bool:
    """Whether a plan has a `collect` step anywhere (P3.4): its output may be up to 6 MB, trimmed to fit (P3.9)."""
    def walk(steps):
        for st in steps if isinstance(steps, list) else []:
            if not isinstance(st, dict):
                continue
            if st.get("type") == "collect":
                return True
            for key in ("login", "submit"):
                if walk(st.get(key)):
                    return True
            for alt in st.get("alternatives") or []:
                if walk(alt if isinstance(alt, list) else [alt]):
                    return True
        return False
    return isinstance(plan, dict) and walk(plan.get("steps"))


def usage_of(value) -> dict:
    """→ the four usage counters as non-negative ints (P3.8); anything missing or not a non-negative integer is 0."""
    src = value if isinstance(value, dict) else {}
    out = {}
    for k in USAGE_KEYS:
        v = src.get(k)
        out[k] = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
    return out


def _invalid(why: str) -> RenderError:
    return RenderError("invalid_plan", printable(why)[:400])


WRITE_GRACE_S = 900               # P5.2: the runner's lower bound of a datetime_window is 15 minutes lower


def is_write_job(job) -> bool:
    """Whether a RunnerJob is a local write (P5.10): a plan job of kind `site_write`."""
    return isinstance(job, dict) and job.get("kind") == "site_write" and job.get("type") == "plan"


def write_of(job: dict) -> dict:
    """A write job's `write` block → {"dry_run": bool}. Raises RenderError("invalid_plan") when it is missing or
    malformed (a job this agent cannot tell to be a dry run or a real write is never run)."""
    w = job.get("write")
    if not isinstance(w, dict) or not isinstance(w.get("dry_run"), bool):
        raise _invalid("the write job has no write block saying whether it is a dry run")
    return {"dry_run": w["dry_run"]}


def check_plan_job(job: dict) -> tuple[dict, dict, str]:
    """→ (plan, input, base_url) of a plan RunnerJob, each checked on this machine. Raises
    RenderError("invalid_plan") with the reason: no plan (the version vanished between queue and claim), a plan that
    does not validate or cannot run locally (an AI or captcha step, auth fields, an upload), a base URL that is not
    one plain http(s) origin, or input the plan refuses.

    A `site_write` job (P5.10): its plan must pass `local_write_problem` (a lookup plan, or a write plan that fails
    P5.4, is `invalid_plan`), its `write` block must say whether it is a dry run, and its input is checked with
    `grace_s=900`; input the write refuses (a `scheduled_at` that slipped under 45 minutes ahead) is `plan_failed`
    with step `input`: nothing was opened or typed."""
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
    write = is_write_job(job)
    if write:
        write_of(job)
        problem = action_plans.local_write_problem(plan)
    else:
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
        if write:
            checked, _auth = action_plans.check_inputs(plan, raw_input, None, grace_s=WRITE_GRACE_S)
        else:
            checked, _auth = action_plans.check_inputs(plan, raw_input, None)
    except PlanError as e:
        if write:
            raise RenderError("plan_failed", printable(f"the job's input was refused: {e}")[:400],
                              step="input") from None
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


def _raw_cards(value, out: list) -> list:
    """Every `raw_card` object in an output (a FeedResult's posts, wherever the plan put them), in order."""
    if isinstance(value, dict):
        for k, v in value.items():
            if k == "raw_card" and isinstance(v, dict):
                out.append(v)
            else:
                _raw_cards(v, out)
    elif isinstance(value, list):
        for v in value:
            _raw_cards(v, out)
    return out


def _trim(output: dict, limit: int) -> int:
    """Drop `raw_card.outer_html`, then `raw_card.inner_text`, of the largest cards first, marking each card it
    touches `trimmed: true`, until the encoded output fits `limit` (P3.9). In place; → the final encoded size."""
    size = _size(output)
    if size <= limit:
        return size
    cards = _raw_cards(output, [])
    for key in ("outer_html", "inner_text"):
        holders = [c for c in cards if isinstance(c.get(key), str)]
        holders.sort(key=lambda c: len(c[key]), reverse=True)
        for card in holders:
            if size <= limit:
                return size
            # what the pair takes in the encoding (key, ": ", value, ", "), minus what `trimmed` adds the first time
            size -= _size(key) + _size(card[key]) + 4
            del card[key]
            if card.get("trimmed") is not True:
                card["trimmed"] = True
                size += _size("trimmed") + _size(True) + 4
        size = _size(output)               # exact again before the next key (the running count is an estimate)
    return _size(output)


def _output(value, redactor, collect: bool) -> tuple[dict, int, int]:
    """→ (the redacted, size-trimmed output, its encoded size, its limit)."""
    output = redactor.output(value if isinstance(value, dict) else {})
    if not isinstance(output, dict):
        output = {}
    limit = MAX_COLLECT_OUTPUT_BYTES if collect else MAX_OUTPUT_BYTES
    size = _trim(output, limit) if collect else _size(output)
    return output, size, limit


def to_plan_wire(run: PlanRun, redactor) -> dict:
    """PlanRun → PlanWire, every part of it redacted by the job's redactor (its exact values: the profile's session
    cookies for the site); the output through `Redactor.output`. A plan with a collect step may return 6 MB (its
    largest cards' HTML, then text, dropped to fit, P3.9); others 1 MB. Raises RenderError("result_too_large")
    when the output is still over its limit."""
    output, size, limit = _output(run.output, redactor, bool(getattr(run, "collect", False)))
    if size > limit:
        raise RenderError("result_too_large", f"the plan's output is {size} bytes; the limit is {limit}")
    calls = [_call(c, redactor) for c in list(run.calls or [])[:MAX_CALLS] if isinstance(c, dict)]
    return {"output": output, "session": "ok" if run.session == "ok" else None,
            "final_url": redactor.url(run.final_url or "") or "", "calls": calls, "stats": _stats(run.stats or {})}


def to_partial_wire(output: dict | None, redactor, collect: bool) -> dict | None:
    """The output a stopped run had gathered (LocalStop.partial, P3.4) → {"output": …} for the `fail` call, redacted
    and trimmed like a result; None when there is none, or when it is still over the limit (a failure report is
    never lost to the size of what it carries)."""
    if not isinstance(output, dict):
        return None
    out, size, limit = _output(output, redactor, collect)
    if size > limit:
        return None
    return {"output": out}
