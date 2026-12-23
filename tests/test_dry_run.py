"""Dry runs of a local write version (spec/local-runner.md P5.7; slice S): who may run one, a draft and a locked
version, no write record and the cap untouched, the version's `preview.dry_run` after a success and after a
failure, and `invalid_result` for a dry run whose output lacks `dry_run: true`. The runner is played over HTTP from a
thread. Offline."""
import json

from sqlalchemy import select
from test_local_calls import err, job_count
from test_local_writes import (EX, LI, WriteRunner, add_write_action, dry_call, fast, job_of,  # noqa: F401
                               post_input, records,  # noqa: F401
                               shipped, unpace, wworld)  # noqa: F401
from test_runners import member
from test_v2 import H, app, settings, tenants  # noqa: F401 - fixtures

from scraper0.db.models import ActionVersion, SiteAction, Tenant
from scraper0.db.session import session_scope
from scraper0.services import pacing
from scraper0.services import sites as sites_svc

DRY = {"dry_run": True, "stopped_at": "commit", "would_commit": "click role button \"Schedule\"",
       "shown": {"identity": "SmallTech Test", "text": "scraper0 test post, please ignore",
                 "scheduled": "Scheduled for Mon, Jan 4, 2027 at 10:00 AM"},
       "discarded": True, "output_so_far": {"page": {"page_id": "90001", "name": "SmallTech Test"}}}
JPEG = "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0"
CAPTURE = {"step": "commit", "code": "dry_run", "message": "dry run: stopped before the commit step",
           "url": "https://www.linkedin.com/company/90001/admin/dashboard/", "title": "SmallTech Test | LinkedIn",
           "page_text": "Scheduled for Mon, Jan 4, 2027 at 10:00 AM", "dom_excerpt": "<div role=\"dialog\">x</div>",
           "screenshot": {"mime": "image/jpeg", "data_b64": JPEG, "width": 1280, "height": 800}}


def raw_preview(site=EX, name="schedule_post", version=1):
    with session_scope() as s:
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == site, SiteAction.name == name))
        return s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id,
                                                    ActionVersion.version == version)).preview


def tenant_id(slug="acme") -> str:
    with session_scope() as s:
        return s.scalar(select(Tenant.id).where(Tenant.slug == slug))


def preview(site=EX, name="schedule_post", version=1, slug="acme"):
    """The version's preview as one tenant sees it (its own dry run as `dry_run`)."""
    return sites_svc.preview_for(raw_preview(site, name, version), tenant_id(slug))


def finish_ok(rn, job, output=DRY, capture=CAPTURE):
    wire = {"output": output, "session": "ok", "final_url": "https://www.linkedin.com/company/90001/admin/",
            "calls": [], "stats": {"ai_calls": 0}}
    r = rn.http.post(f"/v1/runner/jobs/{job['id']}/complete",
                     json={"result": wire, "duration_ms": 9, "usage": {"page_loads": 1}, "capture": capture})
    return r


def test_a_tenant_admin_dry_runs_on_their_own_runner(wworld):  # noqa: F811
    acme, runner = wworld["acme"], wworld["runner"]
    seen = {}

    def run(rn, job):
        seen["job"] = job
        assert finish_ok(rn, job).status_code == 200

    runner.serve(run)
    r = dry_call(acme, site=EX, input=post_input())                       # run_as omitted: the signed-in person
    runner.join()
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert (d["status"], d["version"], d["run_as"]) == ("succeeded", 1, "a@acme.org")
    assert d["dry_run"]["stopped_at"] == "commit" and d["dry_run"]["shown"]["identity"] == "SmallTech Test"
    assert d["usage"] == {"page_loads": 1} and d["job_id"]
    assert seen["job"]["write"] == {"dry_run": True} and seen["job"]["kind"] == "site_write"
    # no write record, the cap untouched
    assert records() == []
    with session_scope() as s:
        assert pacing.writes_today(s, job_of(d["job_id"]).runner_user_id, EX) == 0
    p = preview()["dry_run"]
    assert p["ok"] is True and p["job_id"] == d["job_id"] and p["by"] == "a@acme.org" and p["at"]
    assert (p["stopped_at"], p["would_commit"], p["discarded"]) == ("commit", DRY["would_commit"], True)
    assert p["shown"] == DRY["shown"] and p["error"] is None
    assert p["input"]["page"] == "smalltech-test" and p["capture"]["has_screenshot"] is True
    v = wworld["acme_key"].get(f"/v2/sites/{EX}/actions/schedule_post/versions").json()["data"][0]
    assert v["preview"]["dry_run"]["ok"] is True                           # the lock dialog reads it


def test_who_may_dry_run(wworld):  # noqa: F811
    acme, key, runner, the_app = wworld["acme"], wworld["acme_key"], wworld["runner"], wworld["app"]
    r = dry_call(acme, site=EX, input=post_input(), run_as="someone@acme.org")
    assert r.status_code == 403 and err(r)["message"] == "a dry run runs on your own runner"
    r = dry_call(key, site=EX, input=post_input())                          # an API key must name the person
    assert r.status_code == 422 and "run_as" in err(r)["message"]
    plain = member(the_app, acme, "m@acme.org", "editor")                       # a member who is not an admin
    r = dry_call(plain, site=EX, input=post_input())
    assert r.status_code == 403 and err(r)["code"] == "forbidden"
    assert job_count() == 0
    r = dry_call(key, site=EX, input=post_input(), run_as=runner.email.upper(), timeout_s=0)
    assert r.status_code == 202 and set(r.json()["data"]) == {"job_id"}
    r = dry_call(acme, site=EX, input=post_input(), run_as="A@acme.org", timeout_s=0)   # their own, any case
    assert r.status_code == 202


def test_body_and_version_refusals(wworld):  # noqa: F811
    acme = wworld["acme"]
    for body, code in (({"input": post_input(), "auth": {}}, 422), ({"input": post_input(), "timeout_s": 301}, 422),
                       ({"input": [1]}, 422), ({"input": {**post_input(), "scheduled_at": "2020-01-01T00:00:00Z"}},
                                               422)):
        r = dry_call(acme, site=EX, **body)
        assert r.status_code == code and err(r)["code"] == "invalid_input", (body, r.text)
    r = dry_call(acme, site=EX, version=9, input=post_input())
    assert r.status_code == 404 and err(r)["code"] == "not_found"
    r = dry_call(acme, site="teameverest-ngo", action="fetch_events", input={})
    assert r.status_code == 422 and err(r)["code"] == "invalid_input"
    r = dry_call(acme, site=EX, action="nothing", input=post_input())
    assert r.status_code == 404 and err(r)["code"] == "action_not_available"
    assert job_count() == 0


def test_a_draft_version_can_be_dry_run_before_it_is_locked(wworld):  # noqa: F811
    acme, runner = wworld["acme"], wworld["runner"]
    plan = shipped("schedule_post")
    plan["name"] = "a newer draft"
    r = acme.post(f"/v2/sites/{EX}/actions/schedule_post/versions", json={"plan": plan}, headers=H)
    assert r.status_code == 201 and r.json()["data"]["version"] == 2 and r.json()["data"]["status"] == "draft"
    assert r.json()["data"]["write_summary"] is not None
    runner.serve(lambda rn, job: finish_ok(rn, job))
    r = dry_call(acme, site=EX, version=2, input=post_input())
    runner.join()
    assert r.status_code == 200 and r.json()["data"]["version"] == 2
    assert runner.jobs[-1]["version"] == 2 and runner.jobs[-1]["plan"]["name"] == "a newer draft"
    assert preview(version=2)["dry_run"]["ok"] is True and (preview(version=1) or {}).get("dry_run") is None


def test_a_failed_dry_run_is_422_and_the_preview_says_so(wworld):  # noqa: F811
    acme, runner = wworld["acme"], wworld["runner"]

    def run(rn, job):
        rn.failed(job["id"], "not_page_admin", "this LinkedIn account does not administer that page",
                  step="admin_check", capture={**CAPTURE, "code": "not_page_admin", "step": "admin_check"})

    runner.serve(run)
    r = dry_call(acme, site=EX, input=post_input())
    runner.join()
    assert r.status_code == 422, r.text
    e = err(r)
    assert (e["code"], e["reason"]) == ("action_failed", "not_page_admin")
    assert e["capture"]["code"] == "not_page_admin" and e["capture"]["has_screenshot"] is True
    p = preview()["dry_run"]
    assert p["ok"] is False and p["error"] == {"code": "not_page_admin", "step": "admin_check",
                                               "message": "this LinkedIn account does not administer that page"}
    assert p["capture"]["event_id"] == e["capture"]["event_id"] and p["stopped_at"] is None
    assert records() == []


def test_a_dry_run_whose_output_lacks_dry_run_true_is_invalid_result(wworld):  # noqa: F811
    acme, runner = wworld["acme"], wworld["runner"]
    out = {}

    def run(rn, job):
        out["r"] = finish_ok(rn, job, output={"post_id": "urn:li:share:1"}, capture=None)

    runner.serve(run)
    r = dry_call(acme, site=EX, input=post_input())
    runner.join()
    assert out["r"].status_code == 422 and out["r"].json()["error"]["code"] == "invalid_result"
    assert r.status_code == 422 and err(r)["reason"] == "invalid_result"
    p = preview()["dry_run"]
    assert p["ok"] is False and p["error"]["code"] == "invalid_result"


def test_dry_runs_count_like_reads_in_pacing(wworld):  # noqa: F811
    acme, runner = wworld["acme"], wworld["runner"]
    assert wworld["acme"].post(f"/v2/sites/{LI}/actions/schedule_post/versions/1/lock",
                               headers=H).status_code == 200
    assert dry_call(acme, site=LI, input=post_input(), timeout_s=0).status_code == 202
    r = dry_call(acme, site=LI, input=post_input(), timeout_s=0)
    assert r.status_code == 429 and err(r)["limit"] == "interval" and r.headers["Retry-After"]
    unpace()
    assert dry_call(acme, site=LI, input=post_input(), timeout_s=0).status_code == 202
    with session_scope() as s:
        uid = job_of(runner.claim()["id"]).runner_user_id
        assert pacing.writes_today(s, uid, LI) == 0


# ------------------------------------------------------------------ dry-run previews are a tenant's own (P5.7)

def _versions(c, site=EX):
    r = c.get(f"/v2/sites/{site}/actions/schedule_post/versions")
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_a_dry_run_preview_is_seen_only_by_its_tenant(wworld):  # noqa: F811
    acme, zed, zed_key, runner = wworld["acme"], wworld["zed"], wworld["zed_key"], wworld["runner"]
    runner.serve(lambda rn, job: finish_ok(rn, job))
    r = dry_call(acme, site=EX, input={**post_input(), "text": "SECRET-DRAFT-TEXT for acme"})
    runner.join()
    assert r.status_code == 200, r.text
    mine = _versions(wworld["acme_key"])[0]["preview"]["dry_run"]
    assert mine["by"] == "a@acme.org" and mine["input"]["text"] == "SECRET-DRAFT-TEXT for acme"
    for other in (zed_key, zed):                       # zed's API key and zed's admin in the dashboard
        [v] = _versions(other)
        raw = json.dumps({k: val for k, val in v.items() if k != "locked_by"})   # who locked the shared version
        assert v["preview"] is None, raw                # nothing of acme's: no by, input, shown, capture
        for leak in ("SECRET-DRAFT-TEXT", "a@acme.org", DRY["shown"]["identity"], "dry_run_by_tenant",
                     "event_id", "has_screenshot"):
            assert str(leak) not in raw

    # zed dry-runs the same shared version: each tenant keeps and sees its own, neither overwrites the other
    zrunner = WriteRunner(wworld["app"], zed).online()
    zrunner.serve(lambda rn, job: finish_ok(rn, job, capture=None))
    r = dry_call(zed, site=EX, input={**post_input(), "text": "zed's own draft"})
    zrunner.join()
    assert r.status_code == 200, r.text
    z = _versions(zed_key)[0]["preview"]["dry_run"]
    assert z["by"] == "a@zed.org" and z["input"]["text"] == "zed's own draft" and z["capture"] is None
    assert "SECRET-DRAFT-TEXT" not in json.dumps(_versions(zed_key))
    a = _versions(wworld["acme_key"])[0]["preview"]["dry_run"]
    assert a == mine                                    # zed's dry run did not replace acme's
    runner.serve(lambda rn, job: finish_ok(rn, job))
    assert dry_call(acme, site=EX, input={**post_input(), "text": "acme again"}).status_code == 200
    runner.join()
    assert _versions(zed_key)[0]["preview"]["dry_run"] == z                     # acme's did not replace zed's
    assert _versions(wworld["acme_key"])[0]["preview"]["dry_run"]["input"]["text"] == "acme again"
    stored = raw_preview()
    assert set(stored) == {"dry_run_by_tenant"} and set(stored["dry_run_by_tenant"]) == {tenant_id(), tenant_id("zed")}


def test_an_old_shared_dry_run_preview_is_shown_to_no_tenant_and_dropped(wworld):  # noqa: F811
    """A preview written before dry runs were kept per tenant (`preview.dry_run`, tenant unknown) is hidden from
    every caller, and the next dry run drops it."""
    acme, runner = wworld["acme"], wworld["runner"]
    with session_scope() as s:
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == EX, SiteAction.name == "schedule_post"))
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id, ActionVersion.version == 1))
        v.preview = {"dry_run": {"ok": True, "by": "old@acme.org", "input": {"text": "OLD-SHARED-TEXT"}}}
    for c in (wworld["acme_key"], wworld["zed_key"], wworld["admin"]):
        [v] = _versions(c)
        assert v["preview"] is None and "OLD-SHARED-TEXT" not in json.dumps(v)
    runner.serve(lambda rn, job: finish_ok(rn, job))
    assert dry_call(acme, site=EX, input=post_input()).status_code == 200
    runner.join()
    assert "dry_run" not in raw_preview() and "OLD-SHARED-TEXT" not in json.dumps(raw_preview())
    assert _versions(wworld["acme_key"])[0]["preview"]["dry_run"]["by"] == "a@acme.org"
    assert _versions(wworld["zed_key"])[0]["preview"] is None


def test_preview_for_keeps_a_read_preview_and_hides_other_tenants():
    items = {"items": [{"a": 1}], "count": 1, "checked_at": None}
    assert sites_svc.preview_for(items, "t1") == items and sites_svc.preview_for(None, "t1") is None
    p = {"dry_run_by_tenant": {"t1": {"ok": True}, "t2": {"ok": False}}}
    assert sites_svc.preview_for(p, "t1") == {"dry_run": {"ok": True}}
    assert sites_svc.preview_for(p, "t3") is None and sites_svc.preview_for(p, None) is None
    assert sites_svc.preview_for({"dry_run": {"ok": True}}, "t1") is None
