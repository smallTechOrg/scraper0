# AI in the local runner (the AI-native lens)

Scope: the local-runner capability ([local-runner.md](local-runner.md), [roadmap.md](roadmap.md)). The rest of
scraper0's AI use (learning list actions, the per-tenant event filter, captcha steps) is described in
[architecture.md](architecture.md) and [recipes.md](recipes.md) and is unchanged.

## The rule this capability inherits

"Learning uses AI where it must. Running a locked plan uses none." For the local runner this is absolute, and it is
what the project calls the **0token architecture**:

- **A locked local action runs on the runner with zero LLM calls.** The agent package (`src/scraper0/agent/`)
  contains no AI client, receives no AI key, and never calls router0. A job payload carries a URL (Phase 1) or a
  locked plan (Phase 2 on), and the runner executes it deterministically.
- **AI appears only in learn/repair, on the server, through router0** (`core/llm.py`, `services/ai.py`), with the
  existing provider resolution, per-tenant budget and `ai_usage` accounting. Its output is always a **draft**
  version; only an admin's lock makes it run.

## Conclusion per phase

| Phase | AI capability | Why |
|---|---|---|
| 1. Pair a runner and render a page | **No AI capability needed** | Pairing, polling, rendering and returning a page are deterministic transport. |
| 2. LinkedIn reads and sign-in state | **No AI capability needed** | Plans are written by hand and run as data; logged-in detection is a plan condition; redaction is pattern rules plus the profile's own cookie values; pacing is a counter. |
| 3. LinkedIn reads for sales0 | **No AI capability needed** | Post cards are read by a vetted collector with selectors from the plan; safety pages are classified by URL, status, cookie and marker rules; pacing is bounded random numbers; budgets and cool-downs are counters. sales0's own AI triage of the posts stays in sales0. |
| 4. sales0 adopts the contract (sales0 repo) | **No AI capability needed in scraper0** | An HTTP adapter in sales0; nothing changes on scraper0's run path. |
| 5. Posting as a LinkedIn company page | **No AI capability needed** | A write must do exactly what was locked; evidence capture is a screenshot, not a judgement; the post text is content0's. |
| 6. Learn from failures, repair, queue | **Yes: plan repair** (composition below) | A broken selector or a changed flow is the one place where reading a page with judgement saves a person's time. |

Opportunities considered for Phases 1–5 and rejected, one line each (pattern numbers from the agentic-AI catalogue):

- **AI picks which runner or account to use (Routing, 2):** no. The caller names the account; isolation must be a
  database predicate, not a model's choice.
- **AI drives the browser step by step (Tool Use, 5; Planning, 6):** no. An agent clicking around a person's
  signed-in LinkedIn is unbounded, slow, costly per run and unreviewable; a locked plan is none of those.
- **AI decides whether the session is logged in:** no. `logged_in` is a visible-element condition in the plan;
  a wrong guess either leaks a "logged out" page as data or blocks a working session.
- **AI summarises or structures the rendered page on the runner:** no. The runner returns what the page held;
  structuring is the plan's `extract` steps (Phase 2) or the caller's job.
- **AI solves captchas on the runner (existing `captcha` step):** no. A captcha in a person's own session is a
  signal to stop and show them the window; a plan with a `captcha` step cannot be local.
- **AI writes or rewrites the post text (content0's domain):** no. scraper0 posts the input it was given, byte for
  byte; generating content is the caller's capability.
- **AI retries a failed write differently (Exception Handling and Recovery, 12):** no. A write is never retried
  automatically; the outcome rules of `write_records` stand.
- **AI classifies failures at run time:** no. The runner reports a fixed error code and the failed step id.

- **AI decides what is a secret before a result leaves the machine (Guardrails, 18):** no. Redaction must be
  deterministic, run offline on the person's machine and be testable token by token; a model there would also need
  an AI client on the runner ([local-runner.md](local-runner.md) P2.1).
- **AI extracts LinkedIn fields when a selector misses:** no. A missed field is `null` or `plan_failed` with the
  step; fixing it is a new draft version (by hand now, by repair in Phase 6), never a model guessing on the run path.
- **AI decides whether a page is a LinkedIn safety page (Guardrails, 18):** no. A stop must be immediate, offline
  and testable against fixtures; sales0's rules (status 429/999, path rules, the session cookie, markers) are
  deterministic and proven on real accounts ([local-runner.md](local-runner.md) P3.5).
- **AI chooses when to stop scrolling, or which posts deserve a permalink (Planning, 6; Resource-Aware
  Optimization, 16):** no. Bounded counters (no-growth scrolls, caps, the call's deadline) bound the account's
  exposure exactly; relevance is sales0's triage, after the read.
- **AI paces the run to look human:** no. Uniform random waits in fixed bounds are what sales0 runs today; a model
  adds cost and no safety.

A test in Phase 1 asserts the rule: importing `scraper0.agent` does not import `scraper0.core.llm` or
`scraper0.services.ai`, and a local job's result has no AI calls. Phase 2 tightens it ([local-runner.md](local-runner.md)
P2.8, P2.13): the agent's import set also excludes `scraper0.services`, `core.llm_extract`, `core.crawler`,
`core.captcha`, `curl_cffi` and `bs4`; a plan with an AI step cannot be locked as local, is refused by the runner
(`invalid_plan`) and by `complete` (`stats.ai_calls` must be 0).

Phase 3 keeps the proof: the new modules (`core/safety.py`, `core/pace.py`, `core/collectors/`) are standard library
plus the Playwright page they are given, the agent's import-set test still forbids every AI module, and `complete`
still refuses `ai_calls` ≠ 0.

## Phase 6 composition: repairing a local plan

**Patterns.** Exception Handling and Recovery (12): a failure is the trigger and the input. Prompt Chaining (1):
diagnose, then patch. Reflection (4): the patch is checked by running it, not by asking the model whether it is
right. Human-in-the-Loop (13): an admin locks. Guardrails (18): what a patch may change is bounded. Resource-Aware
Optimization (16): a call budget per repair and the tenant's AI budget. Evaluation and Monitoring (19): every
repair's outcome is recorded.

**Trigger.** `POST /v2/sites/{site}/actions/{name}/repair` on a local plan action (tenant admin), the existing
endpoint. It creates the draft version and a `site_learn` job immediately, as repair does today. The job runs on
Cloud Run (it is a server job, not a local job); only its dry-run node hands work to a runner.

**State** (one dict, persisted in the job's progress events so a repair can be read back):

```
{"site_id", "action", "base_version", "draft_version",
 "failures": [{"job_id", "failed_step", "error_code", "message", "page_text", "dom_excerpt", "screenshot"?}],
 "plan": <the locked plan>, "diagnosis": {"step_id", "cause", "confidence"} | null,
 "patch": [<plan edit>] | null, "candidate": <patched plan> | null,
 "dry_run": {"job_id", "status", "failed_step", "plan_run"} | null,
 "attempt": 0, "ai_calls": 0, "notes": []}
```

**Nodes.**

| Node | AI | What it does |
|---|---|---|
| `collect` | no | Loads the latest failures of the locked version (at most 3) with their evidence, and the locked plan. No evidence → finalize as failed: "run the action once so there is a failure to learn from". |
| `diagnose` | yes (text; vision when a screenshot exists) | Given the failed step, its targets, the error and the DOM excerpt: which step broke and why (target moved, new interstitial, flow changed, logged out, site refused). `logged out` and `site refused` end the repair with that finding: they are not plan faults. |
| `patch` | yes (text) | Proposes edits as data: new ordered `target` alternatives for a step, a `wait_for`, an optional step to dismiss an interstitial. Output is a list of edits against step ids, never a whole new plan. |
| `guard` | no | Applies the edits and rejects the candidate unless: `action_plans.validate` passes; mode, inputs, output fields, `auth` and the `commit` step's identity are unchanged; no step was added after the commit step; no new host appears in any `goto`; no `captcha` step was added. |
| `dry_run` | no | Submits a local job `type: "plan_dry_run"` to the runner of the admin who asked (or the `run_as` they named): the plan runs up to, and never into, the commit step, with the last failure's input. Zero tokens on the runner. |
| `finalize` | no | Writes the candidate and the dry run into the draft version (`implementation_snapshot.plan`, `preview`), or marks the draft `broken` with `preview.error`. |

**Edges.**

```
collect ──▶ diagnose ──▶ patch ──▶ guard ──(ok)──▶ dry_run ──(passed)──▶ finalize(draft ready)
                ▲                     │(rejected)       │(failed at a step)
                └──── attempt += 1 ◀──┴─────────────────┘        attempt < 2 → back to diagnose with the new evidence
                                                                  attempt = 2 → finalize(broken)
diagnose ──(logged out | site refused | not a plan fault)──▶ finalize(broken, with the finding)
```

**Error handler.** One handler around every node: an `LLMError`, no provider, or a spent budget ends the repair
with the draft `broken` and `preview.error` set to the reason ("AI unavailable: …"), exactly as a failed learn does
today. A dry run that cannot start (`runner_offline`, `runner_needs_login`) ends it with that code: the repair is
not retried in the background. Nothing here can touch the locked version.

**Finalize.** The draft holds the patched plan, the dry run's `plan_run` as its preview, and a `repair` note:
diagnosis, edits, attempts, AI calls and cost. The admin sees the diff against the locked plan and the dry-run
result, and locks or discards. Locking is the only way a repaired plan reaches callers, and a write plan's dry run
never having passed its commit step is stated on the lock dialog.

**Concurrency.** One repair per action at a time (the existing one-draft-being-learned rule). The graph is
sequential; it holds no DB session across an AI call or while waiting for the runner.

**Budget.** At most 4 AI calls per repair (2 attempts × diagnose + patch), each recorded in `ai_usage` with purpose
`repair`, against the tenant's provider and budget.

**Assembly (pseudocode).** A plain function in `services/site_runs.py` style; no agent framework is added.

```python
def repair_local_plan(job_id, tenant_id, inp, rep, ai) -> dict:
    st = collect(inp)                                   # raises JobFailed when there is nothing to learn from
    while st["attempt"] < 2:
        st["diagnosis"] = diagnose(st, ai)              # AI
        if st["diagnosis"]["cause"] in NOT_A_PLAN_FAULT:
            return finalize(st, broken=st["diagnosis"]["cause"])
        st["patch"] = propose_patch(st, ai)             # AI
        ok, why = guard(st)                             # deterministic
        if ok:
            st["dry_run"] = dry_run_on_runner(st)       # a local job; zero tokens
            if st["dry_run"]["status"] == "passed":
                return finalize(st)
            st["failures"].insert(0, evidence_of(st["dry_run"]))
        else:
            st["notes"].append(why)
        st["attempt"] += 1
    return finalize(st, broken="no patch passed the dry run")
```

**Models.** Whatever the tenant's (or the shared) router0 provider is configured with: text model for `diagnose`
and `patch`, the provider's vision model when a screenshot is attached. Nothing is hard-coded; providers are
managed in the dashboard as today.

**Prompts** live as files next to the code (`src/scraper0/prompts/repair_diagnose.txt`, `repair_patch.txt`), are
versioned, and receive scrubbed evidence only: no `auth` values, no cookies, no input fields marked secret in the
plan.

> **Assumed:** Repair is limited to 2 attempts and 4 AI calls, and a patch may only change targets, waits and optional pre-commit steps. A flow that changed more than that is repaired by a person adding a new plan version, as today.

> **Assumed:** No agent framework (LangGraph or similar) is added: the graph has six nodes and one loop, and the project's rule is no new frameworks.
