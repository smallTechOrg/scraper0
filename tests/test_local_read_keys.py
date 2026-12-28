"""An Idempotency-Key on a local read (spec/local-runner.md P3.15): a caller that lost the answer to a submit sends it
again and gets the job it already queued, never a second read of the same page. Offline: no network, no browser."""
import threading
import time

import pytest
from sqlalchemy import select
from test_local_calls import (RENDER, SITE, URL, FakeRunner, err, fast, job_count, local_read, ok, setup_action,  # noqa: F401
                              world)
from test_v2 import H, app, settings, tenants  # noqa: F401 - fixtures

from scraper0.db.models import Job, RunnerPacing
from scraper0.db.session import session_scope
from scraper0.services import pacing


def send(c, key=None, url=URL, run_as="a@acme.org", timeout_s=0, headers=None, **more):
    return local_read(c, headers={**(headers or {}), **({"Idempotency-Key": key} if key is not None else {})},
                      input={"url": url}, run_as=run_as, timeout_s=timeout_s, **more)


def loads() -> int:
    with session_scope() as s:
        return s.scalar(select(RunnerPacing.day_page_loads)) or 0


def interval(c, seconds):
    r = c.patch(f"/v2/sites/{SITE}", json={"pacing": {"min_interval_s": seconds}}, headers=H)
    assert r.status_code == 200, r.text


def test_sending_a_read_again_answers_the_first_ones_job(world):  # noqa: F811
    key, runner = world["acme_key"], world["runner"]
    first = send(key, "run-7/pass-1")
    assert first.status_code == 202 and first.json()["data"]["replayed"] is False, first.text
    job_id = first.json()["data"]["job_id"]
    again = send(key, "run-7/pass-1")
    assert again.status_code == 202 and again.json()["data"] == {"job_id": job_id, "replayed": True}
    assert job_count() == 1 and loads() == 1                                    # nothing queued or counted twice

    runner.serve(ok)
    runner.join()
    done = send(key, "run-7/pass-1")
    d = done.json()["data"]
    assert done.status_code == 200 and d["replayed"] is True and d["job_id"] == job_id, done.text
    assert d["output"]["html"] == RENDER["html"] and (d["version"], d["run_as"]) == (1, "a@acme.org")
    assert send(key, " run-7/pass-1 ", run_as="A@ACME.org ").json()["data"]["job_id"] == job_id    # same key, same person
    other = send(key, "run-7/pass-2")
    assert other.status_code == 202 and other.json()["data"]["job_id"] != job_id and job_count() == 2


def test_an_answer_does_not_need_the_runner_or_a_free_slot(world, monkeypatch):  # noqa: F811
    """The first submit used up the interval, and the machine went away since: the job is still found."""
    from scraper0.services import runners
    key = world["acme_key"]
    interval(world["acme"], 60)
    job_id = send(key, "k").json()["data"]["job_id"]
    r = send(key, "another")
    assert r.status_code == 429 and err(r)["limit"] == "interval"
    monkeypatch.setattr(runners, "resolve_account", lambda *a, **k: pytest.fail("a repeat asked for the runner"))
    r = send(key, "k")
    assert r.status_code == 202 and r.json()["data"] == {"job_id": job_id, "replayed": True}


def test_a_failed_read_answers_its_failure_and_a_new_key_reads_again(world):  # noqa: F811
    key, runner = world["acme_key"], world["runner"]
    runner.serve(lambda r, job: r.fail(job["id"], "render_failed", "the page did not load"))
    first = send(key, "k", timeout_s=20)
    runner.join()
    again = send(key, "k")
    assert first.status_code == again.status_code == 422
    assert err(again) == err(first) and err(again)["reason"] == "render_failed" and job_count() == 1
    assert send(key, "k2").status_code == 202 and job_count() == 2


def test_a_refused_read_leaves_its_key_free(app, tenants):  # noqa: F811
    setup_action(tenants["acme"])
    runner = FakeRunner(app, tenants["acme"])                                   # paired, never seen online
    r = send(tenants["acme_key"], "k")
    assert r.status_code == 503 and err(r)["code"] == "runner_offline" and job_count() == 0
    runner.online()
    r = send(tenants["acme_key"], "k")
    assert r.status_code == 202 and r.json()["data"]["replayed"] is False and job_count() == 1


def test_a_key_names_one_call(world):  # noqa: F811
    key, acme = world["acme_key"], world["acme"]
    job_id = send(key, "k").json()["data"]["job_id"]
    for r in (send(key, "k", url="https://example.com/other"), send(key, "k", run_as="b@acme.org")):
        assert r.status_code == 422 and err(r)["code"] == "invalid_input" and err(r)["job_id"] == job_id, r.text
        assert "Idempotency-Key" in err(r)["message"]
    for bad in ("", "   ", "x" * 201):
        r = send(key, bad)
        assert r.status_code == 422 and "Idempotency-Key" in err(r)["message"], bad
    assert job_count() == 1
    setup_action(acme, name="render_two")                                       # the same key on another action: its own
    r = local_read(key, action="render_two", headers={"Idempotency-Key": "k"}, input={"url": URL}, run_as="a@acme.org",
                   timeout_s=0)
    assert r.status_code == 202 and r.json()["data"]["replayed"] is False and job_count() == 2


def test_another_workspace_never_sees_the_job_behind_a_key(world):  # noqa: F811
    job_id = send(world["acme_key"], "k").json()["data"]["job_id"]
    others = [c for name, c in world.items() if name.endswith("_key") and name != "acme_key"]
    assert others
    for c in others:
        r = send(c, "k")
        assert r.status_code != 202 and job_id not in r.text


def test_without_a_key_every_read_is_its_own(world):  # noqa: F811
    key = world["acme_key"]
    a, b = send(key), send(key)
    assert a.status_code == b.status_code == 202 and set(a.json()["data"]) == {"job_id"}
    assert a.json()["data"]["job_id"] != b.json()["data"]["job_id"] and job_count() == 2
    with session_scope() as s:
        assert s.scalars(select(Job.idem_hash)).all() == [None, None]


def test_two_at_once_with_one_key_make_one_job(world):  # noqa: F811
    key, out, start = world["acme_key"], [], threading.Barrier(2)

    def call():
        start.wait(5)
        out.append(send(key, "same"))

    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert [r.status_code for r in out] == [202, 202], [r.text for r in out]
    assert sorted(r.json()["data"]["replayed"] for r in out) == [False, True]
    assert len({r.json()["data"]["job_id"] for r in out}) == 1 and job_count() == 1 and loads() == 1


def test_the_second_of_two_at_once_is_not_refused_by_the_interval(world, monkeypatch):  # noqa: F811
    """As on LinkedIn: the first call has taken the slot but not queued its job yet when the second one arrives."""
    key = world["acme_key"]
    interval(world["acme"], 60)
    real, entered, gate = pacing.reserve, threading.Event(), threading.Event()

    def slow(*a, **k):
        out = real(*a, **k)
        entered.set()
        assert gate.wait(10)
        return out

    monkeypatch.setattr(pacing, "reserve", slow)
    got: dict = {}
    first = threading.Thread(target=lambda: got.setdefault("first", send(key, "same")))
    first.start()
    assert entered.wait(10)
    second = threading.Thread(target=lambda: got.setdefault("second", send(key, "same")))
    second.start()
    time.sleep(0.15)
    gate.set()
    first.join(30)
    second.join(30)
    a, b = got["first"], got["second"]
    assert (a.status_code, b.status_code) == (202, 202), (a.text, b.text)
    assert a.json()["data"]["replayed"] is False
    assert b.json()["data"] == {"job_id": a.json()["data"]["job_id"], "replayed": True} and job_count() == 1
