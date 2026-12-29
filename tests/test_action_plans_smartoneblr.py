"""SmartOne BLR's shipped track_issue (site_plans/smartoneblr-com) against a small fake of the portal's details page.
Every value here is made up."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_action_plans import renderer  # noqa: F401 - fixture

from scraper0 import site_plans
from scraper0.core import action_plans as ap
from scraper0.core.plans import PlanError

PORTAL = "https://www.smartoneblr.com"
PHOTO, STAFF_PHOTO = "https://portal.test/ProjectImages/1.jpg", "https://portal.test/ProjectImages/staff.jpg"
APPLICANT = [("Complaint ID", "10000001"), ("Category", "Solid Waste (Garbage) Related"),
             ("Sub category", '<span class="worpwrap">Garbage dump</span>'), ("Grievance Date", "21/12/2026 01:30"),
             ("Ward Name", "Example Ward"), ("Address", '<span class="worpwrap">1 Example Road, Bengaluru</span>'),
             ("Description", "Garbage is dumped at the edge")]
STAFF = [("Grievance Status", "Registered"), ("Staff Remarks", "Assigned"), ("Staff Name", "Example/Marshal"),
         ("Contact Details", "9000000000"), ("Staff Recent Added Image", f'<img src="{STAFF_PHOTO}">')]


def panel(title: str, rows) -> str:
    return (f'<div class="panel panel-primary"><div class="panel-heading">{title}</div><div class="panel-body">'
            + "".join('<div class="col-md-6 col-sm-6"><div class="form-group text-left"><label class="col-sm-6">'
                      f'{k}</label> <div class="col-sm-6 col-md-6"> {v} </div></div></div>' for k, v in rows)
            + "</div></div>")


@pytest.fixture
def track():
    """→ the shipped plan pointed at a local page, and the page whose applicant rows a test may change."""
    page = {"applicant": list(APPLICANT)}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            result = "<div>" + panel("Applicant Details", page["applicant"]) + panel("Staff Details", STAFF) + "</div>"
            html = ('<html><body><input id="complainantNo"><button onclick="document.getElementById(\'res\').innerHTML'
                    f' = document.getElementById(\'t\').innerHTML">Search</button><div id="res"></div>'
                    f'<template id="t">{result}</template></body></html>').encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    raw = json.dumps(site_plans.load("smartoneblr-com", "track_issue"))
    yield json.loads(raw.replace(PORTAL, f"http://127.0.0.1:{srv.server_port}")), page
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("value, expected", [
    ("Garbage is dumped<br>near the gate", "Garbage is dumped near the gate"),
    ("<span>1 Example Road,</span><span>Bengaluru</span>", "1 Example Road, Bengaluru"),
    ("  Garbage \n   dump ", "Garbage dump"),
])
def test_a_value_split_over_lines_or_tags_keeps_its_words_apart(value, expected):
    [spec] = [s["labels"] for s in site_plans.load("smartoneblr-com", "track_issue")["steps"] if s["id"] == "applicant"]
    html = panel("Applicant Details", [("Description", value)])
    assert ap.ActionRunner._labels(spec, html) == {"Description": expected}


@pytest.mark.parametrize("shown", ["-", "--", " -- ", ""])
def test_a_portal_placeholder_is_null_but_a_dash_inside_a_value_stays(shown):
    plan = site_plans.load("smartoneblr-com", "track_issue")
    [spec] = [s["labels"] for s in plan["steps"] if s["id"] == "applicant"]
    html = panel("Applicant Details", [("Address", shown), ("Description", shown), ("Ward Name", "Example - Ward")])
    out = ap.build_output({"a": plan["output"]["applicant_details"]},
                          {"vars": {"applicant": ap.ActionRunner._labels(spec, html)}})["a"]
    assert out["address"] is None and out["description"] is None and out["ward"] == "Example - Ward"


@pytest.mark.parametrize("bad", ["--", [], [1]])
def test_labels_missing_must_be_a_list_of_texts(bad):
    plan = site_plans.load("smartoneblr-com", "track_issue")
    [spec] = [s["labels"] for s in plan["steps"] if s["id"] == "applicant"]
    spec["missing"] = bad
    with pytest.raises(PlanError, match="labels.missing"):
        ap.validate(plan)


@pytest.mark.browser
def test_track_issue_returns_applicant_and_staff_details(track, renderer):  # noqa: F811
    plan, page = track
    page["applicant"].append(("Image", f'<a href="#"><img src="{PHOTO}"></a>'))
    out, _ = ap.run_action_plan(plan, renderer, {"tracking_id": "10000001"}, timeout_s=60)
    assert out == {
        "status": "OPEN",
        "applicant_details": {
            "tracking_id": "10000001", "category": "Solid Waste (Garbage) Related", "sub_category": "Garbage dump",
            "created_at": "21/12/2026 01:30", "ward": "Example Ward", "address": "1 Example Road, Bengaluru",
            "description": "Garbage is dumped at the edge", "image_url": PHOTO},
        "meta_data": {"remarks": "Assigned", "staff_name": "Example/Marshal", "mobile_number": "9000000000"}}


@pytest.mark.browser
def test_a_complaint_without_a_photo_never_gets_the_staff_photo(track, renderer):  # noqa: F811
    plan, page = track
    page["applicant"] = [(k, "--" if k == "Address" else v) for k, v in APPLICANT] + [("Image", "--")]
    out, _ = ap.run_action_plan(plan, renderer, {"tracking_id": "10000001"}, timeout_s=60)
    assert out["status"] == "OPEN"
    assert out["applicant_details"]["image_url"] is None and out["applicant_details"]["address"] is None
