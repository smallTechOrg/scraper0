"""The page budget of local jobs per (person, site) (spec/local-runner.md P3.6, A57 to A59), slice S: reserve with
`n`, the `page_loads` refusal, settle, refunds of never-claimed jobs, the `daily_page_loads` setting, concurrency and
the Asia/Kolkata day. Offline; on the suite's database (SQLite, or Postgres in the suite's Postgres pass)."""
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update
from test_local_calls import err
from test_local_plans import BASE, SITE, Level2Runner, profile_read, world  # noqa: F401 - fixture
from test_pacing import people, refused, row  # noqa: F401 - fixture
from test_v2 import H, app, settings, tenants  # noqa: F401 - fixtures

from scraper0.db.models import Job, Runner, RunnerPacing, Site
from scraper0.db.session import session_scope
from scraper0.services import pacing, runners
from scraper0.services.pacing import Limits
from scraper0.services.sites import SiteError

UTC = timezone.utc
T0 = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)          # 11:30 in Asia/Kolkata
LOOSE = Limits(0, 100_000, 2000)


def loads(user_id="u_asha", site_id="linkedin-com") -> int:
    return row(user_id, site_id).day_page_loads


# ------------------------------------------------------------------ reserve with n

def test_reserve_counts_n_page_loads_and_returns_the_budget(people):  # noqa: F811
    assert pacing.reserve("u_asha", "linkedin-com", LOOSE, T0) == {"page_loads": 1, "day": "2026-12-22"}
    assert pacing.reserve("u_asha", "linkedin-com", LOOSE, T0, page_loads=3) == {"page_loads": 3, "day": "2026-12-22"}
    r = row()
    assert (r.day, r.day_count, r.day_page_loads) == ("2026-12-22", 2, 4)
    # a malformed n counts as one page load (a render, a plan without a bound)
    for bad in (None, True, -2, 1.5, "2"):
        assert pacing.reserve("u_asha", "linkedin-com", LOOSE, T0, page_loads=bad)["page_loads"] == 1
    assert loads() == 9


def test_the_page_loads_refusal_its_message_and_nothing_counted(people):  # noqa: F811
    li = Limits(0, 100_000, 2000)
    pacing.reserve("u_asha", "linkedin-com", li, T0, page_loads=1999)
    e = refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, T0 + timedelta(seconds=1), page_loads=2))
    assert e.extra == {"retry_after_s": 12 * 3600 + 30 * 60 - 1, "limit": "page_loads"}    # to midnight India time
    assert e.message == ("linkedin-com allows 2000 page loads per person a day: 1999 are used and this call needs 2")
    r = row()
    assert (r.day_count, r.day_page_loads) == (1, 1999)                          # the refusal counted nothing
    assert pacing.reserve("u_asha", "linkedin-com", li, T0, page_loads=1)["page_loads"] == 1   # exactly the cap
    refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, T0))
    # a call that needs more than the whole cap is refused even on a fresh day
    e = refused(lambda: pacing.reserve("u_bob", "linkedin-com", Limits(0, 10, 2), T0, page_loads=3))
    assert e.extra["limit"] == "page_loads" and "0 are used and this call needs 3" in e.message


def test_refusal_order_cooldown_page_loads_daily_interval(people):  # noqa: F811
    li = Limits(20, 1, 1)
    pacing.reserve("u_asha", "linkedin-com", li, T0)
    # interval, daily and page loads all hold: page_loads is named first
    assert refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, T0 + timedelta(seconds=1))).extra["limit"] \
        == "page_loads"
    assert refused(lambda: pacing.reserve("u_asha", "linkedin-com", Limits(20, 1, 10),
                                          T0 + timedelta(seconds=1))).extra["limit"] == "daily"
    assert refused(lambda: pacing.reserve("u_asha", "linkedin-com", Limits(20, 10, 10),
                                          T0 + timedelta(seconds=1))).extra["limit"] == "interval"
    with session_scope() as s:
        assert pacing.after_failure(s, "u_asha", "linkedin-com", "site_captcha", T0)["kind"] == "captcha"
    e = refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, T0 + timedelta(seconds=60)))
    assert e.extra["limit"] == "cooldown" and e.extra["cooldown_kind"] == "captcha"
    assert e.extra["retry_after_s"] == 840                                       # 15 min from T0, 60 s gone
    assert "linkedin-com reads are paused until 11:45 India time after a captcha" in e.message


# ------------------------------------------------------------------ settle

def test_settle_refunds_charges_and_keeps(people):  # noqa: F811
    budget = pacing.reserve("u_asha", "linkedin-com", LOOSE, T0, page_loads=3)
    with session_scope() as s:
        pacing.settle(s, "u_asha", "linkedin-com", budget, 1)                    # 2 unused: refunded
    assert loads() == 1
    budget = pacing.reserve("u_asha", "linkedin-com", LOOSE, T0, page_loads=1)
    with session_scope() as s:
        pacing.settle(s, "u_asha", "linkedin-com", budget, 4)                    # an overrun is charged (A59)
    assert loads() == 5
    budget = pacing.reserve("u_asha", "linkedin-com", LOOSE, T0, page_loads=2)
    with session_scope() as s:
        pacing.settle(s, "u_asha", "linkedin-com", budget, None)                 # no report: all kept
        pacing.settle(s, "u_asha", "linkedin-com", budget, -1)                   # not a count: all kept
        pacing.settle(s, "u_asha", "linkedin-com", budget, True)
        pacing.settle(s, "u_asha", "linkedin-com", None, 0)                      # a Phase 2 job: no budget
        pacing.settle(s, "u_asha", "linkedin-com", {"page_loads": "2", "day": "2026-12-22"}, 0)
        pacing.settle(s, "u_asha", "linkedin-com", budget, 2)                    # used exactly what it reserved
    assert loads() == 7


def test_settle_changes_only_the_reserved_day_and_never_goes_below_zero(people):  # noqa: F811
    budget = pacing.reserve("u_asha", "linkedin-com", LOOSE, T0, page_loads=2)
    pacing.reserve("u_asha", "linkedin-com", LOOSE, T0 + timedelta(days=1))       # the next India day: 1 counted
    with session_scope() as s:
        pacing.settle(s, "u_asha", "linkedin-com", budget, 0)                    # yesterday's: nothing changes now
    r = row()
    assert (r.day, r.day_page_loads) == ("2026-12-23", 1)
    with session_scope() as s:
        s.execute(update(RunnerPacing).values(day_page_loads=1))
        pacing.settle(s, "u_asha", "linkedin-com", {"page_loads": 5, "day": "2026-12-23"}, 0)
    assert loads() == 0


# ------------------------------------------------------------------ never-claimed jobs are refunded

def _queued_job(user_id="u_asha", n=2) -> str:
    budget = pacing.reserve(user_id, "linkedin-com", LOOSE, page_loads=n)
    local = {"type": "plan", "options": {"timeout_s": 90}, "base_url": BASE, "plan_level": 2, "budget": budget}
    return runners.submit_local("t_acme", user_id, "site_lookup",
                                {"site_id": "linkedin-com", "action": "read_profile", "version": 1,
                                 "data": {"profile": "x"}, "local": local})


def test_a_job_never_claimed_is_refunded_in_full(people):  # noqa: F811
    job_id = _queued_job(n=2)
    assert loads() == 2
    with session_scope() as s:
        s.execute(update(Job).where(Job.id == job_id).values(claim_deadline_at=T0))
    assert runners.sweep()["unclaimed_failed"] == 1
    with session_scope() as s:
        assert s.get(Job, job_id).error_code == "runner_offline"
    assert loads() == 0
    assert runners.sweep()["unclaimed_failed"] == 0 and loads() == 0             # refunded once
    assert row().day_count == 1                                                  # calls are never refunded


def test_a_lost_job_keeps_its_reservation(people):  # noqa: F811
    job_id = _queued_job(n=1)
    with session_scope() as s:
        s.execute(update(Job).where(Job.id == job_id).values(status="running", runner_id="r_x",
                                                             heartbeat_at=T0, started_at=T0))
    assert runners.sweep()["lost_failed"] == 1
    assert loads() == 1


# ------------------------------------------------------------------ the setting, through PATCH

def test_daily_page_loads_patch_rules(app, tenants):  # noqa: F811
    acme = tenants["acme"]

    def patch(value):
        return acme.patch(f"/v2/sites/{SITE}", json={"pacing": {"daily_page_loads": value}}, headers=H)

    r = patch(12)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["pacing"]["daily_page_loads"] == 12
    assert r.json()["data"]["pacing"]["limits"]["daily_page_loads"] == 2000
    for bad in (2001, 0, -1, True, False, 3.0, "12"):                           # looser, 0, booleans, not ints
        r = patch(bad)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
        assert "daily_page_loads" in err(r)["message"]
    with session_scope() as s:
        assert s.get(Site, SITE).pace_daily_page_loads == 12                    # refusals wrote nothing
    r = patch(None)                                                             # null: the built-in value again
    assert r.status_code == 200 and r.json()["data"]["pacing"]["daily_page_loads"] == 2000
    with session_scope() as s:
        assert s.get(Site, SITE).pace_daily_page_loads is None


def test_a_tightened_budget_refuses_the_call_over_v2_with_retry_after(world):  # noqa: F811
    acme, key, runner = world["acme"], world["acme_key"], world["runner"]
    assert acme.patch(f"/v2/sites/{SITE}", json={"pacing": {"daily_page_loads": 1}}, headers=H).status_code == 200
    runner.serve(lambda rn, job: rn.http.post(f"/v1/runner/jobs/{job['id']}/complete", json={
        "result": {"output": {"name": "Bill Gates"}, "session": "ok"}, "duration_ms": 5,
        "usage": {"page_loads": 1, "scrolls": 0, "expands": 0, "menus": 0}}))
    r = profile_read(key, runner, input={"profile": "williamhgates"})
    runner.join()
    assert r.status_code == 200, r.text
    assert r.json()["data"]["usage"] == {"page_loads": 1, "scrolls": 0, "expands": 0, "menus": 0}
    with session_scope() as s:
        s.execute(update(RunnerPacing).values(last_job_at=None))               # past the 20 s interval
    r = profile_read(key, runner, input={"profile": "williamhgates"})
    assert r.status_code == 429, r.text
    e = err(r)
    assert (e["code"], e["limit"]) == ("runner_rate_limited", "page_loads")
    assert e["message"] == "linkedin-com allows 1 page loads per person a day: 1 are used and this call needs 1"
    assert r.headers["Retry-After"] == str(e["retry_after_s"]) and e["retry_after_s"] > 0
    [listed] = acme.get("/v1/runners").json()["data"]
    assert listed["pacing"][SITE] == {"page_loads_today": 1, "page_loads_cap": 1, "cooldown": None}


# ------------------------------------------------------------------ concurrency and the day

def test_ten_concurrent_submits_with_three_page_loads_reserve_exactly_three(people):  # noqa: F811
    barrier = threading.Barrier(10)
    ok, errors = [], []

    def go():
        barrier.wait()
        try:
            pacing.reserve("u_asha", "linkedin-com", Limits(0, 1000, 3), T0, page_loads=1)
            ok.append(1)
        except SiteError as e:
            errors.append(e.extra["limit"])
        except Exception as e:      # noqa: BLE001 - anything else is a failure of the test
            errors.append(repr(e))

    threads = [threading.Thread(target=go) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert len(ok) == 3 and errors == ["page_loads"] * 7, errors
    r = row()
    assert (r.day_count, r.day_page_loads) == (3, 3)


def test_the_page_budget_starts_again_at_midnight_india_time(people):  # noqa: F811
    li = Limits(0, 1000, 3)
    before = datetime(2026, 12, 22, 18, 29, 0, tzinfo=UTC)                       # 23:59 in Asia/Kolkata
    pacing.reserve("u_asha", "linkedin-com", li, before, page_loads=3)
    e = refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, before + timedelta(seconds=30)))
    assert e.extra == {"retry_after_s": 30, "limit": "page_loads"}
    after = datetime(2026, 12, 22, 18, 30, 0, tzinfo=UTC)                        # 00:00 Dec 23 in Asia/Kolkata
    assert pacing.reserve("u_asha", "linkedin-com", li, after, page_loads=2) == {"page_loads": 2, "day": "2026-12-23"}
    r = row()
    assert (r.day, r.day_page_loads) == ("2026-12-23", 2)
    # a submit whose clock is still on Dec 22 counts toward the stored day and its budget names that day
    assert pacing.reserve("u_asha", "linkedin-com", li, before, page_loads=1) == {"page_loads": 1, "day": "2026-12-23"}
    refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, before))
    assert loads() == 3


# ------------------------------------------------------------------ state (GET /v1/runners' pacing)

def test_state_shows_today_the_cap_and_a_running_cooldown(people):  # noqa: F811
    pacing.reserve("u_asha", "linkedin-com", LOOSE, T0, page_loads=4)
    with session_scope() as s:
        s.get(Site, "linkedin-com").pace_daily_page_loads = 100
        pacing.after_failure(s, "u_asha", "linkedin-com", "site_rate_limited", T0)
    with session_scope() as s:
        got = pacing.state(s, "u_asha", T0 + timedelta(minutes=1), sites=("example-com", "gone-com"))
        assert got == {"linkedin-com": {"page_loads_today": 4, "page_loads_cap": 100,
                                        "cooldown": {"kind": "rate_limited",
                                                     "until": (T0 + timedelta(minutes=15)).isoformat()}},
                       "example-com": {"page_loads_today": 0, "page_loads_cap": 10_000, "cooldown": None}}
        later = pacing.state(s, "u_asha", T0 + timedelta(days=1))               # a new day, the pause over
        assert later["linkedin-com"] == {"page_loads_today": 0, "page_loads_cap": 100, "cooldown": None}
        assert pacing.state(s, "u_bob", T0) == {}


def test_get_runners_shows_pacing_per_site_with_a_reservation_and_a_cooldown(world):  # noqa: F811
    acme, runner = world["acme"], world["runner"]
    with session_scope() as s:
        user_id = s.get(Runner, runner.id).user_id
    assert acme.patch(f"/v2/sites/{SITE}", json={"pacing": {"daily_page_loads": 50}}, headers=H).status_code == 200
    at = datetime.now(UTC)
    pacing.reserve(user_id, SITE, LOOSE, at, page_loads=3)
    with session_scope() as s:
        pacing.after_failure(s, user_id, SITE, "site_captcha", at)
    r = acme.get("/v1/runners")
    assert r.status_code == 200, r.text
    [listed] = r.json()["data"]
    got = listed["pacing"][SITE]
    assert (got["page_loads_today"], got["page_loads_cap"]) == (3, 50)
    assert got["cooldown"]["kind"] == "captcha"
    until = datetime.fromisoformat(got["cooldown"]["until"])
    assert abs((until - (at + timedelta(minutes=15))).total_seconds()) < 1
    assert set(got) == {"page_loads_today", "page_loads_cap", "cooldown"}


def test_cooldown_and_streak_bookkeeping(people):  # noqa: F811
    with session_scope() as s:
        assert pacing.after_failure(s, "u_asha", "linkedin-com", "site_checkpoint", T0) == {
            "kind": "checkpoint", "until": T0 + timedelta(minutes=5)}
        # a later stop never shortens a pause: max(stored, now + its own length), the later kind kept
        assert pacing.after_failure(s, "u_asha", "linkedin-com", "site_captcha", T0)["until"] == \
            T0 + timedelta(minutes=15)
        assert pacing.after_failure(s, "u_asha", "linkedin-com", "runner_needs_login", T0) == {
            "kind": "captcha", "until": T0 + timedelta(minutes=15)}
        assert pacing.after_failure(s, "u_asha", "linkedin-com", "plan_failed", T0) is None
        assert pacing.after_failure(s, "u_asha", "nowhere-com", "site_captcha", T0) is None      # no such site
        pacing.clear_cooldown(s, "u_asha", "linkedin-com", ("logout", "session_missing"))      # not a login pause
    assert row().cooldown_kind == "captcha"
    with session_scope() as s:
        pacing.clear_cooldown(s, "u_asha", "linkedin-com", ("captcha",))
    r = row()
    assert (r.cooldown_kind, r.cooldown_until) == (None, None)
    with session_scope() as s:
        for _ in range(4):
            assert pacing.after_failure(s, "u_asha", "linkedin-com", "job_timeout", T0) is None
        assert row_streak(s) == 4
        pacing.after_success(s, "u_asha", "linkedin-com")
        assert row_streak(s) == 0
        for _ in range(4):
            pacing.after_failure(s, "u_asha", "linkedin-com", "site_http_error", T0)
        assert pacing.after_failure(s, "u_asha", "linkedin-com", "job_timeout", T0) == {
            "kind": "error_streak", "until": T0 + timedelta(minutes=15)}
        assert row_streak(s) == 0


def row_streak(s) -> int:
    return s.scalar(select(RunnerPacing.error_streak).where(RunnerPacing.user_id == "u_asha"))


@pytest.mark.parametrize("code,kind,seconds", [("site_rate_limited", "rate_limited", 900),
                                               ("site_captcha", "captcha", 900),
                                               ("site_checkpoint", "checkpoint", 300),
                                               ("runner_needs_login", "logout", 300)])
def test_each_safety_code_sets_its_pause_and_resets_the_streak(people, code, kind, seconds):  # noqa: F811
    with session_scope() as s:
        pacing.after_failure(s, "u_asha", "linkedin-com", "site_http_error", T0)
        assert pacing.after_failure(s, "u_asha", "linkedin-com", code, T0) == {
            "kind": kind, "until": T0 + timedelta(seconds=seconds)}
        assert row_streak(s) == 0


def test_a_missing_session_sets_no_pause_but_resets_the_streak(people):  # noqa: F811
    with session_scope() as s:
        pacing.after_failure(s, "u_asha", "linkedin-com", "site_http_error", T0)
        assert pacing.after_failure(s, "u_asha", "linkedin-com", "runner_session_missing", T0) is None
        assert row_streak(s) == 0
    assert row().cooldown_until is None
