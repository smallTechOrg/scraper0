"""Failure evidence of local writes (spec/local-runner.md P5.9; slice S): a `fail` with a capture stores one
`evidence` event and its summary in the job result; `GET /v1/jobs/{id}/evidence` and `…/screenshot` (content type and
headers); a screenshot that is not a JPEG dropped; a 70 KB DOM excerpt cut at a tag boundary; a planted CSRF hidden
input redacted by the server's own pass; the event stream without the evidence row; another tenant's job 404; the
404 once `purge_old_events` ran 15 days on; a capture over 1 MB dropped while the failure lands; a read's capture
ignored. Offline."""
import base64
import json
from datetime import timedelta

from sqlalchemy import select
from test_local_calls import err
from test_local_writes import EX, LI, fast, job_of, post_input, write_call, wworld  # noqa: F401
from test_v2 import H, app, settings, tenants  # noqa: F401 - fixtures

from scraper0.db.models import JobEvent, now
from scraper0.db.session import session_scope
from scraper0.jobs import scheduler

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x11" * 300 + b"\xff\xd9"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
CSRF = "ajax:7356119826401122334"
COOKIE = "AQEDARsecretcookievalue0123456789abcdef"


def capture(**more) -> dict:
    c = {"step": "verify", "code": "verify_failed", "message": "the post was submitted but is not in the list",
         "url": "https://www.linkedin.com/company/90001/admin/page-posts/scheduled/",
         "title": "Scheduled posts | LinkedIn", "page_text": "Scheduled posts\nNo scheduled posts",
         "dom_excerpt": "<main><h2>Scheduled posts</h2><p>No scheduled posts</p></main>", "dom_truncated": False,
         "screenshot": {"mime": "image/jpeg", "data_b64": base64.b64encode(JPEG).decode(), "width": 1280,
                        "height": 800}}
    c.update(more)
    return c


def failed_write(world, cap, key="ev-1", committed=True, code="verify_failed"):
    """A local write whose runner fails after the click with this capture → the job id."""
    runner = world["runner"]
    r = write_call(world["acme_key"], site=EX, key=key, input=post_input(), run_as=runner.email, timeout_s=0)
    assert r.status_code == 202, r.text
    job = runner.claim()
    if committed:
        runner.commit(job["id"])
    r = runner.failed(job["id"], code, "the post was submitted but is not in the scheduled list",
                      committed=committed, capture=cap, step="verify")
    assert r.status_code == 200, r.text
    return job["id"]


def events(job_id):
    with session_scope() as s:
        return [(e.type, e.data) for e in s.scalars(select(JobEvent).where(JobEvent.job_id == job_id)
                                                    .order_by(JobEvent.id))]


def test_a_fail_with_a_capture_stores_one_evidence_event_and_the_summary(wworld):  # noqa: F811
    key = wworld["acme_key"]
    job_id = failed_write(wworld, capture())
    ev = [d for t, d in events(job_id) if t == "evidence"]
    assert len(ev) == 1
    result = key.get(f"/v1/jobs/{job_id}").json()["data"]["result"]
    summary = result["capture"]
    assert set(summary) == {"event_id", "step", "code", "has_screenshot", "screenshot_bytes", "dom_bytes",
                            "text_chars"}
    assert (summary["step"], summary["code"], summary["has_screenshot"]) == ("verify", "verify_failed", True)
    assert summary["screenshot_bytes"] == len(JPEG) and summary["text_chars"] == len(capture()["page_text"])
    assert "data_b64" not in json.dumps(result) and "page_text" not in json.dumps(result)
    # the /v2 answer of the write carries the summary too
    r = write_call(key, site=EX, key="ev-1", input=post_input(), run_as=wworld["runner"].email, timeout_s=0)
    assert r.status_code == 409 and err(r)["capture"] == summary

    d = key.get(f"/v1/jobs/{job_id}/evidence").json()["data"]
    assert (d["step"], d["code"], d["title"]) == ("verify", "verify_failed", "Scheduled posts | LinkedIn")
    assert d["page_text"] == capture()["page_text"] and d["dom_excerpt"] == capture()["dom_excerpt"]
    assert d["dom_truncated"] is False and d["captured_at"]
    assert d["screenshot"] == {"mime": "image/jpeg", "width": 1280, "height": 800, "bytes": len(JPEG),
                               "url": f"/v1/jobs/{job_id}/evidence/screenshot"}
    r = key.get(f"/v1/jobs/{job_id}/evidence/screenshot")
    assert r.status_code == 200 and r.content == JPEG
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "private, max-age=300" and r.headers["x-content-type-options"] == "nosniff"
    # the dashboard session sees it as well
    assert wworld["acme"].get(f"/v1/jobs/{job_id}/evidence").status_code == 200


def test_a_screenshot_that_is_not_a_jpeg_is_dropped(wworld):  # noqa: F811
    key = wworld["acme_key"]
    cap = capture(screenshot={"mime": "image/jpeg", "data_b64": base64.b64encode(PNG).decode(), "width": 10,
                              "height": 10})
    job_id = failed_write(wworld, cap)
    d = key.get(f"/v1/jobs/{job_id}/evidence").json()["data"]
    assert d["screenshot"] is None and d["page_text"]                      # the rest is kept
    assert key.get(f"/v1/jobs/{job_id}").json()["data"]["result"]["capture"]["has_screenshot"] is False
    r = key.get(f"/v1/jobs/{job_id}/evidence/screenshot")
    assert r.status_code == 404 and err(r)["code"] == "not_found"
    for bad in ({"mime": "image/png", "data_b64": base64.b64encode(JPEG).decode()},
                {"mime": "image/jpeg", "data_b64": "not base64!"}, "a string",
                {"mime": "image/jpeg", "data_b64": base64.b64encode(JPEG[:3] + b"\x00" * (401 * 1024)).decode()}):
        job_id = failed_write(wworld, capture(screenshot=bad), key=f"ev-{hash(str(bad))}")
        assert key.get(f"/v1/jobs/{job_id}/evidence").json()["data"]["screenshot"] is None


def test_a_70_kb_dom_excerpt_is_cut_at_a_tag_boundary(wworld):  # noqa: F811
    key = wworld["acme_key"]
    dom = "<main>" + "".join(f"<p class=\"row\">row {i} text</p>" for i in range(3000)) + "</main>"
    assert len(dom.encode()) > 70 * 1024
    job_id = failed_write(wworld, capture(dom_excerpt=dom))
    d = key.get(f"/v1/jobs/{job_id}/evidence").json()["data"]
    assert d["dom_truncated"] is True
    assert len(d["dom_excerpt"].encode()) <= 64 * 1024 and d["dom_excerpt"].endswith(">")
    assert d["dom_excerpt"].startswith("<main><p class=\"row\">row 0 text</p>")
    long = capture(page_text="t" * 5000, title="x" * 900, message="m" * 2000)
    job_id = failed_write(wworld, long, key="ev-long")
    d = key.get(f"/v1/jobs/{job_id}/evidence").json()["data"]
    assert (len(d["page_text"]), len(d["title"]), len(d["message"])) == (2000, 200, 500)


def test_the_server_redacts_a_planted_csrf_input_and_cookie(wworld):  # noqa: F811
    key = wworld["acme_key"]
    dom = (f"<form><input type=\"hidden\" name=\"csrfToken\" value=\"{CSRF}\"><input name=\"q\" value=\"ok\">"
           f"</form><p>JSESSIONID=\"{CSRF}\"</p>")
    cap = capture(dom_excerpt=dom, page_text=f"li_at={COOKIE} csrf-token: {CSRF}",
                  url=f"https://www.linkedin.com/feed/?csrfToken={CSRF}")
    job_id = failed_write(wworld, cap)
    raw = json.dumps(events(job_id)) + key.get(f"/v1/jobs/{job_id}/evidence").text + \
        key.get(f"/v1/jobs/{job_id}").text
    assert CSRF not in raw and COOKIE not in raw
    assert "<form>" in key.get(f"/v1/jobs/{job_id}/evidence").json()["data"]["dom_excerpt"]


def test_the_event_stream_never_carries_the_evidence_row(wworld):  # noqa: F811
    key = wworld["acme_key"]
    job_id = failed_write(wworld, capture())
    with key.stream("GET", f"/v1/jobs/{job_id}/events") as r:
        text = "".join(r.iter_text())
    assert "event: done" in text and "event: evidence" not in text and "data_b64" not in text
    assert "evidence" in [t for t, _ in events(job_id)]


def test_another_tenants_job_is_404_and_old_evidence_expires(wworld, monkeypatch):  # noqa: F811
    key, zed = wworld["acme_key"], wworld["zed_key"]
    job_id = failed_write(wworld, capture())
    for path in (f"/v1/jobs/{job_id}/evidence", f"/v1/jobs/{job_id}/evidence/screenshot"):
        r = zed.get(path)
        assert r.status_code == 404 and err(r)["code"] == "not_found", path
    r = key.get("/v1/jobs/job_nothing/evidence")
    assert r.status_code == 404
    later = now() + timedelta(days=15)
    monkeypatch.setattr(scheduler, "now", lambda: later)
    assert scheduler.purge_old_events() >= 1
    r = key.get(f"/v1/jobs/{job_id}/evidence")
    assert r.status_code == 404 and err(r)["message"] == "no evidence for this job, or it is older than 14 days"
    assert key.get(f"/v1/jobs/{job_id}/evidence/screenshot").status_code == 404


def test_a_job_without_evidence_is_404(wworld):  # noqa: F811
    key = wworld["acme_key"]
    job_id = failed_write(wworld, None, committed=False, code="plan_failed")
    assert key.get(f"/v1/jobs/{job_id}/evidence").status_code == 404
    assert "capture" not in key.get(f"/v1/jobs/{job_id}").json()["data"]["result"]


def test_a_capture_over_1_mb_is_dropped_and_the_failure_lands(wworld):  # noqa: F811
    key = wworld["acme_key"]
    big = capture(page_text="x" * (1024 * 1024 + 10))
    job_id = failed_write(wworld, big)
    j = job_of(job_id)
    assert j.status == "failed" and j.error_code == "verify_failed" and "capture" not in j.result
    assert [t for t, _ in events(job_id)].count("evidence") == 0
    assert key.get(f"/v1/jobs/{job_id}/evidence").status_code == 404


def test_a_reads_capture_is_ignored(wworld):  # noqa: F811
    key, runner, acme = wworld["acme_key"], wworld["runner"], wworld["acme"]
    assert acme.post(f"/v2/sites/{LI}/actions/list_scheduled_posts/versions/1/lock", headers=H).status_code == 200
    from test_local_calls import local_read
    r = local_read(key, site=LI, action="list_scheduled_posts", run_as=runner.email, timeout_s=0,
                   input={"page": "smalltech-test"})
    job = runner.claim()
    assert job["id"] == r.json()["data"]["job_id"]
    runner.failed(job["id"], "not_page_admin", "not an admin", capture=capture())
    assert [t for t, _ in events(job["id"])].count("evidence") == 0       # reads keep no screenshot (A86)
    assert key.get(f"/v1/jobs/{job['id']}/evidence").status_code == 404
