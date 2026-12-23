"""The commit handshake and the outcomes of a local write (spec/local-runner.md P5.6; slice S): every row of the
outcome table, the cancel flag refusing the handshake, `committed` after a stored `submit_started`, `runner_lost`
before and after the handshake, a safety stop after the click (409 with `safety`, the cool-down set),
`verify_failed`, and `submit_started` sent by a dry run or a read. The runner is played over HTTP. Offline."""
from datetime import timedelta

from sqlalchemy import update
from test_local_calls import err
from test_local_writes import (LI, EX, Level2Runner, dry_call, fast, job_of, post_input, record,  # noqa: F401
                               schedule_output, unpace, write_call, wworld)  # noqa: F401
from test_v2 import app, settings, tenants  # noqa: F401 - fixtures

from scraper0.db.models import Job, RunnerPacing, now
from scraper0.db.session import session_scope


def call(world, key, then, site=LI, **body):
    """A write with this Idempotency-Key, answered by the runner doing `then(runner, job)`."""
    runner = world["runner"]
    runner.serve(then)
    r = write_call(world["acme_key"], site=site, key=key, input=body.pop("input", None) or post_input(),
                   run_as=runner.email, timeout_s=20, **body)
    runner.join()
    return r


# ------------------------------------------------------------------ before the handshake: failed, may run again

def test_a_failure_before_the_handshake_is_422_and_the_same_key_runs_again(wworld):  # noqa: F811
    inp = post_input()

    def not_admin(rn, job):
        assert rn.failed(job["id"], "not_page_admin", "this LinkedIn account does not administer that page",
                         committed=False, step="admin_check").status_code == 200

    r = call(wworld, "k1", not_admin, site=EX, input=inp)
    assert r.status_code == 422, r.text
    e = err(r)
    assert (e["code"], e["reason"]) == ("action_failed", "not_page_admin") and e["job_id"]
    assert "capture" in e and e["capture"] is None
    assert record("k1").status == "failed"
    assert job_of(e["job_id"]).result["write"]["committed"] is False

    def page_refused(rn, job):        # the scheduler's own refusal, no committed word at all
        assert rn.failed(job["id"], "plan_failed", "LinkedIn's scheduler refused that time",
                         step="schedule_ok").status_code == 200

    r = call(wworld, "k1", page_refused, site=EX, input=inp)
    assert r.status_code == 422 and err(r)["reason"] == "plan_failed" and err(r)["job_id"] != e["job_id"]
    assert record("k1").status == "failed"


def test_the_handshake_sets_submit_started_and_a_success_is_200(wworld):  # noqa: F811
    seen = {}

    def run(rn, job):
        seen["answer"] = rn.commit(job["id"])
        seen["rec"] = record("k2").submit_started
        assert rn.done(job["id"], schedule_output(job["input"])).status_code == 200

    r = call(wworld, "k2", run, site=EX)
    assert seen == {"answer": {"cancel": False, "commit": True}, "rec": True}
    assert r.status_code == 200 and r.json()["data"]["write"]["committed"] is True
    rec = record("k2")
    assert (rec.status, rec.submit_started) == ("succeeded", True)


def test_a_progress_without_submit_started_has_no_commit(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    write_call(key, site=EX, key="k3", input=post_input(), run_as=runner.email, timeout_s=0)
    job = runner.claim()
    r = runner.http.post(f"/v1/runner/jobs/{job['id']}/progress", json={"message": "typing"})
    assert r.json()["data"] == {"cancel": False}
    r = runner.http.post(f"/v1/runner/jobs/{job['id']}/progress", json={"data": {"submit_started": False}})
    assert r.json()["data"] == {"cancel": False, "commit": False}
    assert record("k3").submit_started is False


def test_the_cancel_flag_refuses_the_handshake(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    job_id = write_call(key, site=EX, key="k4", input=post_input(), run_as=runner.email,
                        timeout_s=0).json()["data"]["job_id"]
    job = runner.claim()
    assert key.post(f"/v1/jobs/{job_id}/cancel").status_code == 200
    assert runner.commit(job["id"]) == {"cancel": True, "commit": False}
    assert record("k4").submit_started is False
    r = runner.failed(job["id"], "cancelled", "cancelled", committed=False)
    assert r.json()["data"]["status"] == "cancelled"
    assert record("k4").status == "failed"
    r = write_call(key, site=EX, key="k4", input=post_input(), run_as=runner.email, timeout_s=0)
    assert r.status_code == 202 and r.json()["data"]["replayed"] is False         # nothing was done: runs again


def test_a_cancel_landing_during_the_handshake_wins_and_nothing_is_committed(wworld, monkeypatch):  # noqa: F811
    """The cancel flag is set after the handshake read the job and before its UPDATE: the conditional UPDATE loses,
    the answer is commit false, and neither the record nor the job's progress changed."""
    from scraper0.services import runners
    key, runner = wworld["acme_key"], wworld["runner"]
    job_id = write_call(key, site=EX, key="k-race", input=post_input(), run_as=runner.email,
                        timeout_s=0).json()["data"]["job_id"]
    job = runner.claim()
    real = runners._write_record

    def cancel_in_between(s, j):
        rec = real(s, j)
        s.execute(update(Job).where(Job.id == j.id).values(cancel_requested=True)
                  .execution_options(synchronize_session=False))      # j still says False: the race
        return rec

    monkeypatch.setattr(runners, "_write_record", cancel_in_between)
    assert runner.commit(job["id"]) == {"cancel": True, "commit": False}
    monkeypatch.setattr(runners, "_write_record", real)
    assert record("k-race").submit_started is False
    assert job_of(job_id).cancel_requested is True and job_of(job_id).status == "running"
    assert (job_of(job_id).progress or {}).get("message") != "submitting"
    r = runner.failed(job["id"], "cancelled", "cancelled", committed=False)
    assert r.json()["data"]["status"] == "cancelled" and record("k-race").status == "failed"


def test_no_commit_true_after_the_tries_is_commit_unconfirmed_and_failed(wworld):  # noqa: F811
    def run(rn, job):
        rn.failed(job["id"], "commit_unconfirmed", "the server did not confirm the commit step; nothing was clicked",
                  committed=False, step="commit")

    r = call(wworld, "k5", run, site=EX)
    assert r.status_code == 422 and err(r)["reason"] == "commit_unconfirmed"
    assert record("k5").status == "failed"


# ------------------------------------------------------------------ after the handshake: outcome_unknown, sticky

def test_a_failure_after_the_click_is_409_outcome_unknown_and_sticky(wworld):  # noqa: F811
    def run(rn, job):
        assert rn.commit(job["id"])["commit"] is True
        rn.failed(job["id"], "verify_failed", "the post was submitted but is not in the scheduled list",
                  committed=True, step="verify")

    r = call(wworld, "k6", run, site=EX)
    assert r.status_code == 409, r.text
    e = err(r)
    assert (e["code"], e["reason"]) == ("outcome_unknown", "verify_failed") and e["job_id"]
    assert set(e) >= {"message", "job_id", "reason", "safety", "partial", "usage", "capture"}
    assert e["safety"] is None and "force: true" in e["message"]
    rec = record("k6")
    assert (rec.status, rec.submit_started) == ("outcome_unknown", True)
    r = write_call(wworld["acme_key"], site=EX, key="k6", input=post_input(), run_as=wworld["runner"].email,
                   timeout_s=0)
    assert r.status_code == 409 and err(r)["code"] == "outcome_unknown" and err(r)["job_id"] == e["job_id"]


def test_committed_false_after_a_stored_handshake_is_failed(wworld):  # noqa: F811
    def run(rn, job):
        rn.commit(job["id"])
        rn.failed(job["id"], "plan_failed", "the Schedule button was not found", committed=False, step="commit")

    r = call(wworld, "k7", run, site=EX)
    assert r.status_code == 422 and record("k7").status == "failed"


def test_committed_missing_after_the_handshake_is_outcome_unknown(wworld):  # noqa: F811
    def run(rn, job):
        rn.commit(job["id"])
        rn.failed(job["id"], "job_timeout", "the run took too long")

    r = call(wworld, "k8", run, site=EX)
    assert r.status_code == 409 and err(r)["reason"] == "job_timeout"
    assert record("k8").status == "outcome_unknown"
    assert job_of(err(r)["job_id"]).result["write"]["status"] == "outcome_unknown"


def test_a_safety_stop_after_the_click_is_409_with_safety_and_the_cooldown(wworld):  # noqa: F811
    def run(rn, job):
        rn.commit(job["id"])
        rn.failed(job["id"], "site_rate_limited", "a rate limit (HTTP 429)", committed=True,
                  evidence={"url": "https://www.linkedin.com/voyager/api/scheduled-posts"})

    r = call(wworld, "k9", run)
    assert r.status_code == 409, r.text
    e = err(r)
    assert e["reason"] == "site_rate_limited" and e["safety"]["kind"] == "rate_limited"
    assert e["safety"]["cooldown_until"] and 800 <= e["safety"]["retry_after_s"] <= 900
    with session_scope() as s:
        row = s.query(RunnerPacing).filter_by(site_id=LI).one()
        assert row.cooldown_kind == "rate_limited" and row.cooldown_until is not None
    assert record("k9").status == "outcome_unknown"


def test_a_safety_stop_before_the_handshake_is_503(wworld):  # noqa: F811
    def run(rn, job):
        rn.failed(job["id"], "site_captcha", "a captcha", committed=False,
                  evidence={"url": "https://www.linkedin.com/checkpoint/captcha"})

    r = call(wworld, "k10", run)
    assert r.status_code == 503 and err(r)["code"] == "site_captcha" and err(r)["safety"]["kind"] == "captcha"
    assert "capture" in err(r) and r.headers["Retry-After"]
    assert record("k10").status == "failed"


def test_runner_lost_before_and_after_the_handshake(wworld, settings):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]

    def lose(job_id):
        with session_scope() as s:
            s.execute(update(Job).where(Job.id == job_id).values(
                heartbeat_at=now() - timedelta(seconds=settings.runner_lost_s + 5)))

    a = write_call(key, site=EX, key="lost-a", input=post_input("a"), run_as=runner.email, timeout_s=0)
    job = runner.claim()
    lose(job["id"])
    r = write_call(key, site=EX, key="lost-a", input=post_input("a"), run_as=runner.email, timeout_s=0)
    # before the handshake: failed, so the key ran again (a new job)
    assert r.status_code == 202 and r.json()["data"]["job_id"] != a.json()["data"]["job_id"]
    assert job_of(a.json()["data"]["job_id"]).error_code == "runner_lost"

    job = runner.claim()
    assert runner.commit(job["id"])["commit"] is True
    lose(job["id"])
    r = write_call(key, site=EX, key="lost-a", input=post_input("a"), run_as=runner.email, timeout_s=0)
    assert r.status_code == 409 and (err(r)["code"], err(r)["reason"]) == ("outcome_unknown", "runner_lost")
    assert record("lost-a").status == "outcome_unknown"
    assert job_of(job["id"]).result["write"]["submit_started"] is True


def test_a_revoked_runner_after_the_handshake_is_outcome_unknown(wworld):  # noqa: F811
    key, runner, acme = wworld["acme_key"], wworld["runner"], wworld["acme"]
    write_call(key, site=EX, key="rv", input=post_input(), run_as=runner.email, timeout_s=0)
    job = runner.claim()
    runner.commit(job["id"])
    assert acme.delete(f"/v1/runners/{runner.id}", headers={"X-Requested-With": "scraper0"}).status_code == 204
    assert record("rv").status == "outcome_unknown"


def test_submit_started_from_a_dry_run_or_a_read_is_never_a_commit(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    r = dry_call(key, site=EX, input=post_input(), run_as=runner.email, timeout_s=0)
    assert r.status_code == 202, r.text
    job = runner.claim()
    assert job["write"] == {"dry_run": True}
    assert runner.commit(job["id"]) == {"cancel": False, "commit": False}
    runner.failed(job["id"], "plan_failed", "stop")
    unpace()
    # a read job (list_scheduled_posts) sending submit_started gets commit false too
    acme = wworld["acme"]
    assert acme.post(f"/v2/sites/{LI}/actions/list_scheduled_posts/versions/1/lock",
                     headers={"X-Requested-With": "scraper0"}).status_code == 200
    from test_local_calls import local_read
    r = local_read(key, site=LI, action="list_scheduled_posts", run_as=runner.email, timeout_s=0,
                   input={"page": "smalltech-test"})
    assert r.status_code == 202, r.text
    job = runner.claim()
    assert job["kind"] == "site_lookup" and "write" not in job
    assert runner.commit(job["id"]) == {"cancel": False, "commit": False}
