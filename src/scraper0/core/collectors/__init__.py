"""Collectors: vetted algorithms a plan's `collect` step runs on the run's page (spec/local-runner.md P3.3, P3.4,
A56).

A collector is a module with `collect(env: CollectEnv) -> dict` and, optionally, `validate(step: dict) -> None`.
Everything site-specific (selectors, labels, limits) comes from the step; the engine gives the collector its
services (pace, wheel, safety checkpoint, publish, …) through `CollectEnv` (core/action_plans.py).

Built-in collectors are imported lazily, on the first `validate` or `run` that names them, so importing the plan
engine (or the runner agent) never loads them. Standard library only (P3.14).
"""
from __future__ import annotations

import importlib

BUILTIN = {"feed_posts": "scraper0.core.collectors.feed_posts"}
_REGISTRY: dict[str, object] = {}


def _error(message: str):
    from scraper0.core.plans import PlanError
    return PlanError(message)


def register(name: str, module) -> None:
    """Make `module` the collector called `name` (tests; a registered name wins over a built-in one)."""
    if not isinstance(name, str) or not name:
        raise ValueError("a collector needs a name")
    if not callable(getattr(module, "collect", None)):
        raise ValueError("a collector module needs collect(env)")
    _REGISTRY[name] = module


def unregister(name: str) -> None:
    """Remove a collector registered by a test."""
    _REGISTRY.pop(name, None)


def known() -> list[str]:
    return sorted(set(BUILTIN) | set(_REGISTRY))


def _module(name):
    if isinstance(name, str) and name in _REGISTRY:
        return _REGISTRY[name]
    if not isinstance(name, str) or name not in BUILTIN:
        raise _error(f"unknown collector {name!r} (known: {', '.join(known())})")
    try:
        return importlib.import_module(BUILTIN[name])
    except ImportError as e:
        raise _error(f"the collector {name} is not available in this checkout ({type(e).__name__})") from None


def validate(step: dict) -> None:
    """The generic shape of a collect step, then the collector's own validate. PlanError naming the problem."""
    if not isinstance(step, dict):
        raise _error("a collect step must be an object")
    sid = step.get("id") or "collect"
    name = step.get("collector")
    if not isinstance(name, str) or not name:
        raise _error(f"step {sid}: collect needs a collector name")
    mod = _module(name)
    if "into" in step and not (isinstance(step["into"], str) and step["into"]):
        raise _error(f"step {sid}: into must be a variable name")
    limits = step.get("limits")
    if not isinstance(limits, dict):
        raise _error(f"step {sid}: collect needs limits: {{name: integer or template}}")
    for k, v in limits.items():
        if isinstance(v, bool) or not isinstance(v, (int, str)) or (isinstance(v, str) and not v.strip()):
            raise _error(f"step {sid}: limit {k} must be an integer or a template such as \"{{input.{k}}}\"")
    if not isinstance(step.get("selectors"), dict):
        raise _error(f"step {sid}: collect needs selectors: {{name: value}}")
    own = getattr(mod, "validate", None)
    if callable(own):
        own(step)


def run(step: dict, env) -> dict:
    """Run the step's collector on `env` → its result. A LocalStop raised through env passes through unchanged."""
    return _module(step.get("collector")).collect(env)
