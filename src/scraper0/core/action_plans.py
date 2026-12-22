"""Action plans: a lookup or a write on a site, as data (spec/recipes.md, "Action plans").

A list plan (core/plans.py) fetches items over HTTP. An action plan drives a browser the way a person would —
open a page, log in (reusing the stored session), solve the login captcha, fill a form, submit, read the
acknowledgement — and is executed by one generic runner, so a site's "track complaint" or "report complaint" is
onboarded as data instead of a hand-written connector.

    {"plan_version": 1, "kind": "action", "mode": "write",          # lookup | write
     "inputs": {"category": {"type": "string", "required": true}, ...},
     "auth": {"required": true, "fields": ["username", "password"]},
     "block": ["**polyfill.io**"],
     "steps": [
       {"id": "open", "type": "browser", "do": "goto", "url": "https://site/home"},
       {"id": "session", "type": "session", "key": "{auth.username}",
        "logged_in": {"visible": {"text": "Welcome"}, "unless": {"visible": {"text": "Login"}}},
        "login": [... browser steps ..., {"type": "captcha", "uses_ai": true, ...}]},
       {"id": "desc", "type": "browser", "do": "fill", "target": [{"label": "Description"}, {"css": "textarea"}],
        "value": "{input.description}"},
       {"id": "submit", "type": "browser", "do": "click", "target": {"role": "button", "name": "Submit"},
        "commit": true},
       {"id": "ack", "type": "extract", "target": {"css": "p.ack"},
        "fields": {"id": {"regex": "Complaint ID\\\\s*(\\\\d+)", "required": true}}}],
     "output": {"tracking_id": {"from": "vars.ack.id", "type": "int"}},
     "verify": {"action": "track_issue", "input": {"tracking_id": "{output.tracking_id}"}}}

Rules the runner enforces:
- Templates are plain substitution (plans.render): {input.*}, {auth.*}, {vars.*}, {output.*}, {today}.
- Targets are ordered alternatives (label, role + name, text, placeholder, css); the first that matches wins and
  the run records which one. `any_of` does the same for whole steps (click the button, else press Enter).
- AI can run only inside a `captcha` step ("uses_ai": true): the vision AI reads the captcha (core/captcha.py; the
  step may set its prompt, image cleanup and kept characters); calls are counted per step.
- `commit: true` marks the point of no return of a write. Exactly one step carries it. A failure before it —
  including not finding the control to click — means nothing was submitted; once the step has started, the outcome
  is unknown and the runner never retries it.
- `auth` values never reach logs, progress messages, run stats or error text.

Local runs (spec/local-runner.md "P2.2 Local action plans"): the same plan can run on a person's own runner, in the
Chrome profile where they signed in (`ActionRunner.run_in_context`), with zero AI. The language additions for it —
`{site.base_url}`, input `normalize`, goto `encode`, session `sign_in`, extract `each`/`max`, field `css`
alternatives and `url: true`, output `type: "list"`, plan-level `capture` — are all optional: a plan without them
validates and runs exactly as before. `local_problem` / `cloud_problem` say where a plan can run.

Phase 3 (spec/local-runner.md P3.4, P3.5): plan `pace`, `safety` and `run_timeout_s`, input `minimum`/`maximum`,
plan `inputs_one_of`, `pace`, `collect` and `scroll` steps, extract field `whitespace`/`max_chars`/`page`, output
type `dict` and `from: "usage.*"`. A plan using any of them is level 2 (`plan_level`). In a local run the runner
paces every page action, applies the safety rules (core/safety.py) before and after every navigation and after
every scroll and click, counts `usage` and enforces the job's page budget; a stop carries the output built so far
(`LocalStop.partial`).
"""
from __future__ import annotations

import copy
import json
import os
import random
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Callable
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import structlog

from scraper0.core.plans import PLAN_VERSION, MissingValue, PlanError, lookup_path, render, today_ist

log = structlog.get_logger(__name__)

KIND = "action"
MODES = {"lookup", "write"}
STEP_TYPES = {"browser", "session", "captcha", "extract", "expect", "any_of", "pace", "collect"}
AI_STEP_TYPES = {"captcha"}
BROWSER_DO = {"goto", "click", "fill", "select", "upload", "press", "check", "wait_for", "wait", "scroll"}
LOCATOR_KEYS = ("label", "role", "text", "placeholder", "css", "test_id")
INPUT_TYPES = {"string", "number", "integer", "boolean"}

DEFAULT_TIMEOUT_MS = 60_000
MAX_TIMEOUT_MS = 120_000
MAX_WAIT_MS = 15_000
MAX_STEPS = 80
MAX_CAPTCHA_ATTEMPTS = 5
MAX_STEP_ATTEMPTS = 3
POLL_MS = 150
UPLOAD_EXTS = (".jpg", ".jpeg", ".png", ".pdf", ".webp", ".gif")
SHOWN_CHARS = 300          # page text quoted in the error of a step that fails after the commit step
OUTPUT_TYPES = ("str", "int", "float", "bool", "list", "dict")
EACH_DEFAULT_MAX = 25      # records an `each` extract reads by default
EACH_MAX = 100             # and at most
MAX_CAPTURE_ENTRIES = 10   # `capture` entries in a plan
MAX_CAPTURE_CALLS = 20     # captured calls kept in all, per local run
CAPTURE_DEFAULT_MAX = 5    # per capture entry by default
MAX_CAPTURE_BODY = 500 * 1024   # bytes; a larger response body is kept as null
LOGIN_MODES = ("run", "report")
PACE_MIN_MS, PACE_MAX_MS = 500, 60_000          # plan and step pace bounds (P3.4)
RUN_TIMEOUT_MIN_S, RUN_TIMEOUT_MAX_S, RUN_TIMEOUT_DEFAULT_S = 30, 900, 90
MAX_COLLECT_STEPS = 2
MAX_CHARS_MAX = 100_000
WHITESPACE = ("collapse", "lines")
PAGE_FIELDS = ("title", "url")
SCROLL_MAX_TIMES = 5
SCROLL_MAX_PX = 20_000
USAGE_KEYS = ("page_loads", "scrolls", "expands", "menus")
PACED_DO = ("click", "fill", "select", "check", "press")         # paced before; goto and scroll pace themselves
CHECKED_DO = ("click", "press", "select", "check")               # the safety check runs after these
WAIT_SLICE_MS = 250
CANCEL_MESSAGE = "the job was cancelled while the plan was running"
# stops whose run returns the output built so far (P3.4): the safety stops, the page budget and a cancel
PARTIAL_CODES = frozenset({"site_rate_limited", "site_captcha", "site_checkpoint", "runner_needs_login",
                           "site_http_error", "page_budget", "cancelled"})
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][\w.\-]*)\}")     # the same placeholder syntax as plans.render


def _worded(message: str) -> PlanError:
    """A failure in the plan's own words (a `message` it supplied): never replaced by an outer step's message."""
    e = PlanError(str(message))
    e._worded = True
    return e


class LocalStop(PlanError):
    """Stops a local run with a runner error code (`runner_needs_login`, `url_blocked`, `off_site_redirect`, …).
    The runner never re-words, wraps, retries or skips it: it reaches the caller of `run_in_context` unchanged."""

    def __init__(self, code: str, message: str, step: str | None = None, evidence: dict | None = None,
                 partial: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.step, self.evidence = code, message, step, evidence
        self.partial = partial               # the output built so far, when the run stopped after a page loaded


class ActionError(PlanError):
    """A run failed. `committed` says whether the commit step had started (the write may have gone through)."""

    def __init__(self, message: str, committed: bool = False, stats: dict | None = None):
        super().__init__(message)
        self.committed, self.stats = committed, stats or {}


# ------------------------------------------------------------------ validation

def is_action_plan(plan) -> bool:
    return isinstance(plan, dict) and plan.get("kind") == KIND


def uses_ai(plan: dict) -> bool:
    return any(st.get("type") in AI_STEP_TYPES for st in _walk(plan.get("steps") or []))


def _walk(steps):
    for st in steps:
        if not isinstance(st, dict):
            continue
        yield st
        for key in ("login", "submit"):
            yield from _walk(st.get(key) or [])
        for alt in st.get("alternatives") or []:
            yield from _walk(alt if isinstance(alt, list) else [alt])


def validate(plan: dict) -> dict:
    if not is_action_plan(plan):
        raise PlanError('an action plan is a JSON object with "kind": "action"')
    if plan.get("plan_version") != PLAN_VERSION:
        raise PlanError(f"unsupported plan_version {plan.get('plan_version')!r} (this runner knows {PLAN_VERSION})")
    if plan.get("mode") not in MODES:
        raise PlanError("mode must be lookup or write")
    inputs = plan.get("inputs", {})
    if not isinstance(inputs, dict):
        raise PlanError("inputs must be an object: name → {type, required, …}")
    for name, spec in inputs.items():
        if not isinstance(spec, dict) or spec.get("type", "string") not in INPUT_TYPES:
            raise PlanError(f"input {name}: type must be one of {', '.join(sorted(INPUT_TYPES))}")
        if "pattern" in spec:
            try:
                re.compile(spec["pattern"])
            except re.error as e:
                raise PlanError(f"input {name}: bad pattern ({e})") from e
        if "normalize" in spec:
            _validate_normalize(name, spec)
        if "minimum" in spec or "maximum" in spec:
            _validate_bounds(name, spec)
    if "inputs_one_of" in plan:
        _validate_one_of(plan["inputs_one_of"], inputs)
    if "pace" in plan:
        _validate_pace(plan["pace"])
    if "safety" in plan:
        from scraper0.core import safety
        safety.validate(plan["safety"])
    if "run_timeout_s" in plan:
        rt = plan["run_timeout_s"]
        if isinstance(rt, bool) or not isinstance(rt, int) or not RUN_TIMEOUT_MIN_S <= rt <= RUN_TIMEOUT_MAX_S:
            raise PlanError(f"run_timeout_s must be an integer from {RUN_TIMEOUT_MIN_S} to {RUN_TIMEOUT_MAX_S}")
    auth = plan.get("auth")
    if auth is not None and not (isinstance(auth, dict) and isinstance(auth.get("fields", []), list)):
        raise PlanError("auth must be {required, fields: [...]}")
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise PlanError("a plan needs at least one step")
    if sum(1 for _ in _walk(steps)) > MAX_STEPS:
        raise PlanError(f"a plan has at most {MAX_STEPS} steps")
    ids: set[str] = set()
    for i, st in enumerate(steps):
        _validate_step(st, str(i), ids, top=True)
    all_steps = list(_walk(steps))
    if sum(1 for st in all_steps if st.get("type") == "collect") > MAX_COLLECT_STEPS:
        raise PlanError(f"a plan has at most {MAX_COLLECT_STEPS} collect steps")
    for st in all_steps:
        if st.get("type") == "pace":
            _pace_bounds(plan, st)
    commits = [st for st in steps if isinstance(st, dict) and st.get("commit")]
    if plan["mode"] == "write" and len(commits) != 1:
        raise PlanError("a write plan needs exactly one top-level step with \"commit\": true (the point of no return)")
    if plan["mode"] == "lookup" and commits:
        raise PlanError("a lookup plan can't have a commit step")
    if sum(1 for st in steps if st.get("type") == "session") > 1:
        raise PlanError("a plan has at most one session step")
    out = plan.get("output")
    if not isinstance(out, dict) or not out:
        raise PlanError("output must map each output field to where its value comes from")
    for name, spec in out.items():
        _validate_output(name, spec)
    ver = plan.get("verify")
    if ver is not None and not (isinstance(ver, dict) and isinstance(ver.get("action"), str)
                                and isinstance(ver.get("input", {}), dict)):
        raise PlanError("verify must be {action, input}")
    for pat in plan.get("block") or []:
        if not isinstance(pat, str):
            raise PlanError("block must be a list of URL globs")
    if "capture" in plan:
        _validate_capture(plan["capture"])
    return plan


def _normalized(pattern: str, value: str) -> str | None:
    m = re.fullmatch(pattern, value)
    v = m.group("value") if m else None
    return v if v else None


def _validate_normalize(name: str, spec: dict) -> None:
    n = spec["normalize"]
    if "pattern" in spec:
        raise PlanError(f"input {name}: normalize replaces pattern: use one of them")
    if spec.get("type", "string") != "string":
        raise PlanError(f"input {name}: normalize applies to string inputs")
    if not (isinstance(n, dict) and isinstance(n.get("pattern"), str) and n["pattern"]):
        raise PlanError(f"input {name}: normalize must be {{pattern}}")
    try:
        rx = re.compile(n["pattern"])
    except re.error as e:
        raise PlanError(f"input {name}: bad normalize pattern ({e})") from e
    if "value" not in rx.groupindex:
        raise PlanError(f"input {name}: the normalize pattern needs a named group (?P<value>…)")
    ex = spec.get("example")
    if isinstance(ex, str) and (once := _normalized(n["pattern"], ex.strip())) is not None \
            and _normalized(n["pattern"], once) != once:
        raise PlanError(f"input {name}: normalize must keep its own result ({ex!r} → {once!r} does not)")


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def _validate_bounds(name: str, spec: dict) -> None:
    if spec.get("type", "string") not in ("integer", "number"):
        raise PlanError(f"input {name}: minimum and maximum apply to integer and number inputs")
    for k in ("minimum", "maximum"):
        if k in spec and not _is_num(spec[k]):
            raise PlanError(f"input {name}: {k} must be a number")
    if "minimum" in spec and "maximum" in spec and spec["minimum"] > spec["maximum"]:
        raise PlanError(f"input {name}: minimum is above maximum")


def _validate_one_of(groups, inputs: dict) -> None:
    if not isinstance(groups, list) or not groups:
        raise PlanError('inputs_one_of must be a list of groups of input names, e.g. [["profile", "company"]]')
    for g in groups:
        if not isinstance(g, list) or len(g) < 2 or len(set(map(str, g))) != len(g) \
                or not all(isinstance(n, str) for n in g):
            raise PlanError("inputs_one_of: each group names two or more different inputs")
        for n in g:
            if n not in inputs:
                raise PlanError(f"inputs_one_of: unknown input {n!r}")


def _validate_pace(p) -> None:
    if not isinstance(p, dict) or set(p) != {"min_ms", "max_ms"}:
        raise PlanError("pace must be {min_ms, max_ms}")
    _check_pace_pair(p["min_ms"], p["max_ms"], "pace")


def _check_pace_pair(lo, hi, where: str) -> None:
    for k, v in (("min_ms", lo), ("max_ms", hi)):
        if not _is_int(v) or not PACE_MIN_MS <= v <= PACE_MAX_MS:
            raise PlanError(f"{where}: {k} must be an integer from {PACE_MIN_MS} to {PACE_MAX_MS}")
    if lo > hi:
        raise PlanError(f"{where}: min_ms is above max_ms")


def _pace_bounds(plan: dict, st: dict) -> tuple[int, int]:
    """A pace step's (min_ms, max_ms): its own, else the plan's. PlanError when there is neither."""
    base = plan.get("pace") if isinstance(plan.get("pace"), dict) else {}
    lo, hi = st.get("min_ms", base.get("min_ms")), st.get("max_ms", base.get("max_ms"))
    where = f"step {st.get('id') or 'pace'}"
    if lo is None or hi is None:
        raise PlanError(f"{where}: a pace step needs min_ms and max_ms, or a plan pace to default to")
    _check_pace_pair(lo, hi, where)
    return lo, hi


def _validate_capture(cap) -> None:
    if not isinstance(cap, list) or len(cap) > MAX_CAPTURE_ENTRIES:
        raise PlanError(f"capture must be a list of at most {MAX_CAPTURE_ENTRIES} {{url, method?, max?}}")
    for c in cap:
        if not isinstance(c, dict) or not isinstance(c.get("url"), str) or not c["url"] \
                or set(c) - {"url", "method", "max"}:
            raise PlanError("each capture entry is {url: <glob>, method?, max?}")
        if "method" in c and not (isinstance(c["method"], str) and c["method"].isalpha()):
            raise PlanError("capture method must be an HTTP method such as GET")
        m = c.get("max", CAPTURE_DEFAULT_MAX)
        if isinstance(m, bool) or not isinstance(m, int) or not 1 <= m <= MAX_CAPTURE_CALLS:
            raise PlanError(f"capture max must be 1..{MAX_CAPTURE_CALLS}")


def _validate_output(name: str, spec) -> None:
    if not isinstance(spec, dict):
        raise PlanError(f"output {name}: must be an object")
    if "object" in spec:
        if not isinstance(spec["object"], dict):
            raise PlanError(f"output {name}: object must be an object")
        for k, v in spec["object"].items():
            _validate_output(f"{name}.{k}", v)
        return
    if not any(k in spec for k in ("from", "first_of", "template", "value")):
        raise PlanError(f"output {name}: needs from, first_of, template, value or object")
    if spec.get("type", "str") not in OUTPUT_TYPES:
        raise PlanError(f"output {name}: type must be str, int, float, bool, list or dict")


def _validate_target(spec, where: str) -> None:
    alts = spec.get("any") if isinstance(spec, dict) and "any" in spec else spec if isinstance(spec, list) else [spec]
    if not isinstance(alts, list) or not alts:
        raise PlanError(f"{where}: a target is one locator, a list of alternatives, or {{any: [...], in: [...]}}")
    for a in alts:
        if not isinstance(a, dict) or sum(1 for k in LOCATOR_KEYS if k in a) != 1:
            raise PlanError(f"{where}: each target alternative needs exactly one of {', '.join(LOCATOR_KEYS)}")
    if isinstance(spec, dict) and "in" in spec:
        _validate_scope(spec["in"], where)


def _validate_scope(scope, where: str) -> None:
    if not isinstance(scope, list) or not all(
            isinstance(s, dict) and sum(1 for k in ("frame", "frame_url", "css") if k in s) == 1 for s in scope):
        raise PlanError(f"{where}: in must be a list of {{frame: css}} | {{frame_url: text}} | {{css, has?}}")


def _validate_cond(c, where: str) -> None:
    if not isinstance(c, dict):
        raise PlanError(f"{where}: a condition must be an object")
    known = {"visible", "hidden", "url_contains", "text_contains", "input", "var", "not", "any", "all"}
    if not known & c.keys():
        raise PlanError(f"{where}: condition needs one of {', '.join(sorted(known))}")
    for k in ("visible", "hidden"):
        if k in c:
            _validate_target(c[k], where)
    for k in ("not", "unless"):
        if k in c:
            _validate_cond(c[k], where)
    for k in ("any", "all"):
        for x in c.get(k) or []:
            _validate_cond(x, where)


def _validate_step(st, sid: str, ids: set, top: bool = False) -> None:
    if not isinstance(st, dict):
        raise PlanError(f"step {sid} is not an object")
    sid = st.get("id") or sid
    if top:
        if not isinstance(st.get("id"), str) or not st["id"] or st["id"] in ids:
            raise PlanError(f"step {sid}: top-level steps need a unique string id")
        ids.add(st["id"])
    t = st.get("type")
    if t not in STEP_TYPES:
        raise PlanError(f"step {sid}: unknown step type {t!r} (known: {', '.join(sorted(STEP_TYPES))})")
    if st.get("uses_ai") and t not in AI_STEP_TYPES:
        raise PlanError(f"step {sid}: only {', '.join(sorted(AI_STEP_TYPES))} steps may use AI")
    if st.get("commit") and (not top or t != "browser" or st.get("retry") or st.get("optional")):
        raise PlanError(f"step {sid}: commit goes on one top-level browser step, without retry or optional")
    r = st.get("retry")
    if r is not None and not (isinstance(r, dict) and isinstance(r.get("attempts", 1), int)
                              and 1 <= r.get("attempts", 1) <= MAX_STEP_ATTEMPTS):
        raise PlanError(f"step {sid}: retry.attempts must be 1..{MAX_STEP_ATTEMPTS}")
    if "when" in st:
        _validate_cond(st["when"], f"step {sid}.when")
    if "in" in st:
        _validate_scope(st["in"], f"step {sid}")
    if t == "browser":
        do = st.get("do")
        if do not in BROWSER_DO:
            raise PlanError(f"step {sid}: do must be one of {', '.join(sorted(BROWSER_DO))}")
        if do == "goto" and not isinstance(st.get("url"), str):
            raise PlanError(f"step {sid}: goto needs a url")
        if "encode" in st and (do != "goto" or not isinstance(st["encode"], bool)):
            raise PlanError(f"step {sid}: encode is true or false, on a goto step")
        if do in ("click", "fill", "select", "upload", "check"):
            _validate_target(st.get("target"), f"step {sid}")
        if do == "fill" and "value" not in st:
            raise PlanError(f"step {sid}: fill needs a value")
        if do == "select" and not ("label" in st or "value" in st):
            raise PlanError(f"step {sid}: select needs label or value")
        if do == "upload" and not (isinstance(st.get("file"), dict) and isinstance(st["file"].get("url"), str)):
            raise PlanError(f"step {sid}: upload needs file: {{url}}")
        if do == "press" and not isinstance(st.get("key"), str):
            raise PlanError(f"step {sid}: press needs a key")
        if do == "wait_for" and not ("target" in st or "load_state" in st):
            raise PlanError(f"step {sid}: wait_for needs a target or load_state")
        if do in ("press", "wait_for") and "target" in st:
            _validate_target(st["target"], f"step {sid}")
        if do == "wait" and not isinstance(st.get("ms"), int):
            raise PlanError(f"step {sid}: wait needs ms")
        if do == "scroll":
            px = st.get("px")
            if not (isinstance(px, list) and len(px) == 2 and all(_is_int(x) for x in px)
                    and 1 <= px[0] <= px[1] <= SCROLL_MAX_PX):
                raise PlanError(f"step {sid}: scroll needs px: [lo, hi] (1 <= lo <= hi <= {SCROLL_MAX_PX})")
            times = st.get("times", 1)
            if not _is_int(times) or not 1 <= times <= SCROLL_MAX_TIMES:
                raise PlanError(f"step {sid}: scroll times must be 1..{SCROLL_MAX_TIMES}")
            if "hover" in st and not (isinstance(st["hover"], str) and st["hover"].strip()):
                raise PlanError(f"step {sid}: hover is a css selector")
    elif t == "pace":
        for k in ("min_ms", "max_ms"):
            if k in st and (not _is_int(st[k]) or not PACE_MIN_MS <= st[k] <= PACE_MAX_MS):
                raise PlanError(f"step {sid}: {k} must be an integer from {PACE_MIN_MS} to {PACE_MAX_MS}")
    elif t == "collect":
        from scraper0.core import collectors
        collectors.validate({**st, "id": sid})
    elif t == "session":
        login = st.get("login")
        login_ok = isinstance(login, list) and bool(login) or ("sign_in" in st and login in (None, []))
        if not top or not isinstance(st.get("key"), str) or not login_ok:
            raise PlanError(f"step {sid}: a session is a top-level step with key and login steps "
                            "(login may be left out when it has sign_in)")
        _validate_cond(st.get("logged_in"), f"step {sid}.logged_in")
        if "sign_in" in st:
            _validate_sign_in(st["sign_in"], sid)
        for k, sub in enumerate(login or []):
            _validate_step(sub, f"{sid}.login.{k}", ids)
    elif t == "captcha":
        if st.get("uses_ai") is not True:
            raise PlanError(f"step {sid}: captcha steps can call AI and must declare \"uses_ai\": true")
        for key in ("image", "into"):
            _validate_target(st.get(key), f"step {sid}.{key}")
        if "refresh" in st:
            _validate_target(st["refresh"], f"step {sid}.refresh")
        if not isinstance(st.get("submit"), list) or not st["submit"]:
            raise PlanError(f"step {sid}: captcha needs submit steps")
        for k, sub in enumerate(st["submit"]):
            _validate_step(sub, f"{sid}.submit.{k}", ids)
        _validate_cond(st.get("success"), f"step {sid}.success")
        if not 1 <= int(st.get("attempts", 3)) <= MAX_CAPTCHA_ATTEMPTS:
            raise PlanError(f"step {sid}: attempts must be 1..{MAX_CAPTCHA_ATTEMPTS}")
        w = st.get("watch")
        if w is not None and not (isinstance(w, dict) and isinstance(w.get("url"), str)):
            raise PlanError(f"step {sid}: watch needs a url glob")
        from scraper0.core import captcha
        if (problem := captcha.validate(st, f"step {sid}")) is not None:
            raise PlanError(problem)
    elif t == "extract":
        if "target" in st:
            _validate_target(st["target"], f"step {sid}")
        if "labels" in st:
            lb = st["labels"]
            if not (isinstance(lb, dict) and isinstance(lb.get("container"), str)):
                raise PlanError(f"step {sid}: labels needs a container selector")
        elif not (isinstance(st.get("fields"), dict) and st["fields"]):
            raise PlanError(f"step {sid}: extract needs fields or labels")
        if "each" in st:
            if "labels" in st or not (isinstance(st.get("fields"), dict) and st["fields"]):
                raise PlanError(f"step {sid}: an each extract reads fields (not labels) from every match")
            if not _css_alts_ok(st["each"]):
                raise PlanError(f"step {sid}: each is a css selector or a list of alternative selectors")
            m = st.get("max", EACH_DEFAULT_MAX)
            if isinstance(m, bool) or not isinstance(m, int) or not 1 <= m <= EACH_MAX:
                raise PlanError(f"step {sid}: max must be 1..{EACH_MAX}")
        elif "max" in st:
            raise PlanError(f"step {sid}: max goes with each")
        for name, f in (st.get("fields") or {}).items():
            if not isinstance(f, dict) or not any(k in f for k in ("regex", "css", "json", "text", "page")):
                raise PlanError(f"step {sid}: field {name} needs regex, css, json, text or page")
            if "page" in f and (f["page"] not in PAGE_FIELDS or "each" in st):
                raise PlanError(f"step {sid}: field {name}: page is \"title\" or \"url\" (not in an each extract)")
            if "whitespace" in f and f["whitespace"] not in WHITESPACE:
                raise PlanError(f"step {sid}: field {name}: whitespace is \"collapse\" or \"lines\"")
            if "max_chars" in f and (not _is_int(f["max_chars"]) or not 1 <= f["max_chars"] <= MAX_CHARS_MAX):
                raise PlanError(f"step {sid}: field {name}: max_chars must be 1..{MAX_CHARS_MAX}")
            if "css" in f and not _css_alts_ok(f["css"]):
                raise PlanError(f"step {sid}: field {name}: css is a selector or a list of alternative selectors")
            if "url" in f and not isinstance(f["url"], bool):
                raise PlanError(f"step {sid}: field {name}: url is true or false")
            if "regex" in f:
                try:
                    re.compile(f["regex"])
                except re.error as e:
                    raise PlanError(f"step {sid}: field {name}: bad regex ({e})") from e
    elif t == "expect":
        _validate_cond({k: v for k, v in st.items() if k not in ("id", "type", "message", "when", "in")}, f"step {sid}")
    elif t == "any_of":
        alts = st.get("alternatives")
        if not isinstance(alts, list) or len(alts) < 2:
            raise PlanError(f"step {sid}: any_of needs at least two alternatives")
        for k, alt in enumerate(alts):
            for j, sub in enumerate(alt if isinstance(alt, list) else [alt]):
                if isinstance(sub, dict) and (sub.get("type") == "any_of" or sub.get("commit")):
                    raise PlanError(f"step {sid}: alternatives can't nest any_of or carry commit")
                _validate_step(sub, f"{sid}.{k}.{j}", ids)


def _css_alts_ok(v) -> bool:
    if isinstance(v, str):
        return bool(v.strip())
    return isinstance(v, list) and bool(v) and all(isinstance(x, str) and x.strip() for x in v)


def _validate_sign_in(si, sid: str) -> None:
    if not (isinstance(si, dict) and isinstance(si.get("url"), str) and isinstance(si.get("check_url"), str)
            and not set(si) - {"url", "check_url"}):
        raise PlanError(f"step {sid}: sign_in must be {{url, check_url}}")
    for k in ("url", "check_url"):
        if any(p != "site.base_url" for p in _PLACEHOLDER.findall(si[k])):
            raise PlanError(f"step {sid}: sign_in.{k} may use only {{site.base_url}}")
        if not si[k].startswith("{site.base_url}"):
            raise PlanError(f"step {sid}: sign_in.{k} must start with {{site.base_url}} (an on-site page)")


# ------------------------------------------------------------------ where a plan can run (P2.2)

def has_session(plan: dict) -> bool:
    return any(isinstance(st, dict) and st.get("type") == "session" for st in plan.get("steps") or [])


def _session_step(plan: dict) -> dict | None:
    return next((st for st in plan.get("steps") or [] if isinstance(st, dict) and st.get("type") == "session"), None)


def local_problem(plan: dict) -> str | None:
    """Why this plan cannot run on a person's local runner, or None when it can (A41)."""
    if not is_action_plan(plan):
        return "it is not an action plan"
    if plan.get("mode") != "lookup":
        return "it is a write plan (only lookups run on a local runner)"
    steps = list(_walk(plan.get("steps") or []))
    if any(st.get("type") == "captcha" for st in steps):
        return "it has a captcha step"
    if uses_ai(plan) or any(st.get("uses_ai") for st in steps):
        return "it uses AI"
    auth = plan.get("auth")
    if isinstance(auth, dict) and (auth.get("fields") or auth.get("required")):
        return "it asks for credentials (auth); a local runner signs in with the person's own browser"
    if any(st.get("type") == "browser" and st.get("do") == "upload" for st in steps):
        return "it has an upload step"
    sess = _session_step(plan)
    if sess is not None and not isinstance(sess.get("logged_in"), dict):
        return "its session step has no logged_in check"
    return None


def cloud_problem(plan: dict) -> str | None:
    """Why this plan cannot run on the cloud, or None when it can: a session that has a sign_in descriptor and no
    login steps can sign in only on a person's machine."""
    if isinstance(plan, dict) and any(st.get("type") == "collect" for st in _walk(plan.get("steps") or [])):
        return "it has a collect step (local runners only)"
    sess = _session_step(plan) if isinstance(plan, dict) else None
    if sess is not None and "sign_in" in sess and not sess.get("login"):
        return "it can sign in only on a person's machine"
    return None


_LEVEL2_PLAN_KEYS = ("pace", "safety", "run_timeout_s", "inputs_one_of")
_LEVEL2_FIELD_KEYS = ("whitespace", "max_chars", "page")


def _output_uses_level2(spec) -> bool:
    if not isinstance(spec, dict):
        return False
    for s in spec.values():
        if not isinstance(s, dict):
            continue
        if "object" in s and _output_uses_level2(s["object"]):
            return True
        if s.get("type") == "dict":
            return True
        paths = [s["from"]] if isinstance(s.get("from"), str) else []
        paths += [x for x in s.get("first_of") or [] if isinstance(x, str)]
        if any(x == "usage" or x.startswith("usage.") for x in paths):
            return True
        if isinstance(s.get("template"), str) and "{usage." in s["template"]:
            return True
    return False


def plan_level(plan: dict) -> int:
    """2 when the plan uses any Phase 3 addition (P3.4), else 1. Only an agent that declares level 2 runs it."""
    if not isinstance(plan, dict):
        return 1
    if any(k in plan for k in _LEVEL2_PLAN_KEYS):
        return 2
    for spec in (plan.get("inputs") or {}).values():
        if isinstance(spec, dict) and ("minimum" in spec or "maximum" in spec):
            return 2
    for st in _walk(plan.get("steps") or []):
        t = st.get("type")
        if t in ("pace", "collect") or (t == "browser" and st.get("do") == "scroll"):
            return 2
        if t == "extract":
            for f in (st.get("fields") or {}).values():
                if isinstance(f, dict) and any(k in f for k in _LEVEL2_FIELD_KEYS):
                    return 2
    return 2 if _output_uses_level2(plan.get("output")) else 1


def _site_ctx(site: dict | None) -> dict | None:
    if site is None:
        return None
    if not isinstance(site, dict) or not isinstance(site.get("base_url"), str) or not site["base_url"]:
        raise PlanError("site must be {base_url}")
    return {**site, "base_url": site["base_url"].rstrip("/")}


def sign_in_descriptor(plan: dict, base_url: str) -> dict | None:
    """{"sign_in_url", "check_url", "logged_in"} of the plan's session, its URLs rendered with site.base_url; None
    when the plan has no session step or the session has no sign_in. The condition is returned as written
    (`check_condition` renders it, given the same site)."""
    sess = _session_step(plan) if isinstance(plan, dict) else None
    si = (sess or {}).get("sign_in")
    if not isinstance(si, dict) or not isinstance(sess.get("logged_in"), dict):
        return None
    ctx = {"site": _site_ctx({"base_url": base_url})}
    try:
        urls = {k: render(si[k], ctx) for k in ("url", "check_url")}
    except (PlanError, KeyError, TypeError):
        return None
    if not all(isinstance(u, str) for u in urls.values()):
        return None
    return {"sign_in_url": urls["url"], "check_url": urls["check_url"], "logged_in": json.loads(json.dumps(sess["logged_in"]))}


def render_url(template: str, ctx: dict, encode: bool = False) -> str:
    """A goto URL: plain substitution, and with `encode` every value from input.*, vars.* or output.* is
    percent-encoded (quote(str(v), safe="")); site.*, today and the literal text are not."""
    if not encode:
        return str(render(template, ctx))

    def sub(m):
        path = m.group(1)
        v = lookup_path(ctx, path)
        if v is None:
            raise MissingValue(f"no value for {{{path}}}")
        if path.split(".", 1)[0] in ("input", "vars", "output"):
            return quote(str(v), safe="")
        return str(v)
    return _PLACEHOLDER.sub(sub, template)


def _gotos(steps):
    """Every goto step the runner may run locally: top level, any_of alternatives; not session login steps."""
    for st in steps:
        if not isinstance(st, dict):
            continue
        if st.get("type") == "browser" and st.get("do") == "goto":
            yield st
        for alt in st.get("alternatives") or []:
            yield from _gotos(alt if isinstance(alt, list) else [alt])


def static_goto_urls(plan: dict, input: dict, site: dict) -> list[str]:
    """The goto URLs whose templates use only site.*, input.* and {today}, rendered (encode applied), in plan
    order without repeats: what the server checks against the site before it queues a local job. A goto whose
    value is missing (an optional input left out) is left out."""
    ctx = {"input": dict(input or {}), "site": _site_ctx(site), "today": today_ist()}
    out: list[str] = []
    for st in _gotos(plan.get("steps") or []):
        tpl = st.get("url")
        if not isinstance(tpl, str):
            continue
        if any(not (p == "today" or p.startswith(("site.", "input."))) for p in _PLACEHOLDER.findall(tpl)):
            continue
        try:
            url = render_url(tpl, ctx, bool(st.get("encode")))
        except PlanError:
            continue
        if url not in out:
            out.append(url)
    return out


def _attempts(st: dict) -> int:
    r = st.get("retry")
    try:
        return max(1, min(int((r or {}).get("attempts", 1)), MAX_STEP_ATTEMPTS)) if not st.get("commit") else 1
    except (TypeError, ValueError, AttributeError):
        return 1


def nav_upper_bound(plan: dict, input: dict, site: dict) -> int:
    """The page loads one run can make: every goto whose URL renders from site.*, input.* and {today} (a goto left
    out for a missing optional input, or skipped by a `when` on a missing input, does not count), plus every goto
    whose template uses vars.* or output.*; each goto times its retry attempts; at least 1."""
    ctx = {"input": dict(input or {}), "site": _site_ctx(site), "today": today_ist()}
    n = 0
    for st in _gotos(plan.get("steps") or []):
        tpl = st.get("url")
        if not isinstance(tpl, str):
            continue
        when = st.get("when")
        if isinstance(when, dict) and set(when) == {"input"} and ctx["input"].get(when["input"]) in (None, ""):
            continue
        names = _PLACEHOLDER.findall(tpl)
        if any(p.startswith(("vars.", "output.")) for p in names):
            n += _attempts(st)
            continue
        if any(not (p == "today" or p.startswith(("site.", "input."))) for p in names):
            n += _attempts(st)              # anything else the runner might render: counted, to be safe
            continue
        try:
            render_url(tpl, ctx, bool(st.get("encode")))
        except PlanError:
            continue
        n += _attempts(st)
    return max(1, n)


# ------------------------------------------------------------------ inputs and schemas

def check_inputs(plan: dict, input: dict | None, auth: dict | None) -> tuple[dict, dict]:
    """Validate and normalise the caller's input and auth against the plan → (input, auth). PlanError names
    every problem; nothing has touched the site yet."""
    input, errors, out = dict(input or {}), [], {}
    for name, spec in (plan.get("inputs") or {}).items():
        v = input.get(name)
        if v is None or v == "":
            if spec.get("required"):
                errors.append(f"{name}: required")
            elif "default" in spec:
                out[name] = spec["default"]
            continue
        t = spec.get("type", "string")
        if t == "string":
            if isinstance(v, (int, float)) and not isinstance(v, bool) and spec.get("coerce"):
                v = str(v)
            if not isinstance(v, str):
                errors.append(f"{name}: not a valid string")
                continue
            v = v.strip() if spec.get("strip", True) else v
            if isinstance(spec.get("normalize"), dict):
                if not v.strip():                # whitespace-only is missing, not malformed
                    if spec.get("required"):
                        errors.append(f"{name}: required")
                    elif "default" in spec:
                        out[name] = spec["default"]
                    continue
                pat = spec["normalize"]["pattern"]
                norm = _normalized(pat, v.strip())   # always the trimmed value
                # a value whose normal form would normalise again differently is refused, so the server and the
                # runner (which runs check_inputs again on the queued input) can never see different values
                if norm is None or _normalized(pat, norm) != norm:
                    errors.append(f"{name}: invalid value")
                    continue
                v = norm
            if "pattern" in spec and not re.fullmatch(spec["pattern"], v):
                errors.append(f"{name}: invalid value")
                continue
            if len(v) > int(spec.get("max_length", 5000)):
                errors.append(f"{name}: too long")
                continue
            if spec.get("format") == "url" and urlsplit(v).scheme not in ("http", "https"):
                errors.append(f"{name}: must be an http(s) URL")
                continue
        elif t in ("number", "integer"):
            if isinstance(v, str) and spec.get("coerce"):
                try:
                    v = float(v) if t == "number" else int(v)
                except ValueError:
                    pass
            if isinstance(v, bool) or not isinstance(v, (int, float)) or (t == "integer" and not isinstance(v, int)):
                errors.append(f"{name}: not a valid {t}")
                continue
            lo, hi = spec.get("minimum"), spec.get("maximum")
            if (lo is not None and v < lo) or (hi is not None and v > hi):
                if lo is not None and hi is not None:
                    errors.append(f"{name}: must be from {lo} to {hi}")
                elif lo is not None:
                    errors.append(f"{name}: must be at least {lo}")
                else:
                    errors.append(f"{name}: must be at most {hi}")
                continue
        elif not isinstance(v, bool):
            errors.append(f"{name}: not a valid boolean")
            continue
        if "enum" in spec and v not in spec["enum"]:
            errors.append(f"{name}: must be one of {spec['enum']}")
            continue
        out[name] = v
    for group in plan.get("inputs_one_of") or []:
        given = [n for n in group if input.get(n) not in (None, "")
                 and not (isinstance(input.get(n), str) and not input[n].strip())]
        if not given:
            errors.append(f"one of {', '.join(group)} is required")
        elif len(given) > 1:
            errors.append(f"only one of {', '.join(group)} may be given")
    a = plan.get("auth") or {}
    auth_out = {}
    for f in a.get("fields") or []:
        v = (auth or {}).get(f)
        if isinstance(v, str) and v:
            auth_out[f] = v
        elif a.get("required"):
            errors.append(f"auth.{f}: required")
    if errors:
        raise PlanError("invalid input: " + "; ".join(errors))
    return out, auth_out


_JSON_TYPE = {"str": "string", "int": "integer", "float": "number", "bool": "boolean", "dict": "object"}


def schemas(plan: dict) -> tuple[dict, dict]:
    """(input_schema, output_schema) of the action's v2 call, derived from the plan."""
    props, required = {}, []
    for name, spec in (plan.get("inputs") or {}).items():
        t = spec.get("type", "string")
        p: dict = {"type": [t, "number"] if t == "string" and spec.get("coerce") else t}
        for k in ("pattern", "enum", "description", "default", "format", "minimum", "maximum"):
            if k in spec:
                p[k] = spec[k]
        if spec.get("required"):
            required.append(name)
        else:
            p["type"] = (p["type"] if isinstance(p["type"], list) else [p["type"]]) + ["null"]
        props[name] = p
    body: dict = {"input": {"type": "object", "properties": props, "required": required}}
    req = ["input"]
    a = plan.get("auth") or {}
    if a.get("fields"):
        body["auth"] = {"type": "object", "properties": {f: {"type": "string"} for f in a["fields"]},
                        "required": list(a["fields"]) if a.get("required") else []}
        if a.get("required"):
            req.append("auth")
    if plan.get("mode") == "write":
        body["force"] = {"type": "boolean", "default": False}
        body["timeout_s"] = {"type": "number", "default": 300}
    else:
        body["timeout_s"] = {"type": "number", "default": 60, "maximum": 300}

    def out_schema(spec: dict) -> dict:
        if "object" in spec:
            return {"type": "object", "properties": {k: out_schema(v) for k, v in spec["object"].items()}}
        if "map" in spec:
            return {"enum": sorted(set(spec["map"].values()))}
        if spec.get("type") == "list":
            return {"type": "array" if spec.get("required") else ["array", "null"], "items": {"type": "object"}}
        t = _JSON_TYPE[spec.get("type", "str")]
        return {"type": t if spec.get("required") else [t, "null"]}
    return ({"type": "object", "properties": body, "required": req},
            {"type": "object", "properties": {k: out_schema(v) for k, v in plan["output"].items()}})


def example_input(plan: dict) -> dict:
    """Placeholder values for the contract's curl."""
    out = {}
    for name, spec in (plan.get("inputs") or {}).items():
        t = spec.get("type", "string")
        out[name] = spec.get("example", f"<{name}>" if t == "string" else 0 if t != "boolean" else False)
    return out


# ------------------------------------------------------------------ output

def build_output(spec: dict, ctx: dict) -> dict:
    return {name: _output_value(name, s, ctx) for name, s in spec.items()
            if not (s.get("omit_if_missing") and _output_value(name, dict(s, required=False), ctx) is None)}


def lenient_output(spec: dict, ctx: dict) -> dict:
    """The output built from what a stopped run gathered: `required` not enforced, a value that cannot be built
    left null (P3.4, partial output)."""
    out: dict = {}
    for name, s in (spec or {}).items():
        if not isinstance(s, dict):
            continue
        try:
            v = lenient_output(s["object"], ctx) if "object" in s else _output_value(name, dict(s, required=False), ctx)
        except Exception:  # noqa: BLE001 — a value that cannot be built is null
            v = None
        if v is None and s.get("omit_if_missing"):
            continue
        out[name] = v
    return out


def _output_value(name: str, spec: dict, ctx: dict):
    if "object" in spec:
        return build_output(spec["object"], ctx)
    v = None
    if "value" in spec:
        v = spec["value"]
    elif "template" in spec:
        try:
            v = render(spec["template"], ctx)
        except MissingValue:
            v = None
    else:
        for path in ([spec["from"]] if "from" in spec else spec.get("first_of") or []):
            v = lookup_path(ctx, path)
            if v not in (None, ""):
                break
            v = None
    if isinstance(v, str):
        v = v.strip()
    if v in (None, ""):
        if spec.get("required"):
            raise PlanError(spec.get("message") or f"{name} was not found on the page")
        return None
    if "map" in spec:
        table = {str(k).lower(): val for k, val in spec["map"].items()}
        key = str(v).lower()
        if key not in table:
            raise PlanError((spec.get("unknown_message") or f"unexpected {name}: {{value}}").replace("{value}", key))
        return table[key]
    t = spec.get("type", "str")
    if t == "list":
        if not isinstance(v, list):
            raise PlanError(f"{name}: expected a list, got {type(v).__name__}")
        return v
    if t == "dict":
        if not isinstance(v, dict):
            raise PlanError(f"{name}: expected an object, got {type(v).__name__}")
        return v
    try:
        if t == "int":
            return int(str(v).strip())
        if t == "float":
            return float(str(v).strip())
        if t == "bool":
            return bool(v)
    except ValueError as e:
        raise PlanError(f"{name}: {v!r} is not a valid {t}") from e
    return v if not isinstance(v, (dict, list)) else v


# ------------------------------------------------------------------ helpers

def glob_re(pattern: str) -> re.Pattern:
    """A URL glob as Playwright writes them: ** = anything, * = anything but '/'."""
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out)


def download_to_temp(url: str, allow: Callable[[str], bool] | None = None, max_bytes: int | None = None,
                     exts: tuple[str, ...] = UPLOAD_EXTS, default_ext: str = ".jpg") -> str:
    """Download `url` into a temp file for an upload step; every redirect hop passes the SSRF guard and the size
    is capped. → path (the runner deletes it)."""
    import httpx

    from scraper0.core.urls import is_public_url
    allow = allow or is_public_url
    if max_bytes is None:
        from scraper0.config import get_settings
        max_bytes = get_settings().max_upload_mb * 1024 * 1024
    current = url
    try:
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            for _ in range(6):
                if urlsplit(current).scheme not in ("http", "https") or not allow(current):
                    raise PlanError("the file URL must be a public http(s) URL")
                with client.stream("GET", current) as resp:
                    if resp.is_redirect and resp.headers.get("location"):
                        current = urljoin(current, resp.headers["location"])
                        continue
                    if resp.status_code != 200:
                        raise PlanError(f"could not download the file (HTTP {resp.status_code})")
                    ext = os.path.splitext(os.path.basename(urlsplit(current).path))[1].lower()
                    fd, path = tempfile.mkstemp(prefix="s0_upload_", suffix=ext if ext in exts else default_ext)
                    size = 0
                    try:
                        with os.fdopen(fd, "wb") as f:
                            for chunk in resp.iter_bytes(65536):
                                size += len(chunk)
                                if size > max_bytes:
                                    raise PlanError("the file is too large")
                                f.write(chunk)
                    except BaseException:
                        os.unlink(path)
                        raise
                    return path
            raise PlanError("the file URL redirected too many times")
    except httpx.HTTPError as e:
        raise PlanError(f"could not download the file: {type(e).__name__}") from e


class _CountingAI:
    """The AI handle a captcha step gets: counts every call into the step's account."""

    def __init__(self, ai, account: dict, stats: ActionStats):
        self._ai, self._acct, self._stats = ai, account, stats

    def vision(self, prompt: str, image: bytes, mime: str = "image/png") -> str:
        if self._ai is None:
            raise RuntimeError("no AI client")
        before = getattr(self._ai, "calls", 0)
        try:
            return self._ai.vision(prompt, image, mime)
        finally:
            n = max(1, getattr(self._ai, "calls", before + 1) - before)
            usage = getattr(self._ai, "last_usage", None) or {}
            tokens = int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))
            self._acct["calls"] += n
            self._acct["tokens"] += tokens
            self._stats.ai_calls += n
            self._stats.ai_tokens += tokens

    def text(self, prompt: str) -> str:
        raise RuntimeError("captcha steps only read images")


# ------------------------------------------------------------------ runner

@dataclass
class ActionStats:
    outcomes: dict = field(default_factory=dict)       # step id → ok | skipped | failed
    alternatives: dict = field(default_factory=dict)   # any_of step id → index of the alternative that worked
    targets: dict = field(default_factory=dict)        # step id → index of the target alternative that matched (>0 only)
    retries: dict = field(default_factory=dict)        # step id → retries used
    captcha: dict = field(default_factory=dict)        # step id → {"attempts", "ai_calls"}
    ai_calls: int = 0
    ai_tokens: int = 0
    ai: dict = field(default_factory=dict)             # step id → {"calls", "tokens"}
    session: dict = field(default_factory=dict)        # {"reused": bool, "logged_in": bool}
    committed: bool = False
    failed_step: str | None = None
    ms: int = 0

    def as_dict(self) -> dict:
        return {"outcomes": self.outcomes, "alternatives": self.alternatives, "targets": self.targets,
                "retries": self.retries, "captcha": self.captcha, "ai_calls": self.ai_calls,
                "ai_tokens": self.ai_tokens, "ai_by_step": self.ai, "session": self.session,
                "committed": self.committed, "failed_step": self.failed_step, "ms": self.ms}


@dataclass
class CollectEnv:
    """What a collector gets (P3.4); every callable runs on the browser thread."""
    page: object
    base_url: str
    page_url: str                          # the URL of the run's last goto
    today: date
    limits: dict[str, int]
    selectors: dict
    pace: Callable[[str], None]            # "action" | "short"; PlanError("…ran out of time"); stops on cancel
    jitter_ms: Callable[[int], int]        # base × U(0.6, 1.6) × pace_scale
    randint: Callable[[int, int], int]
    wheel: Callable[[int], None]           # one eased scroll gesture of about px pixels; latch between steps; a scroll
    wait_ms: Callable[[int], None]         # a short wait that pumps page events; latch checked after it
    checkpoint: Callable[[], None]         # latch, then the full safety check of the page as it is (LocalStop)
    latch: Callable[[], None]              # latch only (cheap; for polls)
    count: Callable[[str], None]           # "expands" | "menus"
    time_left: Callable[[], float]         # seconds before the run's own deadline
    note: Callable[[str, dict], None]      # a progress note (redacted and sent by the agent)
    publish: Callable[[dict], None]        # the result so far: vars[into] when the run stops early


def shape_text(v, f: dict):
    """An extract field's `whitespace` and `max_chars` applied to a string value (others unchanged)."""
    if not isinstance(v, str):
        return v
    ws = f.get("whitespace")
    if ws == "collapse":
        v = " ".join(v.split())
    elif ws == "lines":
        lines: list[str] = []
        for line in v.splitlines():
            line = " ".join(line.split())
            if line and (not lines or lines[-1] != line):
                lines.append(line)
        v = "\n".join(lines)
    if f.get("max_chars"):
        v = v[: int(f["max_chars"])]
    return v


class ActionRunner:
    """Executes one validated action plan in a browser. `run(browser, allowed)` (the cloud: a new context) or
    `run_in_context(context, allowed)` (a local runner: one tab of the person's persistent profile) must be called
    on the browser thread. `ai` is reachable only from captcha steps.

    Local-run options: `site` = {"base_url"} for {site.base_url}; `login="report"` makes a failed session check
    raise LocalStop("runner_needs_login") instead of running login steps; `on_goto(step id, url)` runs before each
    goto and may raise LocalStop; `after_goto(step id, url, page.url)` runs after each goto and once more when the
    plan ends (step id None), before the output is built.

    Phase 3 (P3.4): `budget_page_loads` (None: no budget) stops a local run with LocalStop("page_budget") at a goto
    beyond it; `pace_scale` (clamped to [0.01, 1.0]) multiplies every pace and jitter; `rng` makes the waits
    repeatable. `usage` = {"page_loads", "scrolls", "expands", "menus"} is set however the run ends."""

    final_url: str | None
    calls: list[dict]
    _local = False                  # class defaults: _PageCondition skips __init__
    _guard = None
    cancelled = False

    def __init__(self, plan: dict, input: dict | None = None, auth: dict | None = None, *, ai=None, state=None,
                 progress: Callable[[str, dict], None] | None = None, on_commit: Callable[[], None] | None = None,
                 solver: Callable | None = None, download: Callable[[str], str] | None = None,
                 timeout_ms: int | None = None, deadline_s: float | None = None, site: dict | None = None,
                 login: str = "run", on_goto: Callable[[str, str], None] | None = None,
                 after_goto: Callable[[str, str, str], None] | None = None,
                 budget_page_loads: int | None = None, pace_scale: float = 1.0, rng: random.Random | None = None):
        validate(plan)
        if login not in LOGIN_MODES:
            raise PlanError(f"login must be one of {', '.join(LOGIN_MODES)}")
        self.plan = plan
        self.site = _site_ctx(site)
        self.login_mode = login
        self.on_goto, self.after_goto = on_goto, after_goto
        self.final_url = None
        self.calls = []
        self._last_goto: str | None = None
        self.input, self.auth = check_inputs(plan, input, auth)
        self._ai = ai if uses_ai(plan) else None
        self.state = state                      # StateStore-like (get/set/delete), encrypted at rest; None = no reuse
        self.progress = progress or (lambda message, data=None: None)
        self.on_commit = on_commit
        self._solver = solver
        self._download = download
        self._timeout = min(int(timeout_ms or plan.get("timeout_ms") or DEFAULT_TIMEOUT_MS), MAX_TIMEOUT_MS)
        self._deadline = time.monotonic() + deadline_s if deadline_s else None
        self.cancelled = False
        self.stats = ActionStats()
        self.ctx = {"input": self.input, "auth": self.auth, "vars": {}, "output": {}, "today": today_ist()}
        if self.site is not None:
            self.ctx["site"] = self.site
        self._secrets = sorted({str(v) for v in self.auth.values() if len(str(v)) >= 3}, key=len, reverse=True)
        self._tmp: list[str] = []
        self._block = [glob_re(p) for p in plan.get("block") or []]
        self._session_step = next((st for st in plan["steps"] if st["type"] == "session"), None)
        if budget_page_loads is not None and (isinstance(budget_page_loads, bool) or not isinstance(budget_page_loads, int)
                                              or budget_page_loads < 0):
            raise PlanError("budget_page_loads must be a non-negative integer or None")
        self.budget_page_loads = budget_page_loads
        from scraper0.core.pace import Pacer, clamp_scale
        self.pace_scale = clamp_scale(pace_scale)
        self._rng = rng if rng is not None else random.Random()
        pace = plan.get("pace")
        self._pacer = Pacer(pace["min_ms"], pace["max_ms"], self._rng, self.pace_scale) if isinstance(pace, dict) else None
        self._aux = Pacer(PACE_MIN_MS, PACE_MIN_MS, self._rng, self.pace_scale)     # jitter and scroll gestures
        self._new_usage()

    def _new_usage(self) -> None:
        self.usage = {k: 0 for k in USAGE_KEYS}
        self.ctx["usage"] = self.usage

    # -------------------------------------------------------------- entry
    def run(self, browser, allowed: Callable[[str], bool]) -> dict:
        t0 = time.monotonic()
        self._allowed = allowed
        self._local, self._guard = False, None
        self._new_usage()
        storage = self._load_session()
        kw = {"viewport": {"width": 1280, "height": 1600}, "locale": "en-IN", "timezone_id": "Asia/Kolkata"}
        context = browser.new_context(storage_state=storage, **kw) if storage else browser.new_context(**kw)
        self.stats.session = {"reused": False, "logged_in": False} if self._session_step else {}
        self._had_state = storage is not None
        try:
            def guard(route):
                url = route.request.url
                if any(p.search(url) for p in self._block) or not allowed(url):
                    route.abort()
                else:
                    route.continue_()
            context.route("**/*", guard)
            self.context = context
            self.page = context.new_page()
            self._steps(self.plan["steps"])
            out = build_output(self.plan["output"], self.ctx)
            self.ctx["output"] = out
            return out
        except LocalStop:
            raise
        except PlanError as e:
            raise PlanError(self._scrub(str(e))) from None
        finally:
            self.stats.ms = int((time.monotonic() - t0) * 1000)
            for p in self._tmp:
                try:
                    os.unlink(p)
                except OSError:
                    pass
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass

    def run_in_context(self, context, allowed: Callable[[str], bool]) -> dict:
        """A local run: ONE new tab of an existing (persistent) context — no storage state, no state store, no new
        context. The tab is routed with the plan's `block` globs and `allowed`; it (and any popup it opened) is
        closed at the end, the context is not. Sets .final_url and .calls (the PlanCalls kept by `capture`).
        LocalStop reaches the caller unchanged; any other failure is a PlanError."""
        t0 = time.monotonic()
        self._allowed = allowed
        self.state = None
        self._had_state = True                  # the profile is the session
        self.stats.session = {"reused": False, "logged_in": False} if self._session_step else {}
        self.final_url, self.calls = None, []
        self._local = True
        self._new_usage()
        self._guard = None
        if isinstance(self.plan.get("safety"), dict) and self.site is not None:
            from scraper0.core import safety
            self._guard = safety.Guard(self.plan["safety"], self.site["base_url"])
        page = None
        popups: list = []
        try:
            page = context.new_page()
            self.context, self.page = context, page
            if self._guard is not None:
                self._guard.attach(context, page)

            def guard(route):
                url = route.request.url
                if any(p.search(url) for p in self._block) or not allowed(url):
                    route.abort()
                else:
                    route.continue_()
            page.route("**/*", guard)
            page.on("popup", lambda p: popups.append(p))     # a bound builtin is not a valid handler
            if self.plan.get("capture") and self.site is not None:
                page.on("response", self._capture_handler())
            self._steps(self.plan["steps"])
            if self._guard is not None:          # a latch after the last check (an optional step that failed)
                self._guard.check_latch(page)
            if self.after_goto is not None:
                self.after_goto(None, self._last_goto or "", page.url)
            out = build_output(self.plan["output"], self.ctx)
            self.ctx["output"] = out
            return out
        except LocalStop as e:
            stop = self._latched_stop(e.step) if e.code == "cancelled" else None
            if stop is not None:                # a latched safety page outranks a cancel: the cool-down is set
                self._attach_partial(stop)
                raise stop from None
            self._attach_partial(e)
            raise
        except PlanError as e:
            # any terminal failure (a step's error, the deadline, a cancel) after a safety page latched is that
            # safety stop: the server sets the site's cool-down from its code
            stop = self._latched_stop(self.stats.failed_step)
            if stop is None and self.cancelled:  # a cancel noticed by a wait or a lookup: a stop, with what was read
                stop = LocalStop("cancelled", CANCEL_MESSAGE, step=self.stats.failed_step)
            if stop is not None:
                self._attach_partial(stop)
                raise stop from None
            raise PlanError(self._scrub(str(e))) from None
        finally:
            self.stats.ms = int((time.monotonic() - t0) * 1000)
            if self._guard is not None:
                self._guard.detach()
            if page is not None:
                try:
                    self.final_url = page.url
                except Exception:  # noqa: BLE001
                    pass
            for p in [*popups, page]:
                if p is None:
                    continue
                try:
                    p.close()
                except Exception:  # noqa: BLE001
                    pass

    def _latched_stop(self, step: str | None) -> "LocalStop | None":
        """Local runs: the LocalStop of a safety page that already latched (else None), located at `step`."""
        if not self._local or self._guard is None or self._guard.latched is None:
            return None
        stop = self._guard.stop(*self._guard.latched, page=self.page)
        stop.step = step
        return stop

    def _attach_partial(self, e: LocalStop) -> None:
        """A stop after a page loaded carries the output built leniently from what was gathered."""
        if e.code not in PARTIAL_CODES or e.partial is not None or self.usage.get("page_loads", 0) <= 0:
            return
        try:
            e.partial = lenient_output(self.plan["output"], self.ctx)
        except Exception:  # noqa: BLE001 — no partial rather than a different failure
            e.partial = None

    def _capture_handler(self) -> Callable:
        """page.on("response") for `capture`: keeps responses to same-site requests matching an entry's glob and
        method, at most `max` per entry and MAX_CAPTURE_CALLS in all; a body over MAX_CAPTURE_BODY is null.
        Only method, url, status, content type and response text are kept: no headers, no request body."""
        from scraper0.core.urls import same_site_url
        entries = [(glob_re(c["url"]), str(c.get("method", "GET")).upper(), int(c.get("max", CAPTURE_DEFAULT_MAX)))
                   for c in self.plan["capture"]]
        counts = [0] * len(entries)
        # slots are reserved before the body is read: response.body() lets other handlers run meanwhile, so
        # checking len(self.calls) alone would let several of them past the cap
        taken = [len(self.calls)]
        base = self.site["base_url"]

        def handle(response):
            if taken[0] >= MAX_CAPTURE_CALLS:
                return
            try:
                req = response.request
                url, method = req.url, req.method.upper()
                k = next((i for i, (rx, m, mx) in enumerate(entries)
                          if m == method and counts[i] < mx and rx.fullmatch(url)), None)
                if k is None:
                    return
                try:
                    same_site_url(url, base)
                except ValueError:
                    return
                counts[k] += 1
                taken[0] += 1
                body: str | None
                try:
                    raw = response.body()
                    body = None if len(raw) > MAX_CAPTURE_BODY else raw.decode("utf-8", "replace")
                except Exception:  # noqa: BLE001 — a redirect or an evicted body: kept without it
                    body = None
                ctype = (response.headers.get("content-type") or "").split(";")[0].strip()
                self.calls.append({"method": method, "url": url, "status": int(response.status),
                                   "content_type": ctype, "response": body})
            except Exception as e:  # noqa: BLE001 — capture never breaks the run
                log.info("action_capture_skipped", error=type(e).__name__)
        return handle

    # -------------------------------------------------------------- step loop
    def _steps(self, steps: list[dict], prefix: str = "") -> None:
        for i, st in enumerate(steps):
            self._one(st, st.get("id") or f"{prefix}{i}")

    def _one(self, st: dict, sid: str) -> None:
        failed_before = self.stats.failed_step
        try:
            self._poll()                         # local: a cancel or a latched safety page stops before the step
        except LocalStop as stop:
            if stop.step is None and stop.code != "cancelled":
                stop.step = sid
            raise
        if self.cancelled or (self._deadline and time.monotonic() > self._deadline):
            raise PlanError("the run was stopped: it ran out of time")
        if "when" in st and not self._cond(st["when"], wait=False):
            self.stats.outcomes[sid] = "skipped"
            return
        if st.get("note"):
            self.progress(str(st["note"]), {"step": sid})
        if st.get("commit"):
            if "target" in st:                   # the control must be there first: a missing one is a clean failure
                try:
                    self._find(st["target"], st.get("in"), sid, st.get("state", "visible"), self._t(st))
                except PlanError as e:
                    self.stats.outcomes[sid] = "failed"
                    self.stats.failed_step = sid
                    located = PlanError(f"step {sid}: {st.get('message') or e}")
                    located._located = True
                    raise located from None
            self.stats.committed = True          # persisted by the caller before the step runs
            if self.on_commit:
                self.on_commit()
        attempts = 1 if st.get("commit") else min(int((st.get("retry") or {}).get("attempts", 1)), MAX_STEP_ATTEMPTS)
        for n in range(attempts):
            try:
                self._exec(st, sid)
                self.stats.outcomes[sid] = "ok"
                return
            except LocalStop as stop:            # a runner stop: never retried, skipped, re-worded or wrapped
                self.stats.outcomes[sid] = "failed"
                self.stats.failed_step = self.stats.failed_step or sid
                if stop.step is None:
                    stop.step = sid
                raise
            except PlanError as e:
                err = e
            except Exception as e:  # noqa: BLE001 — Playwright errors: keep the first line, never the call log
                err = PlanError(self._scrub(str(e).strip().splitlines()[0][:300] if str(e).strip() else type(e).__name__))
            stop = self._latched_stop(sid)       # a safety page latched before the failure: never retried or skipped
            if stop is not None:
                self.stats.outcomes[sid] = "failed"
                self.stats.failed_step = self.stats.failed_step or sid
                raise stop from None
            if n + 1 < attempts:
                self.stats.failed_step = failed_before
                self.stats.retries[sid] = self.stats.retries.get(sid, 0) + 1
                self.page.wait_for_timeout(min(int(float((st.get("retry") or {}).get("backoff_s", 1)) * 1000), MAX_WAIT_MS))
                continue
            if st.get("message") and not getattr(err, "_located", False) and not getattr(err, "_worded", False):
                err = PlanError(str(st["message"]))          # the plan's own wording for this failure
            if st.get("optional"):
                self.stats.failed_step = failed_before
                self.stats.outcomes[sid] = "skipped"
                log.info("action_step_skipped", step=sid, error=self._scrub(str(err))[:200])
                return
            self.stats.outcomes[sid] = "failed"
            self.stats.failed_step = self.stats.failed_step or sid
            if getattr(err, "_located", False):
                raise err
            msg = f"step {sid}: {err}"
            if self.stats.committed:             # the outcome is unknown: quote the page, so it can be judged
                shown = self._shown(getattr(err, "_seen", None))
                if shown:
                    msg += f' — the page shows: "{shown}"'
            located = PlanError(msg)
            located._located = True
            raise located

    def _exec(self, st: dict, sid: str) -> None:
        t = st["type"]
        if t == "browser":
            self._browser(st, sid)
        elif t == "session":
            self._session(st, sid)
        elif t == "captcha":
            self._captcha(st, sid)
        elif t == "extract":
            self._extract(st, sid)
        elif t == "pace":
            self._pace_step(st)
        elif t == "collect":
            self._collect(st, sid)
        elif t == "expect":
            cond = {k: v for k, v in st.items() if k not in ("id", "type", "message", "when", "in", "note")}
            if not self._cond(cond, scope=st.get("in")):
                raise _worded(st.get("message") or "the page is not in the expected state")
        elif t == "any_of":
            errors, before = [], self.stats.failed_step
            for k, alt in enumerate(st["alternatives"]):
                try:
                    self._steps(alt if isinstance(alt, list) else [alt], prefix=f"{sid}.{k}.")
                except LocalStop:
                    raise
                except PlanError as e:
                    errors.append(f"#{k}: {e}")
                    self.stats.failed_step = before          # an alternative failing is not the run failing
                    continue
                self.stats.alternatives[sid] = k
                return
            raise PlanError("every alternative failed: " + "; ".join(errors)[:400])

    # -------------------------------------------------------------- locating
    def _r(self, value):
        return render(value, self.ctx)

    def _t(self, st: dict) -> int:
        return min(int(st.get("timeout_ms") or self._timeout), MAX_TIMEOUT_MS)

    def _scope(self, scope: list | None):
        """page → the frame / container the step works in. None while a frame is not there yet."""
        root = self.page
        for s in scope or []:
            if "frame_url" in s:
                want = str(self._r(s["frame_url"]))
                root = next((f for f in self.page.frames if want in f.url), None)
                if root is None:
                    return None
            elif "frame" in s:
                root = root.frame_locator(self._r(s["frame"]))
            else:
                root = root.locator(self._r(s["css"]), has=root.locator(self._r(s["has"]))) if s.get("has") \
                    else root.locator(self._r(s["css"]))
        return root

    def _locator(self, root, alt: dict):
        exact = bool(alt.get("exact", False))
        if "css" in alt:
            loc = root.locator(str(self._r(alt["css"])))
        elif "label" in alt:
            loc = root.get_by_label(str(self._r(alt["label"])), exact=exact)
        elif "role" in alt:
            loc = root.get_by_role(alt["role"], name=str(self._r(alt["name"])), exact=exact) if alt.get("name") \
                else root.get_by_role(alt["role"])
        elif "text" in alt:
            loc = root.get_by_text(str(self._r(alt["text"])), exact=exact)
        elif "placeholder" in alt:
            loc = root.get_by_placeholder(str(self._r(alt["placeholder"])), exact=exact)
        else:
            loc = root.get_by_test_id(str(self._r(alt["test_id"])))
        return loc.nth(int(alt["nth"])) if "nth" in alt else loc

    @staticmethod
    def _alts(spec, scope: list | None) -> tuple[list[dict], list | None]:
        if isinstance(spec, dict) and "any" in spec:
            return spec["any"], spec.get("in", scope)
        if isinstance(spec, dict) and "in" in spec:
            return [{k: v for k, v in spec.items() if k != "in"}], spec["in"]
        return (spec if isinstance(spec, list) else [spec]), scope

    def _probe(self, spec, scope: list | None, state: str = "visible"):
        """One pass over the alternatives, no waiting → (locator, index) or (None, -1)."""
        alts, scope = self._alts(spec, scope)
        root = self._scope(scope)
        if root is None:
            return None, -1
        for k, alt in enumerate(alts):
            try:
                loc = self._locator(root, alt)
                n = loc.count()
                if n and state == "attached":
                    return loc.first, k
                for i in range(min(n, 5)):          # several matches: the first visible one
                    if loc.nth(i).is_visible():
                        return loc.nth(i), k
            except PlanError:
                raise
            except Exception:  # noqa: BLE001 — detached frame, navigation in flight: look again
                continue
        return None, -1

    def _find(self, spec, scope: list | None, sid: str | None = None, state: str = "visible", timeout_ms: int | None = None):
        deadline = time.monotonic() + (timeout_ms if timeout_ms is not None else self._timeout) / 1000
        while True:
            loc, k = self._probe(spec, scope, state)
            if loc is not None:
                if sid and k > 0:
                    self.stats.targets[sid] = k
                return loc
            if time.monotonic() >= deadline or self.cancelled:
                self._poll()
                raise PlanError(f"no element matched {json.dumps(spec)[:160]}")
            self._poll()
            self.page.wait_for_timeout(POLL_MS)

    # -------------------------------------------------------------- conditions
    def _cond(self, c: dict, wait: bool = True, scope: list | None = None) -> bool:
        if "not" in c:
            return not self._cond(c["not"], wait, scope)
        if "any" in c:
            return any(self._cond(x, wait, scope) for x in c["any"])
        if "all" in c:
            return all(self._cond(x, wait, scope) for x in c["all"])
        if "input" in c:
            return self.input.get(c["input"]) not in (None, "")
        if "var" in c:
            return lookup_path(self.ctx["vars"], c["var"]) not in (None, "")
        timeout = min(int(c.get("timeout_ms", 5000)), MAX_TIMEOUT_MS) if wait else 0
        deadline = time.monotonic() + timeout / 1000
        while True:
            if self._check(c, scope):
                return True
            if "unless" in c and self._cond(c["unless"], wait=False, scope=scope):
                return False
            if time.monotonic() >= deadline or self.cancelled:
                return False
            self._poll()
            self.page.wait_for_timeout(POLL_MS)

    def _check(self, c: dict, scope: list | None) -> bool:
        if "visible" in c:
            return self._probe(c["visible"], scope)[0] is not None
        if "hidden" in c:
            return self._probe(c["hidden"], scope)[0] is None
        if "url_contains" in c:
            return str(self._r(c["url_contains"])) in self.page.url
        if "text_contains" in c:
            try:
                return str(self._r(c["text_contains"])) in self._text(self._scope(scope))
            except Exception:  # noqa: BLE001
                return False
        return False

    # -------------------------------------------------------------- browser steps
    def _browser(self, st: dict, sid: str) -> None:
        do, scope, t = st["do"], st.get("in"), self._t(st)
        state = st.get("state", "attached" if do == "upload" else "visible")
        if self._local and do in PACED_DO:
            self._pace("action")
        if do == "goto":
            url = render_url(st["url"], self.ctx, bool(st.get("encode")))
            if self.on_goto is not None:
                self.on_goto(sid, url)
            if urlsplit(url).scheme not in ("http", "https") or not self._allowed(url):
                raise PlanError("the plan tried to open a URL that is not public http(s)")
            if self._local:
                if self._guard is not None:      # latch and session cookie (before the first: the cookie only)
                    self._guard.before_goto(self.page, self.context, first=self.usage["page_loads"] == 0)
                budget = self.budget_page_loads
                if budget is not None and self.usage["page_loads"] >= budget:
                    raise LocalStop("page_budget", f"this job may open {budget} page(s) of the site and the plan "
                                    "tried to open one more: the runner stopped and opened nothing more", step=sid,
                                    evidence=self._evidence())
                self._pace("action")
            self.usage["page_loads"] += 1        # counted when attempted: a failed load still reached the site
            self._last_goto = url
            try:
                response = self.page.goto(url, timeout=t, wait_until=st.get("wait_until", "load"))
            except Exception:
                if self._local and self._guard is not None:
                    self._check_failed_goto()
                raise
            status = None
            try:
                status = int(response.status) if response is not None else None
            except Exception:  # noqa: BLE001
                status = None
            if self.after_goto is not None:
                self.after_goto(sid, url, self.page.url)
            if self._local and self._guard is not None:
                self._guard.check(self.page, self.context, status)
        elif do == "scroll":
            self._scroll(st)
        elif do == "click":
            loc = self._find(st["target"], scope, sid, state, t)
            self._into_view(loc)
            loc.click(timeout=t, no_wait_after=bool(st.get("no_wait_after", False)))
        elif do == "fill":
            value = self._r(st["value"])
            loc = self._find(st["target"], scope, sid, state, t)
            self._into_view(loc)
            loc.fill("" if value is None else str(value), timeout=t)
        elif do == "check":
            self._find(st["target"], scope, sid, state, t).check(timeout=t)
        elif do == "select":
            self._select(st, sid, scope, t)
        elif do == "upload":
            url = str(self._r(st["file"]["url"]))
            loc = self._find(st["target"], scope, sid, state, t)
            path = (self._download or (lambda u: download_to_temp(u, exts=tuple(st["file"].get("exts") or UPLOAD_EXTS))))(url)
            self._tmp.append(path)
            loc.set_input_files(path, timeout=t)
        elif do == "press":
            if "target" in st:
                self._find(st["target"], scope, sid, state, t).press(st["key"], timeout=t)
            else:
                self.page.keyboard.press(st["key"])
        elif do == "wait_for":
            if "load_state" in st:
                self.page.wait_for_load_state(st["load_state"], timeout=t)
            elif st.get("state") == "hidden":
                if not self._cond({"hidden": st["target"], "timeout_ms": t}, scope=scope):
                    raise PlanError(f"still visible: {json.dumps(st['target'])[:160]}")
            else:
                self._find(st["target"], scope, sid, state, t)
        elif do == "wait":
            self.page.wait_for_timeout(min(int(st["ms"]), MAX_WAIT_MS))
        if do in ("select", "upload") or st.get("dispatch"):
            self._dispatch(st, sid, scope)
        if st.get("wait_load"):
            try:
                self.page.wait_for_load_state(st["wait_load"], timeout=t)
            except Exception:  # noqa: BLE001 — pages that poll never go idle: carry on with what loaded
                pass
        if st.get("settle_ms"):
            self.page.wait_for_timeout(min(int(st["settle_ms"]), MAX_WAIT_MS))
        if self._local and do in CHECKED_DO:
            self._after_action()

    # -------------------------------------------------------------- pace, safety, scroll, collect (P3.4, P3.5)
    def _poll(self) -> None:
        """Local runs: a cancel stops (LocalStop "cancelled"), then a latched safety page stops."""
        if not self._local:
            return
        if self.cancelled:
            raise LocalStop("cancelled", CANCEL_MESSAGE)
        if self._guard is not None:
            self._guard.check_latch(self.page)

    def _check_failed_goto(self) -> None:
        """A goto that raised (a timeout on a page that committed but never finished loading): the latch, then
        the classifier on the page as it is; a LocalStop on a safety verdict, else nothing (the error stands)."""
        try:
            self._guard.check(self.page, self.context)
        except LocalStop:
            raise
        except Exception:  # noqa: BLE001 — the page is mid-navigation: the goto's own error is reported
            pass

    def _after_action(self) -> None:
        """After a scroll, click or key press: the latch, then the classifier on the page as it is."""
        self._poll()
        if self._guard is not None:
            self._guard.check(self.page, self.context)

    def _time_left(self) -> float:
        return float("inf") if not self._deadline else self._deadline - time.monotonic()

    def _wait_ms(self, ms: int, deadline: bool = True) -> None:
        """Wait `ms` in slices of at most 250 ms that pump page events; between them the cancel flag, the safety
        latch and (with `deadline`) the run's deadline are checked."""
        end = time.monotonic() + max(0, int(ms)) / 1000
        while True:
            self._poll()
            now = time.monotonic()
            if deadline and self._deadline and now > self._deadline:
                raise PlanError("the run was stopped: it ran out of time")
            left = (end - now) * 1000
            if left <= 0:
                return
            self.page.wait_for_timeout(max(1, min(WAIT_SLICE_MS, int(left) or 1)))

    def _pace(self, kind: str = "action") -> None:
        """The plan's pace before a page action of a local run ("short": a quarter of it). No plan pace: only
        the checks."""
        if kind not in ("action", "short"):
            raise PlanError(f"pace is \"action\" or \"short\", not {kind!r}")
        if not self._local:
            return
        if self._pacer is None:
            self._poll()
            return
        self._wait_ms(self._pacer.delay_ms() if kind == "action" else self._pacer.short_ms())

    def _pace_step(self, st: dict) -> None:
        from scraper0.core.pace import Pacer
        lo, hi = _pace_bounds(self.plan, st)
        if self._local:
            self._wait_ms(Pacer(lo, hi, self._rng, self.pace_scale).delay_ms())
        else:                                    # the cloud: a plain random wait
            self.page.wait_for_timeout(int(self._rng.uniform(lo, hi)))

    def _hover(self, css: str | None) -> None:
        if not css:
            return
        try:
            loc = self.page.locator(css).first
            if loc.count() and loc.is_visible():
                loc.hover(timeout=2000)
        except Exception:  # noqa: BLE001 — not on screen: scroll where the mouse is
            pass

    def _wheel(self, px: int) -> None:
        """One eased scroll gesture of about `px` pixels; the latch checked between its steps; one scroll."""
        steps = self._aux.scroll_steps(int(px))
        for delta, wait in steps:
            self.page.mouse.wheel(0, delta)
            if self._local:
                self._wait_ms(wait)
            else:
                self.page.wait_for_timeout(wait)
        self.usage["scrolls"] += 1

    def _scroll(self, st: dict) -> None:
        lo, hi = st["px"]
        for _ in range(int(st.get("times", 1))):
            px = self._rng.randint(lo, hi)
            if not self._local:                  # the cloud: a plain scroll
                self.page.mouse.wheel(0, px)
                self.usage["scrolls"] += 1
                continue
            self._pace("action")
            self._hover(st.get("hover"))
            self._wheel(px)
            self._after_action()

    def _limits(self, step: dict) -> dict[str, int]:
        out: dict[str, int] = {}
        for k, v in (step.get("limits") or {}).items():
            if isinstance(v, bool):
                raise PlanError(f"limit {k}: not an integer")
            if isinstance(v, int):
                out[k] = v
                continue
            try:
                out[k] = int(str(self._r(v)).strip())
            except (ValueError, TypeError):
                raise PlanError(f"limit {k}: {v!r} did not render to an integer") from None
        return out

    def _collect(self, st: dict, sid: str) -> None:
        if not self._local:
            raise PlanError("this plan has a collect step: it runs on local runners only")
        from scraper0.core import collectors
        into = st.get("into") or sid
        if self.site is None:
            raise PlanError("a collect step needs the site's base_url")

        def count(kind: str) -> None:
            if kind not in ("expands", "menus"):
                raise PlanError(f"count is \"expands\" or \"menus\", not {kind!r}")
            self.usage[kind] += 1

        def publish(result: dict) -> None:
            self.ctx["vars"][into] = copy.deepcopy(result)

        def wait_ms(ms: int) -> None:
            self._wait_ms(ms)

        def checkpoint() -> None:
            self._after_action()

        def note(message: str, data: dict | None = None) -> None:
            self.progress(str(message), dict(data or {}, step=sid))

        env = CollectEnv(
            page=self.page, base_url=self.site["base_url"], page_url=self._last_goto or self.page.url,
            today=date.fromisoformat(self.ctx["today"]), limits=self._limits(st),
            selectors=copy.deepcopy(st.get("selectors") or {}),
            pace=self._pace, jitter_ms=self._aux.jitter_ms, randint=self._rng.randint, wheel=self._wheel,
            wait_ms=wait_ms, checkpoint=checkpoint, latch=self._poll, count=count, time_left=self._time_left,
            note=note, publish=publish)
        result = collectors.run(st, env)
        if not isinstance(result, dict):
            raise PlanError(f"the collector {st.get('collector')} returned no result")
        self.ctx["vars"][into] = result

    @staticmethod
    def _into_view(loc) -> None:
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
        except Exception:  # noqa: BLE001
            pass

    def _dispatch(self, st: dict, sid: str, scope) -> None:
        events = st.get("dispatch", ["change", "input"])
        if not events or "target" not in st:
            return
        loc, _ = self._probe(st["target"], scope, "attached")
        for _ in range(min(int(st.get("dispatch_times", 1)), 3)):
            for ev in events:
                try:
                    (loc or self._find(st["target"], scope, None, "attached", 3000)).dispatch_event(ev)
                except Exception:  # noqa: BLE001
                    pass
            if st.get("dispatch_gap_ms"):
                self.page.wait_for_timeout(min(int(st["dispatch_gap_ms"]), MAX_WAIT_MS))

    def _select(self, st: dict, sid: str, scope, t: int) -> None:
        by = "label" if "label" in st else "value"
        wanted = str(self._r(st[by])).strip()
        fold = (lambda s: s.casefold()) if st.get("ignore_case", True) else (lambda s: s)
        loc = self._find(st["target"], scope, sid, "attached", t)
        deadline = time.monotonic() + t / 1000
        options: list[dict] = []
        while True:
            try:
                options = loc.locator("option").evaluate_all(
                    "os => os.map(o => ({value: o.value, text: (o.innerText || '').trim()}))")
            except Exception:  # noqa: BLE001
                options = []
            match = next((o for o in options if fold(o["text" if by == "label" else "value"].strip()) == fold(wanted)
                          and (o["value"] or by == "value")), None)
            if match is not None:
                loc.select_option(value=match["value"], timeout=t)
                return
            if time.monotonic() >= deadline or self.cancelled:
                available = [o["text"] for o in options if o["value"]][:40]
                raise PlanError(f"option {wanted!r} not found. Available: {available}")
            self.page.wait_for_timeout(300)

    # -------------------------------------------------------------- session
    def _state_key(self) -> str | None:
        if self._session_step is None or self.state is None:
            return None
        import hashlib
        try:
            key = str(self._r(self._session_step["key"]))
        except MissingValue:
            return None
        return "session:" + hashlib.sha256(key.encode()).hexdigest()[:40]

    def _load_session(self) -> dict | None:
        key = self._state_key()
        if not key:
            return None
        try:
            raw = self.state.get(key)
            data = json.loads(raw) if raw else None
            return data if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001 — a corrupt stored session is the same as none
            log.warning("action_session_state_unreadable")
            return None

    def _session(self, st: dict, sid: str) -> None:
        if self._cond(st["logged_in"], scope=st.get("in")):
            self.stats.session = {"reused": self._had_state, "logged_in": False}
            return
        if self.login_mode == "report":          # a local runner never logs in: it says the profile is signed out
            raise LocalStop("runner_needs_login", self._needs_login_message(), step=sid, evidence=self._evidence())
        if not st.get("login"):
            raise _worded("this plan signs in only on a person's local runner")
        self.progress("Logging in", {"step": sid})
        self._steps(st["login"], prefix=f"{sid}.login.")
        if st.get("settle_ms"):
            self.page.wait_for_timeout(min(int(st["settle_ms"]), MAX_WAIT_MS))
        if not self._cond(st["logged_in"], scope=st.get("in")):
            raise _worded(st.get("message") or "login failed: the site still shows the logged-out page")
        self.stats.session = {"reused": False, "logged_in": True}
        key = self._state_key()
        if key:
            try:
                self.state.set(key, json.dumps(self.context.storage_state()))
            except Exception as e:  # noqa: BLE001 — the run itself is fine without a saved session
                log.warning("action_session_save_failed", error=type(e).__name__)

    def _needs_login_message(self) -> str:
        site_id = (self.site or {}).get("site_id") or _site_id_of((self.site or {}).get("base_url") or "")
        return (f"{site_id}: this runner's Chrome profile is not signed in. Sign in in the runner's window, or stop "
                f"the runner and run: uv run scraper0 agent login {site_id}")

    def _evidence(self) -> dict:
        ev: dict = {}
        try:
            ev["url"] = self.page.url
            title = self.page.title()
            if title:
                ev["title"] = title[:200]
        except Exception:  # noqa: BLE001
            pass
        return ev

    # -------------------------------------------------------------- captcha
    def _captcha(self, st: dict, sid: str) -> None:
        scope = st.get("in")
        attempts = min(int(st.get("attempts", 3)), MAX_CAPTCHA_ATTEMPTS)
        acct = self.stats.ai.setdefault(sid, {"calls": 0, "tokens": 0})
        info = self.stats.captcha.setdefault(sid, {"attempts": 0, "ai_calls": 0})
        ai = _CountingAI(self._ai, acct, self.stats)
        solver = self._solver
        if solver is None:                       # the vision AI, with the step's prompt / preprocess / keep
            from scraper0.core import captcha
            opts = {k: st[k] for k in ("prompt", "preprocess", "keep") if k in st}

            def solver(image, ai):
                return captcha.solve(image, ai, **opts)
        for n in range(1, attempts + 1):
            info["attempts"] = n
            self.progress(f"Captcha attempt {n}", {"step": sid, "attempt": n})
            image = self._find(st["image"], scope, None, "visible").screenshot()
            text = solver(image, ai) or ""
            info["ai_calls"] = acct["calls"]
            if not text:
                self._refresh_captcha(st, scope)
                continue
            box = self._find(st["into"], scope, None, "visible")
            self._into_view(box)
            box.fill(text)
            watch = st.get("watch")

            def submit():
                self._steps(st["submit"], prefix=f"{sid}.submit.")
            if not watch:
                submit()
            else:
                got = self._watched(watch, submit)
                if got is None:                  # the site rejected the captcha before sending anything
                    self._refresh_captcha(st, scope)
                    continue
                need = watch.get("fail_unless_contains")
                if need and need not in got:     # the captcha was right; the answer says the request was refused
                    raise _worded(watch.get("fail_message") or "the site refused the request")
            if self._cond(st["success"], scope=None):
                return
            self._refresh_captcha(st, scope)
        raise _worded(st.get("message") or f"the captcha could not be solved in {attempts} attempt(s)")

    def _refresh_captcha(self, st: dict, scope) -> None:
        if "refresh" in st:
            try:
                self._find(st["refresh"], scope, None, "visible", 5000).click()
            except Exception:  # noqa: BLE001
                pass
        self.page.wait_for_timeout(min(int(st.get("refresh_settle_ms", 700)), MAX_WAIT_MS))

    def _watched(self, watch: dict, act: Callable[[], None]) -> str | None:
        """Run `act` while reading the body of the first response to a URL matching watch.url. → body, or None
        when no such request was made in time. (The body is read through route.fetch(): a page that navigates the
        moment the response lands gives no later chance.)"""
        got = {"received": False, "body": None}

        def handle(route):
            if not self._allowed(route.request.url):
                route.abort()
                return
            response = route.fetch()
            try:
                got["body"] = response.text()
            except Exception:  # noqa: BLE001
                got["body"] = ""
            got["received"] = True
            route.fulfill(response=response)
        self.page.route(watch["url"], handle)
        try:
            act()
            waited, limit = 0, min(int(watch.get("timeout_ms", 15000)), MAX_TIMEOUT_MS)
            while not got["received"] and waited < limit:
                self.page.wait_for_timeout(200)
                waited += 200
        finally:
            try:
                self.page.unroute(watch["url"], handle)
            except Exception:  # noqa: BLE001
                pass
        return (got["body"] or "") if got["received"] else None

    # -------------------------------------------------------------- extract
    @staticmethod
    def _text(root) -> str:
        kind = type(root).__name__
        return root.first.inner_text() if kind == "Locator" else root.locator("body").inner_text()

    @staticmethod
    def _around(root) -> str:
        """The text where a failed read looked: the element, or its closest ancestor that says something."""
        if type(root).__name__ != "Locator":
            return ""
        loc = root.first
        for _ in range(4):
            try:
                text = loc.inner_text(timeout=2000)
            except Exception:  # noqa: BLE001
                return ""
            if len(text.split()) >= 6:
                return text
            loc = loc.locator("xpath=..")
        return text

    def _shown(self, seen: str | None) -> str:
        """What the page shows (or, for a failed read, the text it looked at), on one line, secrets removed."""
        text = seen or ""
        if not text.strip():
            try:
                text = self.page.locator("body").inner_text(timeout=2000)
            except Exception:  # noqa: BLE001
                return ""
        text = " ".join(text.split())
        if len(text) > SHOWN_CHARS:
            text = text[:SHOWN_CHARS].rstrip() + "…"
        return self._scrub(text)

    @staticmethod
    def _html(root) -> str:
        kind = type(root).__name__
        if kind in ("Page", "Frame"):
            return root.content()
        loc = root.first if kind == "Locator" else root.locator("html").first
        return loc.evaluate("e => e.outerHTML")

    def _extract(self, st: dict, sid: str) -> None:
        scope, t = st.get("in"), self._t(st)
        root = self._find(st["target"], scope, sid, st.get("state", "visible"), t) if "target" in st else self._scope(scope)
        if root is None:
            raise PlanError("the frame to read from is not on the page")
        out: dict = {}
        if "each" in st:
            self.ctx["vars"][st.get("into") or sid] = self._each(st, self._html(root))
            return
        if "labels" in st:
            out = self._labels(st["labels"], self._html(root))
        text = html = None
        for name, f in (st.get("fields") or {}).items():
            v = None
            if "regex" in f:
                if f.get("from") == "html":
                    html = html if html is not None else self._html(root)
                    src = html
                else:
                    text = text if text is not None else self._text(root)
                    src = text
                m = re.search(f["regex"], src)
                v = (m.group(int(f.get("group", 1))) if m.groups() else m.group(0)) if m else None
            elif "css" in f:
                from bs4 import BeautifulSoup
                html = html if html is not None else self._html(root)
                v = self._css_value(BeautifulSoup(html, "html.parser"), f)
            elif "json" in f:
                text = text if text is not None else self._text(root)
                try:
                    v = lookup_path(json.loads(text), f["json"]) if f["json"] else json.loads(text)
                except ValueError:
                    v = None
            elif "page" in f:
                v = self.page.title() if f["page"] == "title" else self.page.url
            else:
                text = text if text is not None else self._text(root)
                v = text.strip()
            if f.get("url"):
                v = self._as_url(v)
            v = shape_text(v, f)
            if isinstance(v, str) and (f.get("whitespace") or f.get("max_chars")):
                v = v.strip()
            if v in (None, "") and f.get("required"):
                e = _worded(f.get("message") or f"could not read {name} from the page")
                e._seen = self._around(root)
                raise e
            out[name] = v
        self.ctx["vars"][st.get("into") or sid] = out

    @staticmethod
    def _css_value(soup, f: dict):
        """The first alternative of f["css"] that matches → its attr or text; None when none matches."""
        for sel in [f["css"]] if isinstance(f["css"], str) else f["css"]:
            el = soup.select_one(sel)
            if el is not None:
                return el.get(f["attr"]) if f.get("attr") else el.get_text(" ", strip=True)
        return None

    def _as_url(self, v):
        """A link read from the page → absolute against the page URL, query and fragment dropped."""
        if not isinstance(v, str) or not v.strip():
            return v
        try:
            parts = urlsplit(urljoin(self.page.url, v.strip()))
        except ValueError:
            return None
        if parts.scheme not in ("http", "https"):
            return None
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))

    def _each(self, st: dict, html: str) -> list[dict]:
        """One record per element matching `each` (the first alternative that matches anything), at most `max`;
        a row missing a required field is dropped."""
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        rows: list = []
        for sel in [st["each"]] if isinstance(st["each"], str) else st["each"]:
            rows = soup.select(sel)
            if rows:
                break
        limit = int(st.get("max", EACH_DEFAULT_MAX))
        out: list[dict] = []
        for el in rows:
            if len(out) >= limit:
                break
            rec: dict | None = {}
            text = el.get_text("\n", strip=True)
            for name, f in st["fields"].items():
                v = None
                if "regex" in f:
                    m = re.search(f["regex"], str(el) if f.get("from") == "html" else text)
                    v = (m.group(int(f.get("group", 1))) if m.groups() else m.group(0)) if m else None
                elif "css" in f:
                    v = self._css_value(el, f)
                elif "json" in f:
                    try:
                        data = json.loads(el.get_text("", strip=True))
                        v = lookup_path(data, f["json"]) if f["json"] else data
                    except ValueError:
                        v = None
                else:
                    v = el.get_text(" ", strip=True)
                if isinstance(v, str):
                    v = v.strip()
                if f.get("url"):
                    v = self._as_url(v)
                v = shape_text(v, f)
                if isinstance(v, str) and (f.get("whitespace") or f.get("max_chars")):
                    v = v.strip()
                if v in (None, "") and f.get("required"):
                    rec = None
                    break
                rec[name] = v if v != "" else None
            if rec is not None:
                out.append(rec)
        return out

    @staticmethod
    def _labels(spec: dict, html: str) -> dict:
        """A details panel as {label text: value text}: every `group` in the chosen `container` whose `label`
        element is followed by a value element."""
        from bs4 import BeautifulSoup
        boxes = BeautifulSoup(html, "html.parser").select(spec["container"])
        idx = int(spec.get("index", 0))
        if len(boxes) < max(int(spec.get("min_containers", 1)), idx + 1):
            raise _worded(spec.get("missing_message") or "the details were not found on the page")
        data = {}
        for group in boxes[idx].select(spec.get("group", "div")):
            label = group.select_one(spec.get("label", "label"))
            if label is None:
                continue
            value = label.find_next(spec.get("value_tag", "div"))
            key = label.get_text(strip=True).replace("\xa0", " ")
            if key and value is not None:
                data[key] = value.get_text(strip=True)
        return data

    # -------------------------------------------------------------- safety
    def _scrub(self, message: str) -> str:
        for secret in self._secrets:
            message = message.replace(secret, "***")
        return message


def run_action_plan(plan: dict, renderer, input: dict | None = None, auth: dict | None = None, *, ai=None, state=None,
                    progress=None, on_commit=None, solver=None, download=None, timeout_s: float = 300,
                    timeout_ms: int | None = None, site: dict | None = None) -> tuple[dict, dict]:
    """Run an action plan in the renderer's browser → (output, run stats). Raises ActionError, whose `committed`
    tells a write's caller whether the outcome is "nothing was submitted" or unknown. `site` = {"base_url"} for
    plans that use {site.base_url}."""
    runner = ActionRunner(plan, input, auth, ai=ai, state=state, progress=progress, on_commit=on_commit,
                          solver=solver, download=download, timeout_ms=timeout_ms, deadline_s=timeout_s, site=site)
    try:
        out = renderer.session(runner.run, timeout_s=timeout_s + 15)
    except PlanError as e:
        raise ActionError(str(e), runner.stats.committed, runner.stats.as_dict()) from None
    except TimeoutError as e:
        runner.cancelled = True
        raise ActionError(str(e), runner.stats.committed, runner.stats.as_dict()) from None
    except Exception as e:  # noqa: BLE001 — browser unavailable or crashed
        raise ActionError(runner._scrub(str(e).strip().splitlines()[0][:300] if str(e).strip() else type(e).__name__),
                          runner.stats.committed, runner.stats.as_dict()) from None
    return out, runner.stats.as_dict()


def describe(plan: dict) -> list[str]:
    """One line per top-level step, for logs and the dashboard."""
    out = []
    for st in plan.get("steps") or []:
        t = st["type"]
        if t == "browser" and st.get("do") == "scroll":
            line = f"{st['id']}: scroll {st['px'][0]}-{st['px'][1]} px × {st.get('times', 1)}"
        elif t == "browser":
            line = f"{st['id']}: {st['do']}" + (f" {st['url']}" if st.get("url") else "")
            if st.get("target") is not None:
                line += f" {json.dumps(st['target'])[:70]}"
        elif t == "session":
            line = (f"{st['id']}: session (reuse or log in, {len(st['login'])} login step(s))" if st.get("login")
                    else f"{st['id']}: session (signed in by hand on a local runner)")
        elif t == "captcha":
            line = f"{st['id']}: captcha (read by the AI)"
        elif t == "any_of":
            line = f"{st['id']}: any_of ({len(st['alternatives'])} alternatives)"
        elif t == "pace":
            line = f"{st['id']}: pace" + (f" {st.get('min_ms', '')}-{st.get('max_ms', '')} ms"
                                          if "min_ms" in st or "max_ms" in st else " (the plan's)")
        elif t == "collect":
            line = f"{st['id']}: collect {st.get('collector')} into {st.get('into') or st['id']}"
        else:
            line = f"{st['id']}: {t}"
        if st.get("commit"):
            line += " · COMMIT"
        out.append(line)
    return out


# ------------------------------------------------------------------ conditions on any page (agent login)

def _site_id_of(base_url: str) -> str:
    """The site id the server derives from a base URL (scheme dropped, one leading www. folded, dots → dashes)."""
    host = (urlsplit(base_url).hostname or base_url or "site").lower()
    if host.startswith("www.") and "." in host[4:]:
        host = host[4:]
    return host.replace(".", "-")


class _PageCondition(ActionRunner):
    """Just enough of a runner to evaluate a plan condition on a page that no plan run opened."""

    def __init__(self, page, site: dict | None):          # noqa: D107 — deliberately skips ActionRunner.__init__
        self.page, self.cancelled, self.input = page, False, {}
        self._timeout = DEFAULT_TIMEOUT_MS
        self.site = _site_ctx(site)
        self.ctx = {"input": {}, "auth": {}, "vars": {}, "output": {}, "today": today_ist()}
        if self.site is not None:
            self.ctx["site"] = self.site


def check_condition(page, cond: dict, site: dict | None = None, timeout_ms: int = 0) -> bool:
    """A plan condition (`logged_in`, say) evaluated on any page: true as soon as it holds, false when it still
    does not after `timeout_ms` (0: one look, no waiting). `site` = {"base_url"} for {site.base_url} in it.
    PlanError when the condition is malformed; a page that goes away is false."""
    _validate_cond(cond, "condition")
    reader = _PageCondition(page, site)
    deadline = time.monotonic() + max(0, min(int(timeout_ms or 0), MAX_TIMEOUT_MS)) / 1000
    while True:
        try:
            if reader._cond(cond, wait=False):
                return True
            if "unless" in cond and reader._cond(cond["unless"], wait=False):
                return False                # `unless` answers "no" early, as in a run
        except PlanError:                   # a template it cannot fill ({site.base_url} without a site)
            raise
        except Exception:  # noqa: BLE001 — a closed or navigating page
            return False
        if time.monotonic() >= deadline:
            return False
        try:
            page.wait_for_timeout(POLL_MS)
        except Exception:  # noqa: BLE001
            return False
