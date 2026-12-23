"""The daily write cap (spec/local-runner.md P5.8; slice S): 10 LinkedIn writes a day per person, the 11th refused
429 `limit: "writes"` with Retry-After and its reserved page loads refunded; dry runs not counted; the count starts
again at midnight Asia/Kolkata; ten threads racing for the last slot of a cap of 3 → exactly three jobs (the suite's
Postgres pass runs it on Postgres). Offline."""
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update
from test_local_calls import err, job_count
from test_local_writes import (EX, LI, dry_call, fast, loads_today, post_input, unpace, write_call,  # noqa: F401
                               wworld)  # noqa: F401
from test_v2 import app, settings, tenants  # noqa: F401 - fixtures

from scraper0.db.models import Job, User
from scraper0.db.session import session_scope
from scraper0.services import pacing
from scraper0.services.sites import SiteError

IST = timezone(timedelta(hours=5, minutes=30))


def user_id(email: str) -> str:
    with session_scope() as s:
        return s.scalar(select(User.id).where(User.email == email))


def test_ten_writes_then_the_eleventh_is_429_writes(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    assert pacing.write_cap(LI) == 10 and pacing.write_cap(EX) == pacing.WRITE_DAILY_DEFAULT == 100
    for i in range(10):
        unpace()
        r = write_call(key, key=f"cap-{i}", input=post_input(f"post {i}"), run_as=runner.email, timeout_s=0)
        assert r.status_code == 202, (i, r.text)
    # a dry run is not a write: it is still allowed and never counted
    unpace()
    assert dry_call(key, site=LI, input=post_input("dry"), run_as=runner.email, timeout_s=0).status_code == 202
    before_jobs, before_loads = job_count(), loads_today()
    unpace()
    r = write_call(key, key="cap-10", input=post_input("post 10"), run_as=runner.email, timeout_s=0)
    assert r.status_code == 429, r.text
    e = err(r)
    assert (e["code"], e["limit"]) == ("runner_rate_limited", "writes")
    assert e["message"] == ("linkedin-com allows 10 writes per person a day: try again after midnight India time")
    assert 1 <= e["retry_after_s"] <= 86400 and r.headers["Retry-After"] == str(e["retry_after_s"])
    assert job_count() == before_jobs and loads_today() == before_loads        # the page loads went back
    # a replay of a stored key is still answered (no cap: nothing is queued)
    r = write_call(key, key="cap-3", input=post_input("post 3"), run_as=runner.email, timeout_s=0)
    assert r.status_code == 202 and r.json()["data"]["replayed"] is True
    # the example site's cap is its own
    r = write_call(key, site=EX, key="ex-1", input=post_input("x"), run_as=runner.email, timeout_s=0)
    assert r.status_code == 202


def test_the_count_starts_again_at_midnight_india_time(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    uid = user_id(runner.email)
    for i in range(10):
        unpace()
        assert write_call(key, key=f"d-{i}", input=post_input(f"p {i}"), run_as=runner.email,
                          timeout_s=0).status_code == 202
    today = datetime.now(IST).date()
    midnight = datetime.combine(today, datetime.min.time(), tzinfo=IST)
    with session_scope() as s:
        assert pacing.writes_today(s, uid, LI) == 10
        with pytest.raises(SiteError) as e:
            pacing.check_write_cap(s, uid, LI)
        assert e.value.extra["limit"] == "writes"
        # the same jobs, seen from tomorrow (India time): nothing counted
        assert pacing.writes_today(s, uid, LI, at=midnight + timedelta(days=1, seconds=1)) == 0
    # the jobs were made a second before midnight India time: today's count is empty
    with session_scope() as s:
        s.execute(update(Job).values(created_at=(midnight - timedelta(seconds=1)).astimezone(timezone.utc)))
    with session_scope() as s:
        assert pacing.writes_today(s, uid, LI) == 0
        assert pacing.writes_today(s, uid, LI, at=midnight - timedelta(seconds=2)) == 10
        # one second before midnight the wait is one second
        with pytest.raises(SiteError) as e:
            pacing.check_write_cap(s, uid, LI, at=midnight - timedelta(seconds=1))
        assert e.value.extra["retry_after_s"] == 1
    unpace()
    r = write_call(key, key="d-10", input=post_input("p 10"), run_as=runner.email, timeout_s=0)
    assert r.status_code == 202, r.text


def test_ten_threads_racing_for_the_last_slots_get_exactly_three(wworld, monkeypatch):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    monkeypatch.setitem(pacing.WRITE_DAILY_CAP, EX, 3)
    out: list = []
    lock = threading.Lock()
    start = threading.Barrier(10)

    def call(i):
        start.wait(10)
        r = write_call(key, site=EX, key=f"race-{i}", input=post_input(f"race {i}"), run_as=runner.email,
                       timeout_s=0)
        with lock:
            out.append(r)

    threads = [threading.Thread(target=call, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    codes = sorted(r.status_code for r in out)
    assert codes == [202] * 3 + [429] * 7, [r.text for r in out]
    assert all(err(r)["limit"] == "writes" for r in out if r.status_code == 429)
    with session_scope() as s:
        assert len(s.scalars(select(Job).where(Job.kind == "site_write")).all()) == 3
    assert loads_today(EX) == 3 * 2                                          # every refusal refunded its loads
