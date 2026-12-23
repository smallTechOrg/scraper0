"""Pacing of local jobs per (person, site) (spec/local-runner.md P2.5, A46), slice A: services/pacing.py.
Offline; on the suite's database (SQLite, or Postgres in the suite's Postgres pass)."""
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from scraper0.db.models import Membership, RunnerPacing, Site, Tenant, User
from scraper0.db.session import session_scope
from scraper0.services import pacing
from scraper0.services.pacing import Limits
from scraper0.services.sites import SiteError

UTC = timezone.utc
T0 = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)          # 11:30 in Asia/Kolkata


@pytest.fixture
def people():
    """Two people (asha is a member of two tenants), and two sites."""
    with session_scope() as s:
        for slug in ("acme", "zed"):
            s.add(Tenant(id=f"t_{slug}", slug=slug, name=slug))
        s.add(User(id="u_asha", email="asha@example.org", name="Asha"))
        s.add(User(id="u_bob", email="bob@example.org", name="Bob"))
        s.add(Site(site_id="linkedin-com", base_url="https://www.linkedin.com", name="linkedin.com", run_on="local"))
        s.add(Site(site_id="example-com", base_url="https://example.com", name="example.com"))
        s.flush()
        s.add_all([Membership(user_id="u_asha", tenant_id="t_acme"), Membership(user_id="u_asha", tenant_id="t_zed"),
                   Membership(user_id="u_bob", tenant_id="t_acme")])


def refused(fn) -> SiteError:
    with pytest.raises(SiteError) as e:
        fn()
    assert (e.value.status, e.value.code) == (429, "runner_rate_limited")
    return e.value


def row(user_id="u_asha", site_id="linkedin-com") -> RunnerPacing | None:
    with session_scope() as s:
        return s.scalar(select(RunnerPacing).where(RunnerPacing.user_id == user_id, RunnerPacing.site_id == site_id))


# ------------------------------------------------------------------ limits and settings

def test_builtin_and_effective_limits(people):
    # Phase 3 (P3.6, A58): 20 s, 2000 calls and 2000 page loads a day on LinkedIn; elsewhere 0 s, 1000, 10,000
    assert pacing.builtin("linkedin-com") == Limits(20, 2000, 2000)
    assert pacing.builtin("example-com") == pacing.DEFAULT == Limits(0, 1000, 10_000)
    assert Limits(20, 80).daily_page_loads == 10_000                   # the third field defaults
    assert pacing.MAX_INTERVAL_S == 3600
    with session_scope() as s:
        li, ex = s.get(Site, "linkedin-com"), s.get(Site, "example-com")
        assert pacing.effective(li) == Limits(20, 2000, 2000)          # NULL columns: the built-in values
        li.pace_min_interval_s, li.pace_daily_cap, li.pace_daily_page_loads = 60, 10, 12
        assert pacing.effective(li) == Limits(60, 10, 12)              # stricter values hold
        li.pace_min_interval_s, li.pace_daily_cap, li.pace_daily_page_loads = 5, 5000, 9000   # never looser
        assert pacing.effective(li) == Limits(20, 2000, 2000)
        li.pace_daily_page_loads = 0                                   # below range: at least 1
        assert pacing.effective(li).daily_page_loads == 1
        ex.pace_min_interval_s = 3
        assert pacing.effective(ex) == Limits(3, 1000, 10_000)


def test_check_setting_accepts_only_stricter_values():
    assert pacing.check_setting("linkedin-com", {"min_interval_s": 30, "daily_cap": 40}) == {
        "pace_min_interval_s": 30, "pace_daily_cap": 40}
    assert pacing.check_setting("linkedin-com", {"min_interval_s": 20}) == {"pace_min_interval_s": 20}
    assert pacing.check_setting("linkedin-com", {"daily_cap": 1}) == {"pace_daily_cap": 1}
    assert pacing.check_setting("linkedin-com", {"min_interval_s": 3600, "daily_cap": 2000}) == {
        "pace_min_interval_s": 3600, "pace_daily_cap": 2000}
    assert pacing.check_setting("linkedin-com", {"daily_cap": 80}) == {"pace_daily_cap": 80}   # Phase 2's value
    assert pacing.check_setting("linkedin-com", {"daily_page_loads": 2000}) == {"pace_daily_page_loads": 2000}
    assert pacing.check_setting("linkedin-com", {"daily_page_loads": 1}) == {"pace_daily_page_loads": 1}
    assert pacing.check_setting("linkedin-com", {"daily_page_loads": None}) == {"pace_daily_page_loads": None}
    assert pacing.check_setting("example-com", {"daily_page_loads": 10_000}) == {"pace_daily_page_loads": 10_000}
    # null returns a field to the built-in value
    assert pacing.check_setting("linkedin-com", {"min_interval_s": None, "daily_cap": None}) == {
        "pace_min_interval_s": None, "pace_daily_cap": None}
    assert pacing.check_setting("example-com", {"min_interval_s": 0, "daily_cap": 1000}) == {
        "pace_min_interval_s": 0, "pace_daily_cap": 1000}
    assert pacing.check_setting("example-com", {}) == {}

    bad = [("linkedin-com", {"min_interval_s": 19}, "20"),          # looser than the built-in interval
           ("linkedin-com", {"daily_cap": 2001}, "2000"),           # looser than the built-in cap
           ("linkedin-com", {"min_interval_s": 3601}, "3600"),      # out of range
           ("linkedin-com", {"daily_cap": 0}, "1 to 2000"),
           ("linkedin-com", {"daily_page_loads": 2001}, "1 to 2000"),   # looser than the built-in page loads
           ("linkedin-com", {"daily_page_loads": 0}, "page loads a day"),
           ("example-com", {"daily_page_loads": 10_001}, "10000"),
           ("example-com", {"daily_page_loads": True}, "integer"),
           ("example-com", {"daily_page_loads": 3.0}, "integer"),
           ("example-com", {"min_interval_s": -1}, "0 to 3600"),
           ("example-com", {"daily_cap": 1001}, "1000"),
           ("example-com", {"min_interval_s": True}, "integer"),    # booleans are not integers here
           ("example-com", {"daily_cap": False}, "integer"),
           ("example-com", {"min_interval_s": 5.0}, "integer"),
           ("example-com", {"daily_cap": "10"}, "integer"),
           ("example-com", {"max": 3}, "unknown keys: max"),
           ("example-com", {"page_loads": 3}, "daily_page_loads"),     # the allowed keys are named
           ("example-com", [], "object"),
           ("example-com", None, "object")]
    for site_id, value, words in bad:
        with pytest.raises(SiteError) as e:
            pacing.check_setting(site_id, value)
        assert (e.value.status, e.value.code) == (422, "invalid_input"), value
        assert words in e.value.message, (value, e.value.message)


# ------------------------------------------------------------------ reserve

def test_interval_refuses_with_retry_after_and_counts_nothing(people):
    li = Limits(20, 80)
    pacing.reserve("u_asha", "linkedin-com", li, T0)
    e = refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, T0 + timedelta(seconds=6)))
    assert e.extra == {"retry_after_s": 14, "limit": "interval"}
    assert e.message == "linkedin-com allows one read every 20 s per person: try again in 14 s"
    # a fraction of a second is rounded up, and the wait is never below 1 s
    e = refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, T0 + timedelta(seconds=19, milliseconds=900)))
    assert e.extra["retry_after_s"] == 1
    r = row()
    assert (r.day_count, r.day) == (1, "2026-12-22")                   # refusals are not counted
    pacing.reserve("u_asha", "linkedin-com", li, T0 + timedelta(seconds=20))   # exactly the interval: allowed
    assert row().day_count == 2
    # another person and another site have their own counters
    pacing.reserve("u_bob", "linkedin-com", li, T0 + timedelta(seconds=21))
    pacing.reserve("u_asha", "example-com", pacing.DEFAULT, T0 + timedelta(seconds=21))
    assert row("u_bob").day_count == 1 and row("u_asha", "example-com").day_count == 1


def test_daily_cap_and_the_asia_kolkata_day(people):
    cap = Limits(0, 3)
    at = datetime(2026, 12, 22, 18, 0, 0, tzinfo=UTC)                # 23:30 in Asia/Kolkata
    for i in range(3):
        pacing.reserve("u_asha", "example-com", cap, at + timedelta(seconds=i))
    e = refused(lambda: pacing.reserve("u_asha", "example-com", cap, at + timedelta(seconds=10)))
    assert e.extra == {"retry_after_s": 1790, "limit": "daily"}      # to 00:00 Asia/Kolkata (18:30 UTC)
    assert "example-com allows 3 reads per person a day: try again in 1790 s" in e.message
    # 18:29:59 UTC is still the same day in Kolkata; 18:30:00 UTC is the next one, though UTC has no new day
    refused(lambda: pacing.reserve("u_asha", "example-com", cap, datetime(2026, 12, 22, 18, 29, 59, tzinfo=UTC)))
    pacing.reserve("u_asha", "example-com", cap, datetime(2026, 12, 22, 18, 30, 0, tzinfo=UTC))
    r = row("u_asha", "example-com")
    assert (r.day, r.day_count) == ("2026-12-23", 1)
    assert pacing.day_of(datetime(2026, 12, 22, 18, 29, 59, tzinfo=UTC)) == "2026-12-22"
    assert pacing.day_of(datetime(2026, 12, 22, 18, 30, tzinfo=UTC)) == "2026-12-23"
    assert pacing.seconds_to_midnight(datetime(2026, 12, 22, 18, 29, 59, 500000, tzinfo=UTC)) == 1


def test_daily_wins_when_both_limits_hold(people):
    li = Limits(20, 1)
    pacing.reserve("u_asha", "linkedin-com", li, T0)
    e = refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, T0 + timedelta(seconds=1)))
    assert e.extra["limit"] == "daily"
    assert e.extra["retry_after_s"] == 12 * 3600 + 30 * 60 - 1          # 11:30:01 → midnight in Kolkata
    assert "allows one read per person a day" in e.message


def test_one_person_is_counted_across_tenants(people):
    """Pacing is per users.id, so the same person submitting in acme and in zed shares one counter."""
    li = Limits(20, 80)
    pacing.reserve("u_asha", "linkedin-com", li, T0)                    # a job queued in acme
    e = refused(lambda: pacing.reserve("u_asha", "linkedin-com", li, T0 + timedelta(seconds=5)))   # then in zed
    assert e.extra["limit"] == "interval"
    with session_scope() as s:
        assert len(s.scalars(select(RunnerPacing).where(RunnerPacing.user_id == "u_asha")).all()) == 1


def test_naive_and_default_times(people):
    pacing.reserve("u_asha", "linkedin-com", Limits(20, 80))           # now()
    refused(lambda: pacing.reserve("u_asha", "linkedin-com", Limits(20, 80)))
    naive = datetime(2026, 12, 22, 6, 0, 0)                            # read as UTC
    pacing.reserve("u_bob", "linkedin-com", Limits(20, 80), naive)
    refused(lambda: pacing.reserve("u_bob", "linkedin-com", Limits(20, 80), T0 + timedelta(seconds=1)))


# ------------------------------------------------------------------ concurrency

def _race(n: int, limits: Limits, at=None) -> tuple[int, list]:
    barrier = threading.Barrier(n)
    ok, errors = [], []

    def go():
        barrier.wait()
        try:
            pacing.reserve("u_asha", "linkedin-com", limits, at)
            ok.append(1)
        except SiteError as e:
            errors.append(e.extra["limit"])
        except Exception as e:      # noqa: BLE001 - anything else is a failure of the test
            errors.append(repr(e))

    threads = [threading.Thread(target=go) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return len(ok), errors


def test_two_concurrent_submits_with_an_interval_reserve_exactly_one(people):
    ok, errors = _race(2, Limits(20, 80))
    assert ok == 1 and errors == ["interval"], errors
    assert row().day_count == 1


def test_ten_concurrent_submits_with_a_cap_of_three_reserve_exactly_three(people):
    ok, errors = _race(10, Limits(0, 3), T0)
    assert ok == 3 and errors == ["daily"] * 7, errors
    assert row().day_count == 3


def test_ten_concurrent_submits_with_no_interval_and_real_clocks_all_reserve(people):
    # each thread reads its own clock: a reading older than a concurrent winner's last_job_at is not refused at 0 s
    for _ in range(3):
        ok, errors = _race(10, Limits(0, 1000))
        assert ok == 10 and errors == [], errors
    assert row().day_count == 30


def test_an_older_clock_reading_at_no_interval_is_allowed_and_last_job_at_never_moves_back(people):
    later = T0 + timedelta(milliseconds=5)
    pacing.reserve("u_asha", "example-com", Limits(0, 1000), later)
    pacing.reserve("u_asha", "example-com", Limits(0, 1000), T0)
    r = row(site_id="example-com")
    assert r.day_count == 2
    assert pacing._utc(r.last_job_at) == later


def test_an_earlier_day_never_moves_the_day_back_nor_resets_its_count(people):
    """A submit whose clock reading falls on the day before the stored one (a race at midnight India time) counts
    toward the stored day: it never wipes that day's count."""
    loose = Limits(0, 100000)
    pacing.reserve("u_asha", "example-com", loose, datetime(2030, 1, 1, 0, 0, tzinfo=UTC))     # 05:30 IST Jan 1
    pacing.reserve("u_asha", "example-com", loose, datetime(2029, 12, 31, 0, 0, tzinfo=UTC))   # 05:30 IST Dec 31
    r = row(site_id="example-com")
    assert (r.day, r.day_count) == ("2030-01-01", 2)
    # a later day still starts a fresh count
    pacing.reserve("u_asha", "example-com", loose, datetime(2030, 1, 1, 18, 30, tzinfo=UTC))   # 00:00 IST Jan 2
    r = row(site_id="example-com")
    assert (r.day, r.day_count) == ("2030-01-02", 1)


def test_the_daily_cap_holds_across_the_midnight_race(people):
    cap = Limits(0, 2)
    after = datetime(2026, 12, 22, 18, 30, 0, tzinfo=UTC)          # 00:00 Dec 23 in Asia/Kolkata
    before = after - timedelta(milliseconds=1)                     # 23:59:59.999 Dec 22
    pacing.reserve("u_asha", "example-com", cap, after)
    pacing.reserve("u_asha", "example-com", cap, before)           # counted toward Dec 23: 2 of 2
    r = row(site_id="example-com")
    assert (r.day, r.day_count) == ("2026-12-23", 2)
    # the cap is full: an earlier-day reading cannot slip past it by "starting" its own day
    e = refused(lambda: pacing.reserve("u_asha", "example-com", cap, before))
    assert e.extra["limit"] == "daily"
    assert e.extra["retry_after_s"] == 86401                       # to the midnight that ends Dec 23 (rounded up)
    e = refused(lambda: pacing.reserve("u_asha", "example-com", cap, after + timedelta(seconds=1)))
    assert e.extra == {"retry_after_s": 86399, "limit": "daily"}
    r = row(site_id="example-com")
    assert (r.day, r.day_count) == ("2026-12-23", 2)               # refusals count nothing
    pacing.reserve("u_asha", "example-com", cap, after + timedelta(days=1))
    assert (row(site_id="example-com").day, row(site_id="example-com").day_count) == ("2026-12-24", 1)
