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

Phase 5 (spec/local-runner.md P5.3, P5.4, P5.6): local writes. Browser `type` (keyboard typing in jittered chunks,
typeahead dismissed, the text checked), `upload` of one image downloaded on the runner (`file.kind: "image"`),
`datetime` and `pick` steps, extract field `datetime`/`kinds`/`drop_re`, `each` `max` from an input, click `all`,
expect/pick `code` (PLAN_STOP_CODES), a top-level `verify` step after the commit step, plan `dry_run` and
`evidence`, output `default` and type `count`, input `datetime_window`/`http_url`/`text_rules`. A plan using any of
them is level 3. A local write calls `on_commit` (the server handshake) after the commit target is found and the
latch checked, and clicks only when it returns; a dry run stops at the commit step instead; `on_failure` captures
evidence before the tab closes. `local_write_problem` says whether a write plan can run on a local runner.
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
from datetime import date, datetime, timezone
from typing import Callable
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import structlog

from scraper0.core import page_input
from scraper0.core import when as _when
from scraper0.core.plans import PLAN_VERSION, MissingValue, PlanError, lookup_path, render, today_ist

log = structlog.get_logger(__name__)

KIND = "action"
MODES = {"lookup", "write"}
STEP_TYPES = {"browser", "session", "captcha", "extract", "expect", "any_of", "pace", "collect", "datetime", "pick",
              "verify"}
AI_STEP_TYPES = {"captcha"}
BROWSER_DO = {"goto", "click", "fill", "select", "upload", "press", "check", "wait_for", "wait", "scroll", "type"}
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
OUTPUT_TYPES = ("str", "int", "float", "bool", "list", "dict", "count")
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
PACED_DO = ("click", "fill", "select", "check", "press", "type")  # paced before; goto and scroll pace themselves
CHECKED_DO = ("click", "press", "select", "check", "type")        # the safety check runs after these
WAIT_SLICE_MS = 250
CANCEL_MESSAGE = "the job was cancelled while the plan was running"
# stops whose run returns the output built so far (P3.4): the safety stops, the page budget and a cancel
PARTIAL_CODES = frozenset({"site_rate_limited", "site_captcha", "site_checkpoint", "runner_needs_login",
                           "site_http_error", "page_budget", "cancelled"})
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][\w.\-]*)\}")     # the same placeholder syntax as plans.render

# Phase 5 (P5.3, P5.4)
PLAN_STOP_CODES = ("not_page_admin", "identity_mismatch")       # the runner codes a plan's expect / pick may stop with
TYPE_DELAY_MIN_MS, TYPE_DELAY_MAX_MS = 10, 300                   # `type` delay_ms bounds (per character)
TYPE_DELAY_DEFAULT = (30, 110)
TYPE_CHUNK = (1, 6)                                              # characters typed per keyboard.type call
TYPE_LITERAL_MAX = 20                                            # literal characters a `type` value may add
NEWLINES = ("enter", "shift_enter")
CLICK_ALL_MAX, CLICK_ALL_DEFAULT = 60, 20
PICK_MATCH = ("equals", "prefix", "same_minute")
PICK_PREFIX_CHARS, PICK_PREFIX_MIN = 120, 20
IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")
IMAGE_MAX_MB_DEFAULT, IMAGE_MAX_MB_MAX = 5, 10
EVIDENCE_SCOPE_DEFAULT = ("[role='dialog']", "main", "body")
EVIDENCE_MAX_SELECTORS = 10
WINDOW_GRACE_S = 900                 # the runner re-checks a datetime_window with this grace on its lower bound (P5.2)
DATETIME_RESERVED = ("iso", "utc", "offset")
VERIFY_INNER_DO = ("goto", "wait_for", "wait", "scroll", "press", "click")
VERIFY_INNER_TYPES = ("extract", "expect", "pick", "pace")
DISCARD_DO = ("click", "press", "wait_for", "wait")
LOCAL_ONLY_MESSAGE = "it uses steps that run only on a local runner"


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


class _DryRunStop(Exception):
    """Ends a dry run at its commit step with the dry-run output (never a PlanError: nothing may swallow it)."""

    def __init__(self, result: dict):
        super().__init__("dry run stopped at the commit step")
        self.result = result


def _out_of_time() -> PlanError:
    e = PlanError("the run was stopped: it ran out of time")
    e._timeout = True
    return e


def _is_timeout(e: BaseException) -> bool:
    return bool(getattr(e, "_timeout", False)) or "ran out of time" in str(e)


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
        for key in ("login", "submit", "steps"):
            if isinstance(st.get(key), list):
                yield from _walk(st[key])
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
        _validate_input_p5(name, spec)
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
    _validate_p5(plan, steps, all_steps, ids)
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
    if "dry_run" in plan:
        _validate_dry_run(plan["dry_run"], ids)
    if "evidence" in plan:
        _validate_evidence(plan["evidence"])
    return plan


# ------------------------------------------------------------------ Phase 5 validation (P5.3)

def _validate_input_p5(name: str, spec: dict) -> None:
    for k in ("http_url", "text_rules"):
        if k in spec:
            if not isinstance(spec[k], bool):
                raise PlanError(f"input {name}: {k} is true or false")
            if spec.get("type", "string") != "string":
                raise PlanError(f"input {name}: {k} applies to string inputs")
    if "datetime_window" in spec:
        if spec.get("type", "string") != "string":
            raise PlanError(f"input {name}: datetime_window applies to string inputs")
        try:
            _when.check_window_spec(spec["datetime_window"])
        except ValueError as e:
            raise PlanError(f"input {name}: {e}") from None


_INPUT_ONLY = re.compile(r"\{input\.([\w\-]+)\}")


def _type_value_problem(value, inputs: dict, datetime_steps: dict) -> str | None:
    """P5.3: a `type` value's placeholders may be only input.* and vars.<id>.<format> of a datetime step whose
    `from` is exactly one {input.<name>}, plus at most 20 characters of literal text, counting the literal text
    of the datetime formats it types (the text typed comes from the input, never from the page)."""
    if not isinstance(value, str):
        return "type needs a value (a template of the input)"
    literal_n = 0
    for p in _PLACEHOLDER.findall(value):
        head, _, rest = p.partition(".")
        if head == "input" and rest and "." not in rest:
            if rest not in inputs:
                return f"type value uses {{{p}}}, which is not an input of the plan"
            continue
        dt_id, _, fmt = rest.partition(".")
        if head == "vars" and dt_id in datetime_steps and fmt:
            dt = datetime_steps[dt_id]
            src = dt.get("from")
            m = _INPUT_ONLY.fullmatch(src) if isinstance(src, str) else None
            if m is None or m.group(1) not in inputs:
                return (f"type value uses {{{p}}}, but datetime step {dt_id} reads {src!r}: a typed time comes from "
                        "exactly one {input.<name>} (the text typed comes from the input, never from the page)")
            pattern = (dt.get("formats") or {}).get(fmt.partition(".")[0]) if isinstance(dt.get("formats"), dict) \
                else None
            if isinstance(pattern, str):
                try:
                    literal_n += _when.literal_chars(pattern)
                except ValueError:
                    pass                                 # validation reports the bad pattern itself
            continue
        return (f"type value uses {{{p}}}: a typed value may use only input.* and vars.<id>.* of a datetime step "
                "(the text typed comes from the input, never from the page)")
    literal_n += len(_PLACEHOLDER.sub("", value))
    if literal_n > TYPE_LITERAL_MAX:
        return f"type value has {literal_n} characters of literal text (at most {TYPE_LITERAL_MAX})"
    return None


_VAR_INTO_TYPES = ("extract", "collect")                # write vars[into or the step's run-time name]
_VAR_ID_TYPES = ("datetime", "pick")                     # write vars[id or the step's run-time name]


def _var_writers(plan: dict):
    """(step, vars key) for every step that writes a var when it runs, with the name the runner gives it: its id,
    else the run-time name of an unnamed step (`<parent>.<i>`, `<any_of>.<k>.<i>`, `<session>.login.<i>`,
    `<captcha>.submit.<i>`, `dry_run.discard.<k>`), as Runner._steps does."""
    def walk(steps, prefix):
        for i, st in enumerate(steps if isinstance(steps, list) else []):
            if not isinstance(st, dict):
                continue
            sid = st.get("id") or f"{prefix}{i}"
            yield st, sid
            for key, sub in (("login", "login."), ("submit", "submit.")):
                if isinstance(st.get(key), list):
                    yield from walk(st[key], f"{sid}.{sub}")
            if isinstance(st.get("steps"), list):             # a verify step's steps
                yield from walk(st["steps"], f"{sid}.")
            for k, alt in enumerate(st.get("alternatives") or []):
                yield from walk(alt if isinstance(alt, list) else [alt], f"{sid}.{k}.")
    named = list(walk(plan.get("steps") or [], ""))
    disc = (plan.get("dry_run") or {}).get("discard") if isinstance(plan.get("dry_run"), dict) else None
    for k, st in enumerate(disc if isinstance(disc, list) else []):
        if isinstance(st, dict):
            named.append((st, st.get("id") or f"dry_run.discard.{k}"))
    if isinstance(plan.get("dry_run"), dict) and isinstance(plan["dry_run"].get("show"), dict):
        named.append(({"type": "extract", **plan["dry_run"]["show"]}, "dry_run.show"))   # read at the commit
    for st, sid in named:
        t = st.get("type")
        if t in _VAR_INTO_TYPES:
            into = st.get("into")
            yield st, into if isinstance(into, str) and into else sid
        elif t in _VAR_ID_TYPES:
            yield st, sid


def _typed_datetime_var_problem(plan: dict, all_steps: list) -> str | None:
    """P5.3: the datetime step a type step types from is the only step that writes its var — an extract or pick
    `into` it, a step with its id (nested, in verify, in any_of, in a login), or a second datetime step of that id
    would put page text where the typed time is read (the text typed comes from the input, never from the page)."""
    dt_ids = {st.get("id") for st in all_steps if st.get("type") == "datetime"}
    typed: set = set()
    for st in all_steps:
        if st.get("type") == "browser" and st.get("do") == "type" and isinstance(st.get("value"), str):
            for p in _PLACEHOLDER.findall(st["value"]):
                head, _, rest = p.partition(".")
                dt_id = rest.partition(".")[0]
                if head == "vars" and dt_id in dt_ids:
                    typed.add(dt_id)
    if not typed:
        return None
    for dt_id in sorted(typed):
        writers = [st for st, key in _var_writers(plan) if key == dt_id]
        others = [st for st in writers if st.get("type") != "datetime"]
        if writers and (others or len(writers) != 1):
            bad = others[0] if others else writers[-1]
            return (f"step {bad.get('id') or bad.get('type')} writes vars.{dt_id}, which a type step types from: only "
                    f"the datetime step {dt_id} may write it (the text typed comes from the input, never from the page)")
        into = [st for st in all_steps if st.get("into") == dt_id and not any(st is w for w in writers)]
        if into:
            return (f"step {into[0].get('id') or into[0].get('type')} has into {dt_id}, the datetime step a type step "
                    "types from: only that datetime step may write it (the text typed comes from the input, never "
                    "from the page)")
        same_id = [st for st in all_steps if st.get("id") == dt_id and not any(st is w for w in writers)]
        if same_id:
            return (f"step {dt_id}: another step has the id of the datetime step a type step types from "
                    "(the text typed comes from the input, never from the page)")
    return None


def _verify_inner_ok(st) -> bool:
    if not isinstance(st, dict):
        return False
    t = st.get("type")
    if t == "browser":
        return st.get("do") in VERIFY_INNER_DO and not st.get("all") and not st.get("commit")
    if t == "any_of":
        return all(_verify_inner_ok(sub) for alt in st.get("alternatives") or []
                   for sub in (alt if isinstance(alt, list) else [alt]))
    return t in VERIFY_INNER_TYPES


def _validate_p5(plan: dict, steps: list, all_steps: list, ids: set) -> None:
    """The rules that need the whole plan: type values, the verify step's place and contents."""
    inputs = plan.get("inputs") or {}
    dt_steps = {st.get("id"): st for st in all_steps if st.get("type") == "datetime"}
    for st in all_steps:
        if st.get("type") == "browser" and st.get("do") == "type":
            problem = _type_value_problem(st.get("value"), inputs, dt_steps)
            if problem:
                raise PlanError(f"step {st.get('id') or 'type'}: {problem}")
        if st.get("type") == "extract" and isinstance(st.get("max"), str):
            name = st["max"][len("{input."):-1]
            spec = inputs.get(name)
            if not isinstance(spec, dict) or spec.get("type") != "integer":
                raise PlanError(f"step {st.get('id')}: max {st['max']} must name an integer input")
    problem = _typed_datetime_var_problem(plan, all_steps)
    if problem:
        raise PlanError(problem)
    top_verify = [i for i, st in enumerate(steps) if isinstance(st, dict) and st.get("type") == "verify"]
    if sum(1 for st in all_steps if st.get("type") == "verify") != len(top_verify):
        raise PlanError("a verify step is a top-level step")
    if not top_verify:
        return
    if len(top_verify) > 1:
        raise PlanError("a plan has at most one verify step")
    vi = top_verify[0]
    sid = steps[vi].get("id")
    commit_i = next((i for i, st in enumerate(steps) if isinstance(st, dict) and st.get("commit")), None)
    if plan.get("mode") != "write" or commit_i is None:
        raise PlanError(f"step {sid}: a verify step goes after the commit step of a write plan")
    if vi < commit_i:
        raise PlanError(f"step {sid}: a verify step goes after the commit step, not before it")
    if vi != len(steps) - 1:
        raise PlanError(f"step {sid}: the verify step is the plan's last step")
    between = [st for st in steps[commit_i + 1:vi] if st.get("type") != "pace"]
    if between:
        raise PlanError(f"step {sid}: only pace steps may stand between the commit step and verify "
                        f"(found {between[0].get('id')})")
    for sub in steps[vi].get("steps") or []:
        if not _verify_inner_ok(sub):
            raise PlanError(f"step {sid}: a verify step re-reads the page: only goto, wait_for, wait, scroll, press, "
                            "click (not all), extract, expect, pick, pace and any_of of those "
                            f"(found {sub.get('type') if isinstance(sub, dict) else sub!r}"
                            f"{' ' + str(sub.get('do')) if isinstance(sub, dict) and sub.get('do') else ''})")


def _validate_dry_run(dr, ids: set) -> None:
    if not isinstance(dr, dict) or set(dr) - {"show", "discard"}:
        raise PlanError("dry_run must be {show?: {target?, fields}, discard?: [steps]}")
    if "show" in dr:
        show = dr["show"]
        if not isinstance(show, dict) or set(show) - {"target", "fields", "in"} \
                or not (isinstance(show.get("fields"), dict) and show["fields"]):
            raise PlanError("dry_run.show is an extract without each: {target?, fields}")
        _validate_step({"id": "dry_run.show", "type": "extract", **show}, "dry_run.show", set())
    if "discard" in dr:
        disc = dr["discard"]
        if not isinstance(disc, list) or len(disc) > 10:
            raise PlanError("dry_run.discard is a list of at most 10 steps")
        for k, sub in enumerate(disc):
            ok = isinstance(sub, dict) and (sub.get("type") == "pace" or (
                sub.get("type") == "browser" and sub.get("do") in DISCARD_DO and not sub.get("all")))
            if not ok or (isinstance(sub, dict) and sub.get("commit")):
                raise PlanError("dry_run.discard may hold only browser click, press, wait_for and wait steps and "
                                "pace steps")
            _validate_step(sub, f"dry_run.discard.{k}", set())


def _validate_evidence(ev) -> None:
    if not isinstance(ev, dict) or set(ev) - {"scope", "hide"}:
        raise PlanError("evidence must be {scope?: [css, …], hide?: [css, …]}")
    for k in ("scope", "hide"):
        if k in ev and not (isinstance(ev[k], list) and ev[k] and len(ev[k]) <= EVIDENCE_MAX_SELECTORS
                            and all(isinstance(x, str) and x.strip() for x in ev[k])):
            raise PlanError(f"evidence.{k} is a list of 1 to {EVIDENCE_MAX_SELECTORS} css selectors")


def _validate_datetime_field(spec, where: str) -> None:
    if not isinstance(spec, dict) or set(spec) - {"formats", "regex"} \
            or not (isinstance(spec.get("formats"), list) and spec["formats"]):
        raise PlanError(f"{where}: datetime is {{formats: [pattern, …], regex?}}")
    for pat in spec["formats"]:
        try:
            _when.check_pattern(pat)
        except ValueError as e:
            raise PlanError(f"{where}: {e}") from None
    if "regex" in spec:
        try:
            if re.compile(spec["regex"]).groups < 1:
                raise PlanError(f"{where}: datetime.regex needs a group (the time is group 1)")
        except (re.error, TypeError) as e:
            raise PlanError(f"{where}: bad datetime regex ({e})") from None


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
        raise PlanError(f"output {name}: type must be str, int, float, bool, list, dict or count")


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
    if st.get("commit") and (not top or t != "browser" or st.get("retry") or st.get("optional") or st.get("all")):
        raise PlanError(f"step {sid}: commit goes on one top-level browser step, without retry, optional or all")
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
        if do in ("click", "fill", "select", "upload", "check", "type"):
            _validate_target(st.get("target"), f"step {sid}")
        if do == "type":
            _validate_type(st, sid)
        if "all" in st or ("max" in st and do == "click"):
            if do != "click" or not isinstance(st.get("all"), bool):
                raise PlanError(f"step {sid}: all is true or false, on a click step")
            if "max" in st and (not st.get("all") or not _is_int(st["max"]) or not 1 <= st["max"] <= CLICK_ALL_MAX):
                raise PlanError(f"step {sid}: max goes with all and is 1..{CLICK_ALL_MAX}")
        if do == "fill" and "value" not in st:
            raise PlanError(f"step {sid}: fill needs a value")
        if do == "select" and not ("label" in st or "value" in st):
            raise PlanError(f"step {sid}: select needs label or value")
        if do == "upload" and not (isinstance(st.get("file"), dict) and isinstance(st["file"].get("url"), str)):
            raise PlanError(f"step {sid}: upload needs file: {{url}}")
        if do == "upload":
            fs = st["file"]
            if "kind" in fs and fs["kind"] != "image":
                raise PlanError(f"step {sid}: file.kind is \"image\"")
            if "max_mb" in fs and (not _is_int(fs["max_mb"]) or not 1 <= fs["max_mb"] <= IMAGE_MAX_MB_MAX):
                raise PlanError(f"step {sid}: file.max_mb must be 1..{IMAGE_MAX_MB_MAX}")
            if "max_mb" in fs and "kind" not in fs:
                raise PlanError(f"step {sid}: file.max_mb goes with kind: \"image\"")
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
            if "missing" in lb and not (isinstance(lb["missing"], list) and lb["missing"]
                                        and all(isinstance(x, str) for x in lb["missing"])):
                raise PlanError(f"step {sid}: labels.missing is a list of texts the page shows for no value")
        elif not (isinstance(st.get("fields"), dict) and st["fields"]):
            raise PlanError(f"step {sid}: extract needs fields or labels")
        if "each" in st:
            if "labels" in st or not (isinstance(st.get("fields"), dict) and st["fields"]):
                raise PlanError(f"step {sid}: an each extract reads fields (not labels) from every match")
            if not _css_alts_ok(st["each"]):
                raise PlanError(f"step {sid}: each is a css selector or a list of alternative selectors")
            m = st.get("max", EACH_DEFAULT_MAX)
            if isinstance(m, str):
                if not re.fullmatch(r"\{input\.[A-Za-z_][\w\-]*\}", m):
                    raise PlanError(f"step {sid}: max is 1..{EACH_MAX} or one integer input, e.g. \"{{input.max_posts}}\"")
            elif isinstance(m, bool) or not isinstance(m, int) or not 1 <= m <= EACH_MAX:
                raise PlanError(f"step {sid}: max must be 1..{EACH_MAX}")
        elif "max" in st:
            raise PlanError(f"step {sid}: max goes with each")
        for name, f in (st.get("fields") or {}).items():
            if not isinstance(f, dict) or not any(k in f for k in ("regex", "css", "json", "text", "page", "datetime",
                                                                    "kinds")):
                raise PlanError(f"step {sid}: field {name} needs regex, css, json, text, page, datetime or kinds")
            _validate_field_p5(f, f"step {sid}: field {name}")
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
        _validate_cond({k: v for k, v in st.items() if k not in ("id", "type", "message", "when", "in", "code")},
                       f"step {sid}")
        if "code" in st:
            _validate_code(st["code"], sid)
    elif t == "datetime":
        _validate_datetime_step(st, sid)
    elif t == "pick":
        _validate_pick(st, sid)
    elif t == "verify":
        inner = st.get("steps")
        if not top or not isinstance(st.get("id"), str) or not isinstance(inner, list) or not inner:
            raise PlanError(f"step {sid}: verify is a top-level step with an id and steps: [...]")
        for k, sub in enumerate(inner):
            _validate_step(sub, f"{sid}.{k}", ids)
    elif t == "any_of":
        alts = st.get("alternatives")
        if not isinstance(alts, list) or len(alts) < 2:
            raise PlanError(f"step {sid}: any_of needs at least two alternatives")
        for k, alt in enumerate(alts):
            for j, sub in enumerate(alt if isinstance(alt, list) else [alt]):
                if isinstance(sub, dict) and (sub.get("type") == "any_of" or sub.get("commit")):
                    raise PlanError(f"step {sid}: alternatives can't nest any_of or carry commit")
                _validate_step(sub, f"{sid}.{k}.{j}", ids)


def _validate_code(code, sid: str) -> None:
    if code not in PLAN_STOP_CODES:
        raise PlanError(f"step {sid}: code must be one of {', '.join(PLAN_STOP_CODES)} (a plan cannot stop with "
                        "a runner's own codes)")


def _validate_type(st: dict, sid: str) -> None:
    if "value" not in st:
        raise PlanError(f"step {sid}: type needs a value")
    for k in ("clear", "check_text"):
        if k in st and not isinstance(st[k], bool):
            raise PlanError(f"step {sid}: {k} is true or false")
    if "delay_ms" in st:
        d = st["delay_ms"]
        if not (isinstance(d, list) and len(d) == 2 and all(_is_int(x) for x in d)
                and TYPE_DELAY_MIN_MS <= d[0] <= d[1] <= TYPE_DELAY_MAX_MS):
            raise PlanError(f"step {sid}: delay_ms is [lo, hi] with {TYPE_DELAY_MIN_MS} <= lo <= hi <= "
                            f"{TYPE_DELAY_MAX_MS}")
    if "newline" in st and st["newline"] not in NEWLINES:
        raise PlanError(f"step {sid}: newline is \"enter\" or \"shift_enter\"")
    if "dismiss" in st and not _css_alts_ok(st["dismiss"]):
        raise PlanError(f"step {sid}: dismiss is a css selector")


def _validate_field_p5(f: dict, where: str) -> None:
    if "datetime" in f:
        _validate_datetime_field(f["datetime"], where)
    if "kinds" in f:
        ks = f["kinds"]
        if not (isinstance(ks, list) and ks and all(
                isinstance(k, dict) and set(k) == {"kind", "css"} and isinstance(k["kind"], str) and k["kind"]
                and _css_alts_ok(k["css"]) for k in ks)):
            raise PlanError(f"{where}: kinds is a list of {{kind, css}}")
    if "drop_re" in f:
        try:
            re.compile(f["drop_re"])
        except (re.error, TypeError) as e:
            raise PlanError(f"{where}: bad drop_re ({e})") from None


def _validate_datetime_step(st: dict, sid: str) -> None:
    if not isinstance(st.get("id"), str) or not st["id"]:
        raise PlanError(f"step {sid}: a datetime step needs an id (its values land in vars.<id>)")
    if not isinstance(st.get("from"), str) or not _PLACEHOLDER.search(st["from"]):
        raise PlanError(f"step {sid}: datetime needs from: a template such as \"{{input.scheduled_at}}\"")
    fm = st.get("formats")
    if not isinstance(fm, dict) or not fm or len(fm) > 10:
        raise PlanError(f"step {sid}: datetime needs formats: {{name: pattern, …}} (1 to 10)")
    for name, pat in fm.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_]\w*", name) or name in DATETIME_RESERVED:
            raise PlanError(f"step {sid}: format name {name!r} (a name, not one of {', '.join(DATETIME_RESERVED)})")
        try:
            _when.check_pattern(pat)
        except ValueError as e:
            raise PlanError(f"step {sid}: format {name}: {e}") from None


def _validate_pick(st: dict, sid: str) -> None:
    if not isinstance(st.get("id"), str) or not st["id"]:
        raise PlanError(f"step {sid}: a pick step needs an id (its result lands in vars.<id>)")
    if not (isinstance(st.get("from"), str) and re.fullmatch(r"vars\.[\w\-]+(\.[\w\-]+)*", st["from"])):
        raise PlanError(f"step {sid}: pick needs from: \"vars.<list>\"")
    where = st.get("where")
    if not (isinstance(where, dict) and where and all(isinstance(k, str) and isinstance(v, str)
                                                      for k, v in where.items())):
        raise PlanError(f"step {sid}: pick needs where: {{field: template, …}}")
    match = st.get("match", {})
    if not isinstance(match, dict) or set(match) - set(where) or any(v not in PICK_MATCH for v in match.values()):
        raise PlanError(f"step {sid}: match maps where's fields to {', '.join(PICK_MATCH)}")
    for k in ("required", "absent"):
        if k in st and not isinstance(st[k], bool):
            raise PlanError(f"step {sid}: {k} is true or false")
    if st.get("required") and st.get("absent"):
        raise PlanError(f"step {sid}: a pick is required or absent, not both")
    if "max_rows" in st and (not _is_int(st["max_rows"]) or not 1 <= st["max_rows"] <= EACH_MAX):
        raise PlanError(f"step {sid}: max_rows must be 1..{EACH_MAX}")
    if "code" in st:
        _validate_code(st["code"], sid)
    if "message" in st and not isinstance(st["message"], str):
        raise PlanError(f"step {sid}: message is text")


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
    if any(st.get("type") == "browser" and st.get("do") == "type" for st in steps):
        return "it has a type step (a read never types)"
    if any(st.get("type") == "verify" for st in steps):
        return "it has a verify step (only a write verifies)"
    if "dry_run" in plan:
        return "it has a dry_run block (only a write has a dry run)"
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
    if isinstance(plan, dict) and (_uses_local_only(plan)):
        return LOCAL_ONLY_MESSAGE
    sess = _session_step(plan) if isinstance(plan, dict) else None
    if sess is not None and "sign_in" in sess and not sess.get("login"):
        return "it can sign in only on a person's machine"
    return None


def _uses_local_only(plan: dict) -> bool:
    """Steps that run only on a local runner (P5.3): typing, an image downloaded on the runner, a verify step, a
    dry_run block."""
    if "dry_run" in plan:
        return True
    for st in _walk(plan.get("steps") or []):
        if st.get("type") == "verify":
            return True
        if st.get("type") == "browser" and (st.get("do") == "type" or (
                st.get("do") == "upload" and isinstance(st.get("file"), dict) and "kind" in st["file"])):
            return True
    return False


def local_write_problem(plan: dict) -> str | None:
    """Why this write plan cannot run on a person's local runner, or None when it can (P5.4)."""
    if not is_action_plan(plan):
        return "it is not an action plan"
    if plan.get("mode") != "write":
        return "it is not a write plan"
    try:
        validate(plan)
    except PlanError as e:
        return f"it does not validate: {e}"
    steps = plan["steps"]
    every = list(_walk(steps))
    if any(st.get("type") == "captcha" for st in every):
        return "it has a captcha step"
    if uses_ai(plan) or any(st.get("uses_ai") for st in every):
        return "it uses AI"
    auth = plan.get("auth")
    if isinstance(auth, dict) and (auth.get("fields") or auth.get("required")):
        return "it asks for credentials (auth); a local runner signs in with the person's own browser"
    if not isinstance(plan.get("safety"), dict):
        return "it has no safety block (a local write never runs blind to safety pages)"
    if not isinstance(plan.get("pace"), dict):
        return "it has no pace (a local write never runs unpaced)"
    if plan.get("verify") is not None:
        return "a local write verifies inside its own run (a verify step), not with a plan-level verify"
    ci = next(i for i, st in enumerate(steps) if st.get("commit"))
    commit = steps[ci]
    if commit.get("type") != "browser" or commit.get("do") != "click" or "target" not in commit \
            or commit.get("all") or commit.get("optional") or commit.get("retry"):
        return "its commit step must be a click with a target (no all, optional or retry)"
    after = steps[ci + 1:]
    while after and after[0].get("type") == "pace":
        after = after[1:]
    if after and not (len(after) == 1 and after[0].get("type") == "verify"):
        return "after the commit step a local write has only pace steps and then its verify step"
    if any(st.get("type") == "verify" for st in steps[:ci]):
        return "its verify step comes before the commit step"
    uploads = [st for st in every if st.get("type") == "browser" and st.get("do") == "upload"]
    if len(uploads) > 1:
        return "it has more than one upload step"
    if uploads and (uploads[0].get("file") or {}).get("kind") != "image":
        return "its upload step must say file.kind \"image\" (downloaded on the runner)"
    inputs = plan.get("inputs") or {}
    dt_steps = {st.get("id"): st for st in every if st.get("type") == "datetime"}
    for st in every:
        if st.get("type") == "browser" and st.get("do") == "type":
            problem = _type_value_problem(st.get("value"), inputs, dt_steps)
            if problem:
                return problem
    problem = _typed_datetime_var_problem(plan, every)
    if problem:
        return problem
    no_input = ("type", "fill", "select", "check", "upload")
    inner = [st for v in steps if v.get("type") == "verify" for st in _walk(v.get("steps") or [])]
    inner += list(_walk(((plan.get("dry_run") or {}).get("discard")) or []))
    if any(st.get("type") == "browser" and st.get("do") in no_input for st in inner):
        return "its verify step or dry_run.discard types, fills, selects, checks or uploads"
    sess = _session_step(plan)
    if sess is None or not isinstance(sess.get("logged_in"), dict):
        return "it has no session step with a logged_in check"
    return None


_LEVEL2_PLAN_KEYS = ("pace", "safety", "run_timeout_s", "inputs_one_of")
_LEVEL3_PLAN_KEYS = ("dry_run", "evidence")
_LEVEL3_INPUT_KEYS = ("datetime_window", "http_url", "text_rules")
_LEVEL3_FIELD_KEYS = ("datetime", "kinds", "drop_re")


def _output_uses_level3(spec) -> bool:
    if not isinstance(spec, dict):
        return False
    for s in spec.values():
        if not isinstance(s, dict):
            continue
        if "object" in s and _output_uses_level3(s["object"]):
            return True
        if "default" in s or s.get("type") == "count":
            return True
    return False


def _uses_level3(plan: dict) -> bool:
    if any(k in plan for k in _LEVEL3_PLAN_KEYS):
        return True
    for spec in (plan.get("inputs") or {}).values():
        if isinstance(spec, dict) and any(k in spec for k in _LEVEL3_INPUT_KEYS):
            return True
    for st in _walk(plan.get("steps") or []):
        t = st.get("type")
        if t in ("datetime", "pick", "verify"):
            return True
        if t == "browser":
            if st.get("do") == "type" or "all" in st:
                return True
            if st.get("do") == "upload" and isinstance(st.get("file"), dict) and (
                    "kind" in st["file"] or "max_mb" in st["file"]):
                return True
        if t == "expect" and "code" in st:
            return True
        if t == "extract":
            if isinstance(st.get("max"), str):
                return True
            for f in (st.get("fields") or {}).values():
                if not isinstance(f, dict):
                    continue
                if any(k in f for k in _LEVEL3_FIELD_KEYS):
                    return True
    return _output_uses_level3(plan.get("output"))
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
    """3 when the plan uses any Phase 5 addition (P5.3), else 2 when it uses any Phase 3 addition (P3.4), else 1.
    Only an agent that declares at least that level runs it."""
    if not isinstance(plan, dict):
        return 1
    if _uses_level3(plan):
        return 3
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


def _gotos(steps, input: dict | None = None):
    """Every goto step the runner may run locally: top level, any_of alternatives, verify steps; not session login
    steps. With `input`, a verify step skipped by a `when` on a missing input is left out."""
    for st in steps:
        if not isinstance(st, dict):
            continue
        if st.get("type") == "browser" and st.get("do") == "goto":
            yield st
        for alt in st.get("alternatives") or []:
            yield from _gotos(alt if isinstance(alt, list) else [alt], input)
        if st.get("type") == "verify" and isinstance(st.get("steps"), list):
            when = st.get("when")
            if input is not None and isinstance(when, dict) and set(when) == {"input"} \
                    and input.get(when["input"]) in (None, ""):
                continue
            yield from _gotos(st["steps"], input)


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
    for st in _gotos(plan.get("steps") or [], ctx["input"]):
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

_CONTROL_OR_BIDI = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def _rebuilt_url(v: str) -> str:
    """core.urls.strict_url's reading of an http(s) URL, written back (fragment dropped). ValueError otherwise."""
    from scraper0.core.urls import strict_url
    scheme, host, port, path, query = strict_url(v)
    return f"{scheme}://{host}{f':{port}' if port is not None else ''}{path}{f'?{query}' if query else ''}"


def check_inputs(plan: dict, input: dict | None, auth: dict | None, *, now: datetime | None = None,
                 grace_s: int = 0) -> tuple[dict, dict]:
    """Validate and normalise the caller's input and auth against the plan → (input, auth). PlanError names
    every problem; nothing has touched the site yet.

    Phase 5 (P5.2, P5.3): a `datetime_window` input is checked against `now` (default: the current UTC time) with
    `grace_s` taken off its lower bound only, and becomes canonical UTC; an `http_url` input must pass
    core.urls.strict_url and is kept as rebuilt by it; a `text_rules` input has its line ends made \\n and refuses
    control and bidi-override characters (only-whitespace counts as missing)."""
    input, errors, out = dict(input or {}), [], {}
    if now is None:
        now = datetime.now(timezone.utc)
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
            if spec.get("text_rules"):
                v = v.replace("\r\n", "\n").replace("\r", "\n")
                if not v.strip():                # only whitespace is missing
                    if spec.get("required"):
                        errors.append(f"{name}: required")
                    elif "default" in spec:
                        out[name] = spec["default"]
                    continue
                if _CONTROL_OR_BIDI.search(v):
                    errors.append(f"{name}: invalid value (a control or bidi-override character)")
                    continue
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
            if spec.get("http_url"):
                try:
                    v = _rebuilt_url(v)
                except ValueError as e:
                    errors.append(f"{name}: invalid value: {e}")
                    continue
                if len(v) > int(spec.get("max_length", 5000)):
                    errors.append(f"{name}: too long")
                    continue
            if isinstance(spec.get("datetime_window"), dict):
                try:
                    v = _when.check_window(v, spec["datetime_window"], now, grace_s)
                except ValueError as e:
                    msg = str(e)
                    errors.append(f"{name} {msg}" if msg.startswith("must") else f"{name}: {msg}")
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


_JSON_TYPE = {"str": "string", "int": "integer", "float": "number", "bool": "boolean", "dict": "object",
              "count": "integer"}


def schemas(plan: dict) -> tuple[dict, dict]:
    """(input_schema, output_schema) of the action's v2 call, derived from the plan."""
    props, required = {}, []
    for name, spec in (plan.get("inputs") or {}).items():
        t = spec.get("type", "string")
        p: dict = {"type": [t, "number"] if t == "string" and spec.get("coerce") else t}
        for k in ("pattern", "enum", "description", "default", "format", "minimum", "maximum"):
            if k in spec:
                p[k] = spec[k]
        if isinstance(spec.get("datetime_window"), dict):
            p["format"] = "date-time"
        elif spec.get("http_url"):
            p["format"] = "uri"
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
        never_null = bool(spec.get("required")) or spec.get("default") is not None or spec.get("type") == "count"
        if spec.get("type") == "list":
            return {"type": "array" if never_null else ["array", "null"], "items": {"type": "object"}}
        t = _JSON_TYPE[spec.get("type", "str")]
        return {"type": t if never_null else [t, "null"]}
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
    if v in (None, "") and "default" in spec:
        v = copy.deepcopy(spec["default"])
    if spec.get("type") == "count":          # the length of the list it points at; 0 for null
        return len(v) if isinstance(v, (list, dict)) else 0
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
    committed_click = False         # True once the commit click was started (stats.committed keeps its meaning)
    _level3 = False
    _commit_skipped = False         # a top-level commit step skipped by its `when` (P5.4)
    capture: dict | None = None     # what on_failure returned
    dry_run = False

    def __init__(self, plan: dict, input: dict | None = None, auth: dict | None = None, *, ai=None, state=None,
                 progress: Callable[[str, dict], None] | None = None, on_commit: Callable[[], None] | None = None,
                 solver: Callable | None = None, download: Callable[[str], str] | None = None,
                 timeout_ms: int | None = None, deadline_s: float | None = None, site: dict | None = None,
                 login: str = "run", on_goto: Callable[[str, str], None] | None = None,
                 after_goto: Callable[[str, str, str], None] | None = None,
                 budget_page_loads: int | None = None, pace_scale: float = 1.0, rng: random.Random | None = None,
                 dry_run: bool = False, local_tz=None,
                 on_failure: Callable[[object, str | None, str], dict | None] | None = None):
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
        # the runner re-checks a datetime_window with the runner's grace (P5.2): a job claimed a few minutes after
        # a submit at exactly the lower bound still runs
        self.input, self.auth = check_inputs(plan, input, auth, grace_s=WINDOW_GRACE_S)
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
        # Phase 5 (P5.3, P5.6, P5.7, P5.9)
        self.dry_run = bool(dry_run)
        self._level3 = _uses_level3(plan)
        try:
            self.local_tz = _when.zone(local_tz)
        except ValueError as e:
            raise PlanError(str(e)) from None
        self.on_failure = on_failure
        self.committed_click = False
        self._commit_skipped = False
        self.capture = None
        self.failure: dict | None = None        # {"step", "code", "message"} of the failure on_failure was told of
        self._failure_reported = False
        self._prefound: dict[str, object] = {}   # commit step id → its target, found before the handshake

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
            try:
                self._steps(self.plan["steps"])
            except _DryRunStop as d:
                return d.result
            out = self._final_output()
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
        LocalStop reaches the caller unchanged; any other failure is a PlanError.

        A write (P5.6): `on_commit` is called after the commit target is found and the latch is checked; only when
        it returns is the target clicked (`committed_click`). A dry run (P5.7) returns the dry-run output at the
        commit step. A failure after the first page load calls `on_failure(page, step, code)` once, before the tab
        closes (`capture` keeps what it returned)."""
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
            stopped = None
            try:
                self._steps(self.plan["steps"])
            except _DryRunStop as d:
                stopped = d.result
            if self._guard is not None:          # a latch after the last check (an optional step that failed)
                self._guard.check_latch(page)
            if self.after_goto is not None:
                self.after_goto(None, self._last_goto or "", page.url)
            if stopped is not None:
                return stopped
            out = self._final_output()
            self.ctx["output"] = out
            return out
        except LocalStop as e:
            stop = self._latched_stop(e.step) if e.code == "cancelled" else None
            if stop is not None:                # a latched safety page outranks a cancel: the cool-down is set
                self._attach_partial(stop)
                self._report_failure(stop)
                raise stop from None
            self._attach_partial(e)
            self._report_failure(e)
            raise
        except PlanError as e:
            # any terminal failure (a step's error, the deadline, a cancel) after a safety page latched is that
            # safety stop: the server sets the site's cool-down from its code
            stop = self._latched_stop(self.stats.failed_step)
            if stop is None and self._cancel_now():  # a cancel noticed by a wait or a lookup: a stop, with what was read
                stop = LocalStop("cancelled", CANCEL_MESSAGE, step=self.stats.failed_step)
            if stop is not None:
                self._attach_partial(stop)
                self._report_failure(stop)
                raise stop from None
            err = PlanError(self._scrub(str(e)))
            if _is_timeout(e):
                err._timeout = True
            self._report_failure(err)
            raise err from None
        except Exception as e:  # noqa: BLE001 — Playwright, the tab closed, on_commit's own error: reported, re-raised
            self._report_failure(e)
            raise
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
            for path in self._tmp:               # downloaded images (P5.3): deleted when the run ends
                try:
                    os.unlink(path)
                except OSError:
                    pass
            self._tmp = []

    def _final_output(self) -> dict:
        """The plan's output; in a dry run whose commit step was skipped by its `when`, wrapped as the dry-run
        output with `stopped_at` null (P5.7)."""
        out = build_output(self.plan["output"], self.ctx)
        if not self.dry_run:
            return out
        commit = next((st for st in self.plan["steps"] if st.get("commit")), None)
        return {"dry_run": True, "stopped_at": None,
                "would_commit": commit_words(commit) if commit is not None else None,
                "shown": {}, "discarded": False, "output_so_far": out}

    def _cancel_now(self) -> bool:
        """A cancel stops the run only before the commit click; after it the run goes on to its real end (P5.6)."""
        return bool(self.cancelled) and not self.committed_click

    def _report_failure(self, e: BaseException, code: str | None = None, step: str | None = None) -> None:
        """on_failure(page, step, code), once, for a local run that loaded a page (P5.9); its own errors are
        swallowed."""
        if not self._local or self.on_failure is None or self._failure_reported:
            return
        if self.usage.get("page_loads", 0) <= 0 or getattr(self, "page", None) is None:
            return
        if code is None:
            code = e.code if isinstance(e, LocalStop) else "job_timeout" if _is_timeout(e) else "plan_failed"
        if step is None:
            step = (e.step if isinstance(e, LocalStop) else None) or self.stats.failed_step
        message = e.message if isinstance(e, LocalStop) else str(e)
        self._failure_reported = True
        self.failure = {"step": step, "code": code, "message": self._scrub(str(message))[:500]}
        try:
            got = self.on_failure(self.page, step, code)
            self.capture = got if isinstance(got, dict) else None
        except Exception as err:  # noqa: BLE001 — evidence never changes how a run ends
            log.info("action_capture_failed", error=type(err).__name__)
            self.capture = None

    def _latched_stop(self, step: str | None) -> "LocalStop | None":
        """Local runs: the LocalStop of a safety page that already latched (else None), located at `step`."""
        if not self._local or self._guard is None or self._guard.latched is None:
            return None
        stop = self._guard.stop(*self._guard.latched, page=self.page)
        stop.step = step
        return stop

    def killed_stop(self, step: str | None) -> "LocalStop | None":
        """For a run whose browser had to be killed: the safety page that had latched by then (else None), located at
        `step`, with what the run had read. Called from another thread, so the page itself is not touched."""
        if not self._local or self._guard is None or self._guard.latched is None:
            return None
        stop = self._guard.stop(*self._guard.latched)
        stop.step = step
        self._attach_partial(stop)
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
        if self._cancel_now() or (self._deadline and time.monotonic() > self._deadline):
            raise _out_of_time()
        if "when" in st and not self._cond(st["when"], wait=False):
            self.stats.outcomes[sid] = "skipped"
            if st.get("commit"):
                self._commit_skipped = True
            return
        if st.get("type") == "verify" and self._commit_skipped:
            self.stats.outcomes[sid] = "skipped"     # P5.4: nothing was clicked, so there is nothing to verify
            return
        if st.get("note"):
            self.progress(str(st["note"]), {"step": sid})
        if st.get("commit") and (self._local or self.dry_run):
            self._before_commit(st, sid)         # P5.6: pace, target, latch, then on_commit (or the dry run's stop)
        elif st.get("commit"):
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
            self.committed_click = True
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
            cond = {k: v for k, v in st.items() if k not in ("id", "type", "message", "when", "in", "note", "code")}
            if not self._cond(cond, scope=st.get("in")):
                message = st.get("message") or "the page is not in the expected state"
                if st.get("code"):
                    raise LocalStop(st["code"], str(message), step=sid, evidence=self._evidence())
                raise _worded(message)
        elif t == "datetime":
            self._datetime_step(st, sid)
        elif t == "pick":
            self._pick(st, sid)
        elif t == "verify":
            self._verify(st, sid)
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
            if time.monotonic() >= deadline or self._cancel_now():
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
            if time.monotonic() >= deadline or self._cancel_now():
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
        committing = sid in self._prefound      # the commit step after the handshake: no pace, no new lookup
        pre = self._prefound.pop(sid, None)
        if self._local and do in PACED_DO and not committing and not (do == "click" and st.get("all")):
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
        elif do == "click" and st.get("all"):
            self._click_all(st, sid, scope, t)
        elif do == "click":
            if pre is not None:
                loc = pre                        # found (and scrolled to) before the handshake: click it now
            else:
                loc = self._find(st["target"], scope, sid, state, t)
                self._into_view(loc)
            loc.click(timeout=t, no_wait_after=bool(st.get("no_wait_after", False)))
        elif do == "type":
            self._type(st, sid, scope, t)
        elif do == "fill":
            value = self._r(st["value"])
            loc = self._find(st["target"], scope, sid, state, t)
            self._into_view(loc)
            loc.fill("" if value is None else str(value), timeout=t)
        elif do == "check":
            self._find(st["target"], scope, sid, state, t).check(timeout=t)
        elif do == "select":
            self._select(st, sid, scope, t)
        elif do == "upload" and st["file"].get("kind") == "image":
            self._upload_image(st, sid, scope, state, t)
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
                page_input.press(self.page, st["key"], limit_s=t / 1000)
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
        """Local runs: a cancel stops (LocalStop "cancelled"; not after the commit click), then a latched safety
        page stops."""
        if not self._local:
            return
        if self._cancel_now():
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
                raise _out_of_time()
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
            page_input.wheel(self.page, delta)     # a safety page that took its place: the wait below stops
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
                page_input.wheel(self.page, px)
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
            if time.monotonic() >= deadline or self._cancel_now():
                available = [o["text"] for o in options if o["value"]][:40]
                raise PlanError(f"option {wanted!r} not found. Available: {available}")
            self.page.wait_for_timeout(300)

    # -------------------------------------------------------------- writes (P5.3, P5.6, P5.7)
    def _before_commit(self, st: dict, sid: str) -> None:
        """A local write's commit step up to the click: its pace, the target (a missing one fails cleanly: nothing
        was clicked), the latch, then on_commit (the server's handshake). Nothing but the latch check separates
        the confirmation from the click. A dry run stops here instead (_DryRunStop)."""
        loc = None
        try:
            if self._local and st.get("do") in PACED_DO:
                self._pace("action")
            if "target" in st:
                try:
                    loc = self._find(st["target"], st.get("in"), sid, st.get("state", "visible"), self._t(st))
                except LocalStop:
                    raise
                except PlanError as e:
                    located = PlanError(f"step {sid}: {st.get('message') or e}")
                    located._located = True
                    raise located from None
                self._into_view(loc)
            self._poll()                         # the latch (and a cancel) right before the handshake
            if self.dry_run:
                raise _DryRunStop(self._dry_run_stop(st, sid))
            if self.on_commit:
                self.on_commit()                 # raises: nothing was clicked
        except Exception as e:  # noqa: BLE001 — on_commit's own errors too: nothing was clicked
            if isinstance(e, _DryRunStop):
                raise
            self.stats.outcomes[sid] = "failed"
            self.stats.failed_step = self.stats.failed_step or sid
            if isinstance(e, LocalStop) and e.step is None and e.code != "cancelled":
                e.step = sid
            raise
        self.committed_click = True              # from here on the outcome may be unknown
        self.stats.committed = True
        self._prefound[sid] = loc

    def _dry_run_stop(self, st: dict, sid: str) -> dict:
        """At the commit step of a dry run: read dry_run.show, capture the evidence (code "dry_run"), run
        dry_run.discard best effort → the dry-run output (P5.7)."""
        spec = self.plan.get("dry_run") if isinstance(self.plan.get("dry_run"), dict) else {}
        shown: dict = {}
        show = spec.get("show")
        if isinstance(show, dict):
            fields = {k: {kk: vv for kk, vv in f.items() if kk != "required"} for k, f in show["fields"].items()}
            step = {"id": "dry_run.show", "type": "extract", **show, "fields": fields}
            try:
                self._extract(step, "dry_run.show")
                shown = self.ctx["vars"].pop("dry_run.show", {}) or {}
            except LocalStop:
                raise
            except Exception as e:  # noqa: BLE001 — what could not be read is left out
                log.info("action_dry_run_show_failed", error=self._scrub(str(e))[:200])
                shown = {}
        output_so_far = lenient_output(self.plan["output"], self.ctx)
        self._report_failure(PlanError("dry run: stopped before the commit step"), code="dry_run", step=sid)
        discarded, before = False, self.stats.failed_step
        if spec.get("discard"):
            discarded = True
            for k, sub in enumerate(spec["discard"]):
                try:
                    self._one(sub, sub.get("id") or f"dry_run.discard.{k}")
                except LocalStop:
                    raise
                except Exception as e:  # noqa: BLE001 — best effort
                    discarded = False
                    log.info("action_dry_run_discard_failed", step=k, error=self._scrub(str(e))[:200])
            self.stats.failed_step = before
        self.stats.outcomes[sid] = "skipped"
        return {"dry_run": True, "stopped_at": sid, "would_commit": commit_words(st), "shown": shown,
                "discarded": discarded, "output_so_far": output_so_far}

    def _tick(self) -> None:
        """Between typed chunks: the cancel flag, the safety latch and the deadline."""
        self._poll()
        if self._deadline and time.monotonic() > self._deadline:
            raise _out_of_time()

    def _type(self, st: dict, sid: str, scope, t: int) -> None:
        """Type the value like a person (P5.3): click into the target, clear it, type each line in chunks of 1-6
        characters with a jittered per-key delay, newlines as Enter (or Shift+Enter), a visible typeahead
        dismissed with Escape before each newline and at the end; then check the field holds the text."""
        value = self._r(st["value"])
        value = "" if value is None else str(value)
        loc = self._find(st["target"], scope, sid, "visible", t)
        self._into_view(loc)
        loc.click(timeout=t)
        kb = self.page.keyboard
        if st.get("clear", True):
            kb.press("ControlOrMeta+A")
            kb.press("Delete")
        else:
            kb.press("ControlOrMeta+End")
        lo, hi = st.get("delay_ms") or TYPE_DELAY_DEFAULT
        newline = "Shift+Enter" if st.get("newline") == "shift_enter" else "Enter"
        dismiss = st.get("dismiss")
        for i, line in enumerate(value.split("\n")):
            if i:
                self._dismiss(dismiss)
                kb.press(newline)
            j = 0
            while j < len(line):
                self._tick()
                n = self._rng.randint(*TYPE_CHUNK)
                chunk, j = line[j:j + n], j + n
                delay = self._rng.uniform(lo, hi) * self.pace_scale
                for k, part in enumerate(chunk.split("\t")):
                    if k:
                        kb.insert_text("\t")    # a Tab key would move the focus
                    if part:
                        kb.type(part, delay=delay)
        self._dismiss(dismiss)
        if st.get("check_text", True):
            try:
                got = loc.evaluate("e => (e.tagName === 'INPUT' || e.tagName === 'TEXTAREA') ? e.value"
                                   " : (e.innerText || e.textContent || '')")
            except Exception:  # noqa: BLE001
                got = None
            if " ".join(str(got or "").split()) != " ".join(value.split()):
                raise PlanError("the field does not hold the typed text")

    def _dismiss(self, css) -> None:
        """Escape when the typeahead `css` is visible, so a pending suggestion is never picked (A87)."""
        if not css:
            return
        self.page.wait_for_timeout(max(1, int(60 * max(self.pace_scale, 0.5))))   # let the page draw it
        for sel in [css] if isinstance(css, str) else css:
            try:
                loc = self.page.locator(sel)
                if any(loc.nth(i).is_visible() for i in range(min(loc.count(), 5))):
                    page_input.press(self.page, "Escape")
                    return
            except Exception:  # noqa: BLE001 — a page mid-render: nothing to dismiss
                continue

    def _click_all(self, st: dict, sid: str, scope, t: int) -> None:
        """Click every visible match of the first alternative that has any, in DOM order, at most `max`; never a
        link or anything inside one; a quarter pace before each, a safety check after each (P5.3)."""
        alts, scope = self._alts(st["target"], scope)
        root = self._scope(scope)
        if root is None:
            return
        limit = int(st.get("max", CLICK_ALL_DEFAULT))
        handles: list = []
        for k, alt in enumerate(alts):
            try:
                found = self._locator(root, alt).element_handles()
            except Exception:  # noqa: BLE001
                continue
            keep = []
            for h in found:
                try:
                    if h.is_visible() and not h.evaluate("e => !!e.closest('a[href]')"):
                        keep.append(h)
                except Exception:  # noqa: BLE001 — detached meanwhile
                    continue
            if keep:
                handles = keep
                if k > 0:
                    self.stats.targets[sid] = k
                break
        for h in handles[:limit]:
            self._pace("short")
            try:
                if not h.is_visible():
                    continue
                h.click(timeout=min(t, 5000))
            except Exception:  # noqa: BLE001 — a toggle that went away is not a failure
                continue
            self.usage["expands"] += 1
            self._after_action()

    def _upload_image(self, st: dict, sid: str, scope, state: str, t: int) -> None:
        """An image downloaded on the runner (through the download hook: the agent's guard) and checked: at most
        max_mb, an image Content-Type that matches its magic bytes (P5.3, A88)."""
        fs = st["file"]
        url = str(self._r(fs["url"]))
        max_bytes = int(fs.get("max_mb", IMAGE_MAX_MB_DEFAULT)) * 1024 * 1024
        loc = self._find(st["target"], scope, sid, state, t)
        if self._download is not None:
            got = self._download(url, max_bytes=max_bytes)
        else:
            got = download_image(url, allow=self._allowed, max_bytes=max_bytes)
        path, ctype = (got[0], got[1]) if isinstance(got, (tuple, list)) else (got, None)
        self._tmp.append(path)
        check_image_file(path, ctype, max_bytes)
        loc.set_input_files(path, timeout=t)

    def _datetime_step(self, st: dict, sid: str) -> None:
        """vars[id] = {"iso", "utc", "offset", <name>: …}: the instant in the runner's zone (P5.2, P5.3)."""
        raw = self._r(st["from"])
        try:
            instant = _when.parse_iso(str(raw))
        except ValueError as e:
            raise PlanError(f"{st['from']} is not a date-time with an offset ({e})") from None
        local = instant.astimezone(self.local_tz)
        out = {"iso": _when.iso_local(local), "utc": _when.utc_text(instant), "offset": _when.offset_text(local)}
        for name, pattern in st["formats"].items():
            out[name] = _when.format_local(instant, pattern, self.local_tz)
        self.ctx["vars"][st.get("id") or sid] = out

    @staticmethod
    def _pick_match(kind: str, want, got) -> bool:
        if got is None or want is None:
            return False
        a, b = " ".join(str(want).split()).casefold(), " ".join(str(got).split()).casefold()
        if kind == "same_minute":
            try:
                x, y = _when.parse_iso(str(want)), _when.parse_iso(str(got))
            except ValueError:
                return False
            return x.replace(second=0, microsecond=0) == y.replace(second=0, microsecond=0)
        if kind == "prefix" and a:
            n = min(len(a), len(b), PICK_PREFIX_CHARS)
            return n >= min(PICK_PREFIX_MIN, len(a)) and a[:n] == b[:n]
        return a == b

    def _pick(self, st: dict, sid: str) -> None:
        """The first row of a vars list whose fields match → vars[id] = {"found", "absent", "row"} (P5.3)."""
        rows = lookup_path(self.ctx, st["from"])
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            raise PlanError(f"{st['from']} is not a list")
        want = {k: self._r(v) for k, v in st["where"].items()}
        match = st.get("match") or {}
        found = next((r for r in rows if isinstance(r, dict)
                      and all(self._pick_match(match.get(k, "equals"), v, r.get(k)) for k, v in want.items())), None)
        self.ctx["vars"][st.get("id") or sid] = {"found": found is not None, "absent": found is None,
                                                 "row": copy.deepcopy(found)}

        def fail(message: str):
            if st.get("code"):
                raise LocalStop(st["code"], message, step=sid, evidence=self._evidence())
            raise _worded(message)
        n = st.get("max_rows")
        if found is None and n and len(rows) >= int(n):
            fail(f"the list was cut at {n} rows: cannot tell whether it is there")
        if found is None and st.get("required"):
            fail(st.get("message") or f"no row of {st['from']} matched")
        if found is not None and st.get("absent"):
            fail(st.get("message") or f"a row of {st['from']} matched, and none should")

    def _verify(self, st: dict, sid: str) -> None:
        """The steps after the commit click; any failure in them is verify_failed (A82). A safety stop and the
        deadline keep their own codes."""
        try:
            self._steps(st["steps"], prefix=f"{sid}.")
        except LocalStop as stop:
            if stop.code not in PLAN_STOP_CODES:
                raise
            # A82: after the click a plan's own stop code (an expect / pick with `code`) is a verify that did not
            # find the result, never "not an admin"
            raise LocalStop("verify_failed", self._scrub(stop.message), step=stop.step or sid,
                            evidence=stop.evidence if stop.evidence is not None else self._evidence()) from None
        except PlanError as e:
            if _is_timeout(e):
                raise
            raise LocalStop("verify_failed", self._scrub(str(e)), step=self.stats.failed_step or sid,
                            evidence=self._evidence()) from None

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
        cache: dict = {}

        def text() -> str:
            if "text" not in cache:
                cache["text"] = self._text(root)
            return cache["text"]

        def html() -> str:
            if "html" not in cache:
                cache["html"] = self._html(root)
            return cache["html"]

        def soup():
            if "soup" not in cache:
                from bs4 import BeautifulSoup
                cache["soup"] = BeautifulSoup(html(), "html.parser")
            return cache["soup"]
        for name, f in (st.get("fields") or {}).items():
            v = self._field_value(f, text=text, html=html, soup=soup, plain=lambda: text().strip(),
                                  json_text=text, each=False)
            if v in (None, "") and f.get("required"):
                e = _worded(f.get("message") or f"could not read {name} from the page")
                e._seen = self._around(root)
                raise e
            out[name] = v
        self.ctx["vars"][st.get("into") or sid] = out

    @staticmethod
    def _css_value(soup, f: dict, self_too: bool = False):
        """The first alternative of f["css"] that matches → its attr or text; None when none matches. With
        `self_too` (an each row of a level-3 plan) an alternative that matches nothing inside the row is tried on
        the row itself (a row that carries its own `data-urn`)."""
        for sel in [f["css"]] if isinstance(f["css"], str) else f["css"]:
            el = soup.select_one(sel)
            if el is None and self_too and getattr(soup, "name", None) not in (None, "[document]"):
                import soupsieve
                try:
                    el = soup if soupsieve.match(sel, soup) else None
                except Exception:  # noqa: BLE001 — a selector soupsieve cannot read matches nothing
                    el = None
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
        limit = self._each_max(st)
        out: list[dict] = []
        for el in rows:
            if len(out) >= limit:
                break
            rec: dict | None = {}
            text = el.get_text("\n", strip=True)
            for name, f in st["fields"].items():
                v = self._field_value(f, text=lambda: text, html=lambda: str(el), soup=lambda: el,
                                      plain=lambda: el.get_text(" ", strip=True),
                                      json_text=lambda: el.get_text("", strip=True), each=True)
                if v in (None, "") and f.get("required"):
                    rec = None
                    break
                rec[name] = v if v != "" else None
            if rec is not None:
                out.append(rec)
        return out

    def _each_max(self, st: dict) -> int:
        """An each extract's `max`: an integer, or a template of one integer input rendered and clamped to
        1..100 (P5.3)."""
        m = st.get("max", EACH_DEFAULT_MAX)
        if isinstance(m, str):
            try:
                m = int(str(self._r(m)).strip())
            except (ValueError, TypeError, MissingValue):
                raise PlanError(f"max {st['max']} did not render to an integer") from None
        return max(1, min(int(m), EACH_MAX))

    def _field_value(self, f: dict, *, text, html, soup, plain, json_text, each: bool):
        """One extract field (P2.2, P3.4, P5.3). The value is read by `page`, `css` (+ `attr`), `json`, or the
        text; in a level-3 plan `regex` then applies to what was read (a field with only `regex` reads the text, or
        the HTML with `from: "html"`; before level 3 `regex` always reads the text or HTML, ahead of the rest); then `url`, `drop_re`, `whitespace`/`max_chars`, and `datetime` parses it. `kinds`
        answers the first kind whose selector matches, else `default`."""
        if "kinds" in f:
            root = soup()
            for k in f["kinds"]:
                for sel in [k["css"]] if isinstance(k["css"], str) else k["css"]:
                    try:
                        if root.select_one(sel) is not None:
                            return k["kind"]
                    except Exception:  # noqa: BLE001 — a selector bs4 cannot read matches nothing
                        continue
            return f.get("default")
        regex_done = False
        if "regex" in f and not self._level3:     # before level 3: regex reads the text (or HTML), ahead of the rest
            src = html() if f.get("from") == "html" else text()
            v, regex_done = self._regex(f, src), True
        elif "css" in f and not self._level3:
            v = self._css_value(soup(), f)
        elif "page" in f:
            v = self.page.title() if f["page"] == "title" else self.page.url
        elif "css" in f:
            v = self._css_value(soup(), f, self_too=each and self._level3)
        elif "json" in f:
            try:
                data = json.loads(json_text())
                v = lookup_path(data, f["json"]) if f["json"] else data
            except ValueError:
                v = None
        elif "regex" in f:
            src = html() if f.get("from") == "html" else text()
            v, regex_done = self._regex(f, src), True
        elif "datetime" in f:
            v = text()
        else:
            v = plain() if each else text().strip()
        if "regex" in f and not regex_done:
            v = self._regex(f, v) if isinstance(v, str) else None
        if each and isinstance(v, str):
            v = v.strip()
        if f.get("url"):
            v = self._as_url(v)
        if isinstance(v, str) and f.get("drop_re"):
            v = re.sub(f["drop_re"], "", v)
        v = shape_text(v, f)
        if isinstance(v, str) and (f.get("whitespace") or f.get("max_chars") or f.get("drop_re")):
            v = v.strip()
        if "datetime" in f:
            v = self._shown_time(v, f["datetime"])
        return v

    @staticmethod
    def _regex(f: dict, src: str):
        m = re.search(f["regex"], src)
        return (m.group(int(f.get("group", 1))) if m.groups() else m.group(0)) if m else None

    def _shown_time(self, v, spec: dict):
        """A time the page shows → ISO 8601 with the runner's offset, else None (P5.2's year rule)."""
        if not isinstance(v, str) or not v.strip():
            return None
        if spec.get("regex"):
            m = re.search(spec["regex"], v)
            if m is None:
                return None
            v = m.group(1)
        got = _when.parse_local(v, list(spec["formats"]), self.local_tz, datetime.now(timezone.utc))
        return _when.iso_local(got) if got is not None else None

    @staticmethod
    def _labels(spec: dict, html: str) -> dict:
        """A details panel as {label text: value text}: every `group` in the chosen `container` whose `label`
        element is followed by a value element. A value that is exactly one of `missing` (a placeholder such as
        "--") reads as empty."""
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
                text = " ".join(value.get_text(" ", strip=True).split())
                data[key] = "" if text in (spec.get("missing") or []) else text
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


def describe_step(st: dict) -> str:
    """One line for a step, for logs and the dashboard."""
    t, sid = st.get("type"), st.get("id") or st.get("type")
    if t == "browser" and st.get("do") == "scroll":
        line = f"{sid}: scroll {st['px'][0]}-{st['px'][1]} px × {st.get('times', 1)}"
    elif t == "browser" and st.get("do") == "type":
        line = f"{sid}: type {st.get('value')!r} into {target_phrase(st.get('target'))}"
    elif t == "browser":
        line = f"{sid}: {st['do']}" + (" all" if st.get("all") else "") + (f" {st['url']}" if st.get("url") else "")
        if st.get("target") is not None:
            line += f" {target_phrase(st['target'])}"
    elif t == "session":
        line = (f"{sid}: session (reuse or log in, {len(st['login'])} login step(s))" if st.get("login")
                else f"{sid}: session (signed in by hand on a local runner)")
    elif t == "captcha":
        line = f"{sid}: captcha (read by the AI)"
    elif t == "any_of":
        line = f"{sid}: any_of ({len(st['alternatives'])} alternatives)"
    elif t == "pace":
        line = f"{sid}: pace" + (f" {st.get('min_ms', '')}-{st.get('max_ms', '')} ms"
                                 if "min_ms" in st or "max_ms" in st else " (the plan's)")
    elif t == "collect":
        line = f"{sid}: collect {st.get('collector')} into {st.get('into') or sid}"
    elif t == "datetime":
        line = f"{sid}: datetime from {st.get('from')} as {', '.join(st.get('formats') or {})}"
    elif t == "pick":
        line = f"{sid}: pick from {st.get('from')} where {', '.join(st.get('where') or {})}" + (
            " (required)" if st.get("required") else " (must be absent)" if st.get("absent") else "")
    elif t == "verify":
        line = f"{sid}: verify ({len(st.get('steps') or [])} step(s) after the commit)"
    else:
        line = f"{sid}: {t}"
    if st.get("commit"):
        line += " · COMMIT"
    return line


def describe(plan: dict) -> list[str]:
    """One line per top-level step, for logs and the dashboard."""
    return [describe_step(st) for st in plan.get("steps") or []]


def _target_words(target) -> str:
    """A target's first alternative in words: 'button "Schedule"', 'css [role='textbox']' (write_summary's
    commit `target`, kept as it was)."""
    alts = target.get("any") if isinstance(target, dict) and "any" in target else target
    alt = (alts[0] if isinstance(alts, list) and alts else alts) if alts else {}
    if not isinstance(alt, dict):
        return str(alt)
    if "role" in alt:
        return f"{alt['role']} \"{alt['name']}\"" if alt.get("name") else str(alt["role"])
    for k in ("label", "text", "placeholder", "test_id", "css"):
        if k in alt:
            return f"{k} {alt[k]}"
    return json.dumps(alt)[:70]


PHRASE_MAX = 60                                                  # characters of one name or selector in a line


def _clip(value, n: int = PHRASE_MAX) -> str:
    """One line of at most n characters, cut at a word boundary (never mid-token) and ellipsized."""
    s = " ".join(str(value).split())
    if len(s) <= n:
        return s
    cut = s[:n - 1]
    sp = cut.rfind(" ")
    if sp >= n // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;:([{") + "…"


def _alt_rank(alt) -> int:
    """Which alternative reads best for a person: a role with a name, then text, then a label, CSS last."""
    if not isinstance(alt, dict):
        return 9
    if alt.get("role") and alt.get("name"):
        return 0
    for rank, k in enumerate(("text", "label", "placeholder", "role", "test_id", "css"), 1):
        if k in alt:
            return rank
    return 8


def _alt_phrase(alt) -> str:
    if not isinstance(alt, dict):
        return _clip(alt)
    if alt.get("role") and alt.get("name"):
        return f"{alt['role']} \"{_clip(alt['name'])}\""
    if "text" in alt:
        return f"text \"{_clip(alt['text'])}\""
    if "label" in alt:
        return f"field labelled \"{_clip(alt['label'])}\""
    if "placeholder" in alt:
        return f"field with placeholder \"{_clip(alt['placeholder'])}\""
    if alt.get("role"):
        return str(alt["role"])
    if "test_id" in alt:
        return f"test id \"{_clip(alt['test_id'])}\""
    if "css" in alt:
        css = alt["css"]
        return "css " + _clip(css if isinstance(css, str) else " | ".join(map(str, css)))
    return _clip(json.dumps(alt))


def target_phrase(target) -> str:
    """A target in words, from its most readable alternative: 'button "Schedule"', 'text "Start a post"',
    'field labelled "Date"', 'css input[type=file]' (P5.13)."""
    alts = target.get("any") if isinstance(target, dict) and "any" in target else target
    alts = alts if isinstance(alts, list) else [alts] if alts else []
    if not alts:
        return "(no target)"
    return _alt_phrase(min(alts, key=_alt_rank))


def commit_words(st: dict) -> str:
    """The commit step as a person reads it: 'clicks button "Schedule" (Scheduling the post)' (P5.13: the lock
    dialog's commit line and a dry run's would_commit)."""
    do = str(st.get("do") or st.get("type") or "step")
    verb = {"click": "clicks", "press": "presses", "type": "types into", "fill": "fills",
            "select": "selects in", "check": "checks", "upload": "uploads into"}.get(do, f"{do}s")
    line = f"{verb} {target_phrase(st.get('target'))}" if st.get("target") is not None else verb
    if st.get("note"):
        line += f" ({_clip(st['note'])})"
    return line


def write_summary(plan: dict) -> dict:
    """What a write plan does, for the lock dialog (P5.13): {"commit", "types", "attach", "verify", "dry_run"}.
    commit: {"step", "describe", "target"} of the commit step (or None); types: [{"step", "target", "inputs",
    "value"}] for every type step; attach: [{"step", "kind", "inputs", "max_mb"}] for every upload; verify:
    {"step", "steps": [lines]} or None; dry_run: {"show": [field names], "discard": [lines]} or None."""
    steps = [st for st in (plan.get("steps") or []) if isinstance(st, dict)] if isinstance(plan, dict) else []
    every = list(_walk(steps))

    def inputs_of(tpl) -> list[str]:
        return [p.split(".", 1)[1] for p in _PLACEHOLDER.findall(tpl if isinstance(tpl, str) else "")
                if p.startswith("input.")]
    commit = next((st for st in steps if st.get("commit")), None)
    verify = next((st for st in steps if st.get("type") == "verify"), None)
    dr = plan.get("dry_run") if isinstance(plan, dict) and isinstance(plan.get("dry_run"), dict) else None
    return {
        "commit": None if commit is None else {"step": commit.get("id"), "describe": commit_words(commit),
                                               "target": _target_words(commit.get("target"))},
        "types": [{"step": st.get("id"), "target": target_phrase(st.get("target")), "inputs": inputs_of(st.get("value")),
                   "value": st.get("value")}
                  for st in every if st.get("type") == "browser" and st.get("do") == "type"],
        "attach": [{"step": st.get("id"), "kind": (st.get("file") or {}).get("kind"),
                    "inputs": inputs_of((st.get("file") or {}).get("url")),
                    "max_mb": (st.get("file") or {}).get("max_mb", IMAGE_MAX_MB_DEFAULT)
                    if (st.get("file") or {}).get("kind") else None}
                   for st in every if st.get("type") == "browser" and st.get("do") == "upload"],
        "verify": None if verify is None else {"step": verify.get("id"),
                                               "steps": [describe_step(x) for x in verify.get("steps") or []
                                                         if isinstance(x, dict)]},
        "dry_run": None if dr is None else {
            "show": list(((dr.get("show") or {}).get("fields") or {}).keys()),
            "discard": [describe_step(x) for x in dr.get("discard") or [] if isinstance(x, dict)]},
    }


# ------------------------------------------------------------------ images for upload steps (P5.3, A88)

_IMAGE_MAGIC = (("image/jpeg", lambda b: b[:3] == b"\xff\xd8\xff"),
                ("image/png", lambda b: b[:8] == b"\x89PNG\r\n\x1a\n"),
                ("image/gif", lambda b: b[:6] in (b"GIF87a", b"GIF89a")),
                ("image/webp", lambda b: b[:4] == b"RIFF" and b[8:12] == b"WEBP"))
_IMAGE_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}


def sniff_image(head: bytes) -> str | None:
    """The image type its first bytes say (JPEG, PNG, GIF, WebP), else None."""
    return next((mime for mime, ok in _IMAGE_MAGIC if ok(head or b"")), None)


def check_image_file(path: str, content_type: str | None, max_bytes: int) -> str:
    """PlanError("the image could not be used: …") unless the file is at most max_bytes, its bytes are a JPEG,
    PNG, GIF or WebP image and (when given) its Content-Type is that same type → the type."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        raise PlanError("the image could not be used: the downloaded file is not readable") from None
    if size > max_bytes:
        raise PlanError(f"the image could not be used: it is larger than {max_bytes // (1024 * 1024)} MB")
    ctype = (content_type or "").split(";")[0].strip().lower() or None
    if ctype is not None and ctype not in IMAGE_TYPES:
        raise PlanError(f"the image could not be used: it is served as {ctype[:60]}, not as a JPEG, PNG, GIF or "
                        "WebP image")
    sniffed = sniff_image(head)
    if sniffed is None:
        raise PlanError("the image could not be used: its bytes are not a JPEG, PNG, GIF or WebP image")
    if ctype is not None and sniffed != ctype:
        raise PlanError(f"the image could not be used: it is served as {ctype} but its bytes are {sniffed}")
    return sniffed


def download_image(url: str, allow: Callable[[str], bool], max_bytes: int = IMAGE_MAX_MB_DEFAULT * 1024 * 1024,
                   dir: str | None = None, timeout_s: float = 30) -> tuple[str, str]:
    """Download one image for an upload step → (path, content type). Every hop passes core.urls.strict_url and
    `allow` (the caller's SSRF guard); no cookie, header or credential is sent (cookies set by a hop are
    dropped); at most `max_bytes`; the Content-Type must be an image type and match the magic bytes. The file is
    written under `dir` (default: the system temp dir); the caller deletes it. PlanError("the image could not be
    used: …") otherwise."""
    import http.cookiejar

    import httpx

    from scraper0.core.urls import strict_url
    jar = http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    current = url
    try:
        with httpx.Client(timeout=timeout_s, follow_redirects=False, cookies=jar, trust_env=False) as client:
            for _ in range(6):
                try:
                    strict_url(current)
                except ValueError as e:
                    raise PlanError(f"the image could not be used: its URL is not valid ({e})") from None
                if not allow(current):
                    raise PlanError("the image could not be used: its URL is not a public address as seen from "
                                    "this machine")
                with client.stream("GET", current, headers={"Accept": "image/*"}) as resp:
                    if resp.is_redirect and resp.headers.get("location"):
                        current = urljoin(current, resp.headers["location"])
                        continue
                    if resp.status_code != 200:
                        raise PlanError(f"the image could not be used: the download answered HTTP {resp.status_code}")
                    ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                    if ctype not in IMAGE_TYPES:
                        raise PlanError(f"the image could not be used: it is served as {ctype[:60] or 'nothing'}, "
                                        "not as a JPEG, PNG, GIF or WebP image")
                    declared = resp.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise PlanError(f"the image could not be used: it is larger than "
                                        f"{max_bytes // (1024 * 1024)} MB")
                    fd, path = tempfile.mkstemp(prefix="s0_image_", suffix=_IMAGE_EXT[ctype], dir=dir)
                    size = 0
                    try:
                        with os.fdopen(fd, "wb") as f:
                            for chunk in resp.iter_bytes(65536):
                                size += len(chunk)
                                if size > max_bytes:
                                    raise PlanError(f"the image could not be used: it is larger than "
                                                    f"{max_bytes // (1024 * 1024)} MB")
                                f.write(chunk)
                        check_image_file(path, ctype, max_bytes)
                    except BaseException:
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
                        raise
                    return path, ctype
            raise PlanError("the image could not be used: its URL redirected too many times")
    except httpx.HTTPError as e:
        raise PlanError(f"the image could not be used: the download failed ({type(e).__name__})") from None


# ------------------------------------------------------------------ conditions on any page (agent login)

def _site_id_of(base_url: str) -> str:
    """The site id the server gives this base URL — the one rule in core/safety.py (matches
    services/sites.parse_base_url, keeps the port: http://127.0.0.1:8765 → 127-0-0-1-8765)."""
    from scraper0.core import safety
    return safety._site_id_of(base_url)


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
